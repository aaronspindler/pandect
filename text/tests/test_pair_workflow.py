"""Exercise the retained pair comparison through the case analysis workflow."""

import json
from uuid import uuid4

from django.test import TestCase
from django.urls import reverse

from cases.models import CaseMembership
from core.analysis.worker import process_run
from core.models import AnalysisResult, AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from text.analysis.pair_methods import MAX_BUNDLE_DOCS, MAX_DOCUMENT_CHARS
from text.analysis.pair_report import human_report
from text.models import TextEvidence


class PairAuthorshipWorkflowTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.create = reverse("core:analysis:create", args=[self.case.pk])
        self.left = self.original(
            "Depot note",
            "I can’t find the signed order in my tray. The morning crew may have "
            "carried the receipt upstairs when the bell rang. Please ask the driver "
            "to leave the extra keys near the desk.\nSynthetic footer!\n> Copied line.",
        )
        self.right = self.original(
            "Gallery note",
            "We cannot reach the museum before the trucks arrive. After the first "
            "tour, my colleague plans to take the late bus across town with two "
            "friends. The rest of us will walk home through the park.",
        )
        self.a = f"text:{self.left.pk}"
        self.b = f"text:{self.right.pk}"

    def original(self, title, body, *, case=None):
        case = case or self.case
        return TextEvidence.objects.create(
            case=case, uploaded_by=case.owner, title=title, body=body
        )

    def post(self, **overrides):
        return self.client.post(
            self.create,
            {
                "submission_id": uuid4(),
                "operation": "pair_authorship",
                "sources": [self.a, self.b],
                "group_a": [self.a],
                "group_b": [self.b],
                "exclude_phrases": "Synthetic footer!",
            }
            | overrides,
        )

    def test_queue_read_and_download_exact_local_report(self):
        self.login("editor")
        self.assertContains(self.client.get(self.create), "?operation=pair_authorship")
        queued = self.post()
        self.assertEqual(queued.status_code, 302)
        run = AnalysisRun.objects.get(operation="pair_authorship")
        self.assertEqual(run.status, AnalysisRun.Status.QUEUED)
        self.assertEqual(run.requested_by, self.users["editor"])
        self.assertFalse(run.external_processing)
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())
        self.assertEqual(process_run(run.pk), str(run.result.pk))
        result = run.result.data["pair_comparison"]
        self.assertIsNone(result["probability"])
        self.assertTrue(result["adequate"])
        left = result["left"]["documents"][0]
        self.assertEqual(left["sha256"], self.left.sha256)
        self.assertEqual(left["id"], run.parameters["group_a"][0])
        self.assertEqual(
            {self.left.body[e["start"] : e["end"]] for e in left["exclusions"]},
            {"Synthetic footer!", "> Copied line."},
        )
        choices = result["linguistics"]["findings"]
        observed = next(r for r in choices if r["feature"] == "contraction.can't")
        self.assertEqual(observed["relevance"], "difference")
        for side, doc in (("left", self.left), ("right", self.right)):
            ex = observed[side]["example"]
            self.assertEqual(ex["text"], doc.body[ex["start"] : ex["end"]])
        self.login("viewer")
        detail = self.client.get(queued.url)
        for heading in (
            "Pairwise authorship comparison",
            "Measurements",
            "Similar usage",
            "Different usage",
        ):
            self.assertContains(detail, heading)
        self.assertContains(detail, self.url("detail", self.left))
        self.assertContains(detail, self.url("detail", self.right))
        download = reverse("core:analysis:download", args=[self.case.pk, run.pk])
        response = self.client.get(download)
        self.assertEqual(response["Content-Type"], "application/octet-stream")
        saved = json.loads(response.content)
        self.assertEqual(saved["result"]["pair_comparison"], result)
        self.assertEqual(
            {s["sha256"] for s in saved["inputs"]},
            {self.left.sha256, self.right.sha256},
        )
        self.assertEqual(self.post().status_code, 403)
        self.login("outsider")
        self.assertEqual(self.client.get(queued.url).status_code, 404)
        self.assertEqual(self.client.get(download).status_code, 404)

        self.login("viewer")
        TextEvidence.objects.filter(pk=self.left.pk).update(body="A changed original")
        self.assertContains(self.client.get(queued.url), "Result withheld")
        self.assertEqual(self.client.get(download).status_code, 404)

    def test_reader_names_group_whose_omission_removes_cosine(self):
        unseen = self.original("Emoji note", "🦉🦉🦉🦉")
        unseen_id = f"text:{unseen.pk}"
        self.login("owner")
        queued = self.post(
            sources=[self.a, self.b, unseen_id], group_b=[self.b, unseen_id]
        )
        run = AnalysisRun.objects.get(operation="pair_authorship")
        process_run(run.pk)
        report = run.result.data["pair_comparison"]
        group_id = next(
            d["id"]
            for d in report["right"]["documents"]
            if d["sha256"] == self.right.sha256
        )
        self.assertIn(
            f"unavailable after omitting sample B group containing {group_id}",
            human_report(report),
        )
        self.assertContains(
            self.client.get(queued.url),
            "Unavailable after omitting sample B group containing Gallery note.",
        )

    def test_only_active_case_originals_can_be_assigned(self):
        foreign = self.original(
            "Foreign inventory", "Other-case writing.", case=self.other_case
        )
        self.login("owner")
        self.client.post(self.url("archive", self.left))
        form = self.client.get(self.create, {"operation": "pair_authorship"})
        self.assertNotContains(form, self.left.title)
        self.assertNotContains(form, foreign.title)
        for unavailable in (self.a, f"text:{foreign.pk}"):
            with self.subTest(unavailable=unavailable):
                self.post(sources=[unavailable, self.b], group_a=[unavailable])
                self.assertFalse(
                    AnalysisRun.objects.filter(operation="pair_authorship").exists()
                )

    def test_group_assignment_and_size_limits_are_enforced_at_submission(self):
        self.login("owner")
        extra = self.original("Third document", "Unassigned note.")
        long_doc = self.original("Long original", "a" * (MAX_DOCUMENT_CHARS + 1))
        too_many = [
            f"text:{self.original(f'Short source {i}', 'Synthetic note.').pk}"
            for i in range(MAX_BUNDLE_DOCS + 1)
        ]
        for fields in (
            {"group_a": []},
            {"group_b": [self.a, self.b]},
            {"sources": [self.a, self.b, f"text:{extra.pk}"]},
            {
                "sources": [self.a, f"text:{long_doc.pk}"],
                "group_b": [f"text:{long_doc.pk}"],
            },
            {"sources": [*too_many, self.b], "group_a": too_many},
        ):
            with self.subTest(fields=tuple(fields)):
                self.assertNotEqual(self.post(**fields).status_code, 302)
                self.assertFalse(
                    AnalysisRun.objects.filter(operation="pair_authorship").exists()
                )

    def test_worker_rechecks_requesting_editors_membership(self):
        self.login("editor")
        self.assertEqual(self.post().status_code, 302)
        run = AnalysisRun.objects.get(operation="pair_authorship")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, AnalysisRun.Status.FAILED)
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())
