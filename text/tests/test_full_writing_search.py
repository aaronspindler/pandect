from email.message import EmailMessage
from json import loads
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from core.analysis.services import start_run
from core.analysis.sources import output
from core.analysis.worker import process_run
from core.models import AnalysisResult, AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from people.models import Person
from phone.models import TextMessageEvidence
from text.analysis.attributed_sources import verify_membership
from text.analysis.full_writing_search import OPERATION, freeze_full_writing_request
from text.analysis.written_communication import assign_writing
from text.models import TextEvidence
from text.tests.test_writing_match import message
from text.writing_requests import start_full_writing_search


class FullWritingSearchTests(EvidenceViewTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.peer = Person.objects.create(case=cls.case, first_name="Peer")

    def original(self, sender, recipient, seed, *, body=None):
        return TextMessageEvidence.objects.create(
            case=self.case,
            sender=sender,
            recipient=recipient,
            uploaded_by=self.users["owner"],
            title=f"Writing {seed}",
            body=message(seed) if body is None else body,
        )

    def test_inventory_requires_unchanged_case_before_publication(self):
        self.original(self.person, self.peer, 1)

        def change_roster(*args):
            result = freeze_full_writing_request(*args)
            Person.objects.create(case=self.case, first_name="New writer")
            return result

        with (
            patch(
                "text.analysis.writing_runs.freeze_full_writing_request",
                side_effect=change_roster,
            ),
            self.assertRaisesMessage(ValidationError, "case changed"),
        ):
            start_full_writing_search(
                self.users["owner"], self.case.pk, pasted_text="A synthetic passage."
            )
        self.assertFalse(AnalysisRun.objects.filter(case=self.case).exists())

    def test_retained_paste_and_full_inventory_across_source_types(self):
        author = self.person
        peer = self.peer
        other = Person.objects.create(case=self.case, first_name="Other writer")
        questioned = Person.objects.create(case=self.case, first_name="Questioned")
        disputed = self.original(questioned, peer, 400)
        reply = self.original(peer, questioned, 401)
        for seed in range(80):
            self.original(author, peer, seed)
        self.original(other, peer, 250)
        other_copy = self.original(other, peer, 450)
        letter = TextEvidence.objects.create(
            case=self.case,
            title="Retained letter",
            body=message(600),
            uploaded_by=self.users["owner"],
        )
        assign_writing(
            self.users["owner"],
            self.case.pk,
            kind="text",
            source_id=letter.pk,
            person_id=author.pk,
            start=0,
            end=len(letter.body),
            confirmed=True,
        )
        paste = f"  {other_copy.body}\nPrivate sample <marker>\n"
        submission = uuid4()
        run, created = start_full_writing_search(
            self.users["owner"],
            self.case.pk,
            pasted_text=paste,
            origin_message_id=disputed.pk,
            submission_id=submission,
        )
        self.assertTrue(created)
        self.assertEqual(run.operation, OPERATION)
        self.assertEqual(run.method_version, "4")
        snap_ids = {entry["evidence_id"] for entry in run.inputs}
        self.assertIn(str(disputed.pk), snap_ids)
        self.assertNotIn(str(reply.pk), snap_ids)
        self.assertEqual(run.parameters["writing_scope"]["pasted_text"], paste)
        self.assertEqual(
            start_full_writing_search(
                self.users["owner"],
                self.case.pk,
                pasted_text=paste,
                origin_message_id=disputed.pk,
                submission_id=submission,
            ),
            (run, False),
        )
        with self.assertRaises(ValidationError):
            start_full_writing_search(
                self.users["owner"],
                self.case.pk,
                pasted_text=paste + "different",
                origin_message_id=disputed.pk,
                submission_id=submission,
            )
        process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, "complete", run.error_code)
        result = AnalysisResult.objects.get(run=run).data["full_writing_search"]
        self.assertEqual(result["reference_count"], 83)
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["comparison"]["status"], "too_close")
        self.assertIn(str(author.pk), {row["person_id"] for row in result["ranked"]})
        row = next(
            row for row in result["ranked"] if row["person_id"] == str(author.pk)
        )
        self.assertEqual((row["messages"], row["available"]), (81, 81))
        self.assertEqual(
            set(row["method_scores"]),
            {"writing_habits", "character_4gram", "topic_masked_4gram"},
        )
        self.assertIsNotNone(row["combined_rank"])
        self.assertEqual(
            {group["attribution"]: group["count"] for group in row["coverage"]},
            {"confirmed": 1, "recorded": 80},
        )
        self.assertNotIn(
            next(
                entry["id"]
                for entry in run.inputs
                if entry["evidence_id"] == str(other_copy.pk)
            ),
            result["reference_source_ids"],
        )
        detail = reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        download = reverse("core:analysis:download", args=[self.case.pk, run.pk])
        self.login("viewer")
        response = self.client.get(detail)
        self.assertContains(response, "Private sample &lt;marker&gt;")
        self.assertContains(response, "82 of 83 reference sources contributed")
        self.assertContains(response, "Too close to call")
        summary = (
            response.content.decode()
            .split('class="contact-assessment"', 1)[1]
            .split("</section>", 1)[0]
        )
        self.assertNotIn(str(author), summary)
        self.assertNotIn(str(other), summary)
        self.assertContains(response, "Score gaps")
        exported = self.client.get(download)
        self.assertEqual(exported.status_code, 200)
        downloaded = loads(exported.content)
        self.assertEqual(
            downloaded["parameters"]["writing_scope"]["pasted_text"], paste
        )
        self.assertEqual(downloaded["result"]["full_writing_search"], result)
        self.client.logout()
        self.assertNotContains(
            self.client.get(detail), "Private sample", status_code=302
        )
        self.login("outsider")
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(self.client.get(download).status_code, 404)

    def test_only_a_unanimous_search_names_the_writer_in_the_summary(self):
        candidate = self.person
        rival = Person.objects.create(case=self.case, first_name="Second candidate")
        reference = self.original(candidate, self.peer, 1)
        self.original(rival, self.peer, 2, body=message(2, capitals=False))
        run, _ = start_full_writing_search(
            self.users["owner"], self.case.pk, pasted_text=message(4)
        )
        process_run(run.pk)
        self.login("viewer")
        detail = reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        response = self.client.get(detail)
        self.assertContains(response, f"Closest measured style · {candidate}")
        self.assertContains(response, "Effect of leaving out one reference context")
        self.assertContains(response, "1 left too little writing")
        projected = response.context["full_writing"]["ranked"][0]
        self.assertEqual(
            projected["sensitivity"]["omissions"][0]["original"].item.pk, reference.pk
        )

        # A retained v3 result can have a unique rank leader even when its
        # own weighting checks abstained. Inspect the actual saved-reader path.
        saved = AnalysisResult.objects.get(run=run)
        old = saved.data["full_writing_search"] | {
            "comparison": {"status": "too_close", "leaders": [str(candidate.pk)]},
            "reason": "Different method weights change who ranks first.",
        }
        AnalysisRun.objects.filter(pk=run.pk).update(method_version="3")
        AnalysisResult.objects.filter(pk=saved.pk).update(
            data=saved.data | {"full_writing_search": old}
        )
        self.login("editor")
        response = self.client.get(detail)
        summary = (
            response.content.decode()
            .split('class="contact-assessment"', 1)[1]
            .split("</section>", 1)[0]
        )
        self.assertIn("Too close to call", summary)
        self.assertNotIn(str(candidate), summary)
        self.assertContains(response, str(candidate))
        self.assertContains(response, "Recheck method agreement")

    def test_passage_comparison_from_ranking_reopens_for_viewers(self):
        original = self.original(self.person, self.peer, 90)
        paste = "I can't leave yet! " + message(75) + "\n> Quoted reply"
        ranking, _ = start_full_writing_search(
            self.users["owner"], self.case.pk, pasted_text=paste
        )
        process_run(ranking.pk)
        inspect = reverse(
            "people:inspect_ranked_writer",
            args=[self.case.pk, ranking.pk, self.person.pk],
        )
        detail = reverse("core:analysis:detail", args=[self.case.pk, ranking.pk])
        self.login("viewer")
        self.assertEqual(self.client.post(inspect).status_code, 403)
        self.assertNotContains(self.client.get(detail), "Compare original passages")
        self.login("editor")
        ranking_page = self.client.get(detail)
        self.assertContains(ranking_page, "Compare original passages")
        self.assertContains(ranking_page, "Excluded text (1 marked range)")
        self.assertEqual(self.client.get(inspect).status_code, 405)
        response = self.client.post(inspect)
        pair = AnalysisRun.objects.get(operation="pair_authorship", case=self.case)
        pair_url = reverse("core:analysis:detail", args=[self.case.pk, pair.pk])
        self.assertRedirects(response, pair_url, fetch_redirect_response=False)
        self.assertRedirects(
            self.client.post(inspect), pair_url, fetch_redirect_response=False
        )
        process_run(pair.pk)
        self.login("viewer")
        self.assertContains(self.client.get(detail), "Open passage comparison")
        reader = self.client.get(pair_url)
        self.assertContains(reader, "Back to writer ranking")
        self.assertContains(reader, "Same-author probability unavailable")
        self.assertContains(reader, "A uses 1 of 1 eligible")
        sections = reader.context["pair_report"]["sections"]
        cited = next(
            ex
            for section in sections
            for group in section["groups"]
            for ex in group["first"]["left"]["examples"]
        )
        self.assertEqual(cited["document_id"], "paste")
        self.assertContains(
            self.client.get(pair_url + cited["url"]),
            f'<mark id="cited-passage" tabindex="-1">{cited["text"]}</mark>',
            html=True,
        )
        download = reverse("core:analysis:download", args=[self.case.pk, pair.pk])
        result = loads(self.client.get(download).content)
        self.assertIsNone(result["result"]["pair_comparison"]["probability"])
        self.assertEqual(result["inputs"][0]["evidence_id"], str(original.pk))
        self.login("outsider")
        self.assertEqual(self.client.get(pair_url).status_code, 404)
        self.assertEqual(self.client.get(download).status_code, 404)

    def test_return_to_candidate_uses_current_page_size(self):
        self.original(self.person, self.peer, 101)
        other = Person.objects.create(case=self.case, first_name="Other writer")
        self.original(other, self.peer, 102)
        ranking, _ = start_full_writing_search(
            self.users["owner"], self.case.pk, pasted_text=message(100)
        )
        process_run(ranking.pk)
        ranked = AnalysisResult.objects.get(run=ranking).data["full_writing_search"][
            "ranked"
        ]
        candidate = ranked[1]["person_id"]
        self.login("editor")
        inspect = reverse(
            "people:inspect_ranked_writer", args=[self.case.pk, ranking.pk, candidate]
        )
        pair_url = self.client.post(inspect).url
        with patch("core.analysis.run_views.WRITERS_PER_PAGE", 1):
            self.assertContains(
                self.client.get(pair_url), f"writer_page=2#writer-{candidate}"
            )
        self.assertContains(
            self.client.get(pair_url), f"writer_page=1#writer-{candidate}"
        )

    def test_one_method_report_can_run_all_methods_with_the_same_inputs(self):
        owner = self.users["owner"]
        unknown = Person.objects.create(case=self.case, first_name="Questioned")
        excluded = Person.objects.create(case=self.case, first_name="Ruled out")
        sample = self.original(unknown, self.peer, 40)
        self.original(self.peer, unknown, 41)
        self.original(self.person, self.peer, 42)
        self.original(excluded, self.peer, 43)
        draft, _ = start_full_writing_search(
            owner,
            self.case.pk,
            message_ids=[sample.pk],
            ruled_out_ids=[excluded.pk],
        )
        scope = dict(draft.parameters["writing_scope"])
        self.assertIsNone(scope["contact_id"])
        scope.pop("masked_names")
        legacy = AnalysisRun.objects.create(
            case=self.case,
            requested_by=owner,
            operation=OPERATION,
            method_version="1",
            status=AnalysisRun.Status.COMPLETE,
            inputs=draft.inputs,
            parameters={"writing_scope": scope},
        )
        sample_source, reference = legacy.inputs
        reference_id = reference["id"]
        old_report = output("Saved writing comparison") | {
            "full_writing_search": {
                "status": "inconclusive",
                "reason": "Saved writing comparison",
                "nearest_id": str(self.person.pk),
                "full_sample_tied": False,
                "ranked": [
                    {
                        "person_id": str(self.person.pk),
                        "style_match": 99.0,
                        "examples": [reference_id],
                        "coverage": [],
                        "available": 1,
                        "messages": 1,
                        "words": 36,
                        "conversations": 1,
                    }
                ],
                "excluded": [],
                "reference_count": 1,
                "reference_source_ids": [reference_id],
                "sample_source_ids": [sample_source["id"]],
                "sample_used": 1,
                "sample_words": 36,
            }
        }
        original = AnalysisResult.objects.create(
            case=self.case, run=legacy, data=old_report
        )
        detail = reverse("core:analysis:detail", args=[self.case.pk, legacy.pk])
        retry = reverse("core:analysis:retry", args=[self.case.pk, legacy.pk])
        self.login("viewer")
        response = self.client.get(detail)
        self.assertContains(response, sample.body)
        self.assertNotContains(response, "Compare all three methods")
        self.assertEqual(self.client.post(retry).status_code, 403)
        self.login("outsider")
        self.assertEqual(self.client.post(retry).status_code, 404)

        newcomer = Person.objects.create(case=self.case, first_name="Late arrival")
        self.original(newcomer, self.peer, 44)
        self.login("owner")
        response = self.client.get(detail)
        self.assertContains(response, "Compare all three methods", count=1)
        self.assertContains(response, "Ruled out")
        submission_id = response.context["retry_submission_id"]
        response = self.client.post(retry, {"submission_id": submission_id})
        upgraded = AnalysisRun.objects.get(previous_run=legacy)
        self.assertRedirects(
            response,
            reverse("core:analysis:detail", args=[self.case.pk, upgraded.pk]),
            fetch_redirect_response=False,
        )
        self.assertEqual(upgraded.inputs, legacy.inputs)
        names = upgraded.parameters["writing_scope"]["masked_names"]
        self.assertEqual(names, draft.parameters["writing_scope"]["masked_names"])
        self.assertIn(unknown.first_name, names)
        self.assertNotIn(newcomer.first_name, names)
        self.assertEqual(
            upgraded.parameters["writing_scope"], scope | {"masked_names": names}
        )
        self.assertEqual(upgraded.method_version, "4")
        process_run(upgraded.pk)
        upgraded.refresh_from_db()
        self.assertEqual(
            upgraded.status, AnalysisRun.Status.COMPLETE, upgraded.error_code
        )
        result = AnalysisResult.objects.get(run=upgraded).data["full_writing_search"]
        self.assertEqual(result["reference_source_ids"], [reference_id])
        self.assertEqual(result["sample_source_ids"], [sample_source["id"]])
        self.assertIn("comparison", result)
        original.refresh_from_db()
        self.assertEqual(original.data, old_report)

    def test_multiple_attributed_people_cannot_be_one_selected_sample(self):
        first = self.original(self.person, self.peer, 1)
        second = self.original(self.peer, self.person, 2)
        with self.assertRaises(ValidationError):
            start_full_writing_search(
                self.users["owner"], self.case.pk, message_ids=[first.pk, second.pk]
            )

    def test_short_messages_copied_into_a_pasted_sequence_are_excluded(self):
        repeated = self.original(
            self.person, self.peer, 1, body="set aside the violet stamp"
        )
        resegmented = self.original(
            self.person, self.peer, 2, body="amber tray cloudy south"
        )
        independent = self.original(self.person, self.peer, 3)
        paste = (
            f"{message(20)} please set aside the violet stamp and wait.\n"
            "amber tray\ncloudy south\n"
        )
        run, _ = start_full_writing_search(
            self.users["owner"], self.case.pk, pasted_text=paste
        )
        process_run(run.pk)
        report = AnalysisResult.objects.get(run=run).data["full_writing_search"]
        ids = {row["evidence_id"]: row["id"] for row in run.inputs}
        self.assertEqual(report["reference_count"], 3)
        self.assertEqual(report["reference_source_ids"], [ids[str(independent.pk)]])
        self.assertNotIn(ids[str(repeated.pk)], report["reference_source_ids"])
        self.assertNotIn(ids[str(resegmented.pk)], report["reference_source_ids"])

    @override_settings(PANDECT_ANALYSIS_MAX_TEXT=128)
    def test_oversized_reference_fails_the_run_without_a_partial_ranking(self):
        self.original(self.person, self.peer, 1, body="word " * 100)
        run, _ = start_full_writing_search(
            self.users["owner"], self.case.pk, pasted_text=message(20)
        )
        process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.error_code, "source_material_limit")
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())

    def email_reference(self):
        self.person.email = "writer@example.test"
        self.person.save(update_fields=["email"])
        mail = EmailMessage()
        mail["From"] = self.person.email
        mail["To"] = "recipient@example.test"
        mail.set_content(message(40))
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Reference email",
            file=SimpleUploadedFile("reference.eml", mail.as_bytes()),
        )
        extraction, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(document.pk)}],
        )
        process_run(extraction.pk)
        return document

    def test_cached_download_still_requires_the_email_original(self):
        document = self.email_reference()
        run, _ = start_full_writing_search(
            self.users["owner"], self.case.pk, pasted_text=message(20)
        )
        process_run(run.pk)
        self.client.force_login(self.users["owner"])
        download = reverse("core:analysis:download", args=[self.case.pk, run.pk])
        self.assertEqual(self.client.get(download).status_code, 200)
        with patch("text.analysis.attributed_sources.verify_membership") as verify:
            self.assertEqual(self.client.get(download).status_code, 200)
            document.file.storage.delete(document.file.name)
            self.assertEqual(self.client.get(download).status_code, 404)
            verify.assert_not_called()

    def test_publication_rechecks_email_attribution_after_a_person_is_added(self):
        self.email_reference()
        run, _ = start_full_writing_search(
            self.users["owner"], self.case.pk, pasted_text=message(20)
        )
        self.assertEqual(run.inputs[0]["written"]["attribution"], "recorded")

        def verify_then_add_candidate(case, scope, inputs):
            verify_membership(case, scope, inputs)
            Person.objects.create(
                case=case, first_name="Same mailbox", email=self.person.email
            )

        with patch(
            "core.analysis.worker.verify_membership",
            side_effect=verify_then_add_candidate,
        ):
            process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.error_code, "source_changed")
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())
