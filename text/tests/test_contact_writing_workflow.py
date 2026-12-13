import json
from uuid import uuid4

from django.test import TestCase
from django.urls import reverse

from cases.models import CaseMembership
from core.analysis.services import start_run
from core.analysis.sources import source_id
from core.analysis.worker import process_run
from core.evidence.retention import set_evidence_archive
from core.models import AnalysisResult, AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from people.models import Person
from phone.models import TextMessageEvidence
from text.analysis.contact_reader import contact_search_report
from text.analysis.contact_search import OPERATION
from text.tests.test_writing_match import message


class ContactWritingWorkflowTests(EvidenceViewTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.peer = Person.objects.create(case=cls.case, first_name="Recipient")

        def add(sender, recipient, body, title):
            return TextMessageEvidence.objects.create(
                case=cls.case,
                uploaded_by=cls.users["owner"],
                sender=sender,
                recipient=recipient,
                title=title,
                body=body,
            )

        cls.probe = add(cls.person, cls.peer, message(100), "Disputed outgoing message")
        cls.reply = add(cls.peer, cls.person, message(200), "Reply to contact")
        cls.references = []
        for i in range(27):
            writer = Person.objects.create(case=cls.case, first_name=f"Writer {i:02}")
            cls.references.append(
                add(writer, cls.peer, message(i, capitals=i == 26), f"Reference {i:02}")
            )

    def start(self):
        run, created = start_run(
            self.users["editor"],
            self.case.pk,
            OPERATION,
            [],
            parameters={
                "contact_id": str(self.person.pk),
                "peer_id": str(self.peer.pk),
                "whole": True,
                "ruled_out_ids": [],
            },
            submission_id=uuid4(),
        )
        self.assertTrue(created)
        self.assertEqual(run.status, AnalysisRun.Status.QUEUED)
        return run

    def run_url(self, run, name):
        return reverse(f"core:analysis:{name}", args=[self.case.pk, run.pk])

    def test_queue_worker_saved_report_and_download_cover_entire_roster(self):
        run = self.start()
        original_ids = {r["evidence_id"] for r in run.inputs}
        self.assertEqual(
            original_ids, {str(m.pk) for m in [self.probe, *self.references]}
        )
        self.assertNotIn(str(self.reply.pk), original_ids)
        self.login("viewer")
        self.assertEqual(self.client.get(self.run_url(run, "detail")).status_code, 200)
        process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, AnalysisRun.Status.COMPLETE, run.error_code)
        self.assertEqual(run.progress, 100)
        self.assertContains(self.client.get(self.run_url(run, "detail")), "Writer 26")
        download = self.client.get(self.run_url(run, "download"))
        self.assertEqual(download.status_code, 200)
        payload = json.loads(download.content)
        self.assertEqual(payload["inputs"], run.inputs)
        self.assertEqual(payload["result"], run.result.data)
        ranking = payload["result"]["contact_search"]["ranked"]
        self.assertEqual(
            {row["person_id"] for row in ranking},
            {str(original.sender_id) for original in self.references},
        )
        self.assertEqual(ranking[0]["person_id"], str(self.references[-1].sender_id))
        last_page = self.client.get(self.run_url(run, "detail"), {"writer_page": 2})
        self.assertEqual(
            [row["person_id"] for row in last_page.context["contact_search"]["ranked"]],
            [row["person_id"] for row in ranking[25:]],
        )
        self.assertEqual(process_run(run.pk), AnalysisRun.Status.COMPLETE)
        self.assertEqual(AnalysisResult.objects.filter(run=run).count(), 1)
        self.login("outsider")
        self.assertEqual(
            self.client.get(self.run_url(run, "download")).status_code, 404
        )
        set_evidence_archive(
            self.users["owner"],
            self.case.pk,
            "text-message",
            self.references[-1].pk,
            archived=True,
        )
        self.login("viewer")
        self.assertEqual(
            self.client.get(self.run_url(run, "download")).status_code, 404
        )

    def test_archive_after_queue_prevents_partial_comparison(self):
        run = self.start()
        set_evidence_archive(
            self.users["owner"],
            self.case.pk,
            "text-message",
            self.probe.pk,
            archived=True,
        )
        process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, AnalysisRun.Status.FAILED)
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())

    def test_no_fit_report_keeps_closest_profile_visible_across_pages(self):
        run = self.start()
        process_run(run.pk)
        result = AnalysisResult.objects.get(run=run)
        reason = "The sample fell outside the range of every comparable profile."
        report = result.data["contact_search"] | {"status": "no_fit", "reason": reason}
        AnalysisResult.objects.filter(pk=result.pk).update(
            data=result.data | {"contact_search": report}
        )

        self.login("viewer")
        response = self.client.get(self.run_url(run, "detail"), {"writer_page": 2})
        self.assertContains(
            response,
            '<h2 id="contact-outcome">No comparable writer fits</h2>',
            html=True,
        )
        self.assertContains(
            response,
            "<p><strong>Closest writing style</strong> · Writer 26 · 100/100</p>",
            html=True,
        )
        self.assertContains(response, reason)
        self.assertContains(response, "Open original")

    def test_reader_separates_used_messages_from_omissions_and_legacy_selection(self):
        originals = [
            TextMessageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                sender=self.person,
                recipient=self.peer,
                title=f"Selected original {i}",
                body=message(i),
            )
            for i in range(8)
        ]
        sources = [
            {
                "id": source_id({"id": m.pk, "kind": "text-message"}),
                "evidence_id": str(m.pk),
                "kind": "text-message",
            }
            for m in originals
        ]
        used = [source["id"] for source in sources[1:]]
        legacy = {"sample_messages": 8, "sample_used": 7, "ranked": [], "excluded": []}

        def read(report, query):
            return contact_search_report(self.case, sources, report, query, scope={})

        current = legacy | {"sample_source_ids": used}
        seen = read(current, {"sample_page": "2"})
        self.assertEqual(seen["sample_view"], "used")
        self.assertEqual([m.pk for m in seen["sample_page"]], [originals[-1].pk])
        omitted = read(current, {"sample_view": "omitted"})
        self.assertEqual([m.pk for m in omitted["sample_page"]], [originals[0].pk])
        prior = read(legacy, {})
        self.assertEqual(prior["sample_view"], "selected")
        self.assertEqual(prior["sample_page"].paginator.count, len(originals))
        self.assertNotIn("stability", prior)

    def test_reader_discloses_full_sample_tie_even_when_resampling_is_unavailable(self):
        second = Person.objects.create(case=self.case, first_name="Second close writer")
        TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            sender=second,
            recipient=self.peer,
            title="Independent writing",
            body=message(800),
        )
        run = self.start()
        process_run(run.pk)
        self.login("viewer")
        response = self.client.get(self.run_url(run, "detail"))
        self.assertContains(response, "Tied for closest")
        self.assertContains(response, "At least two contributing contact messages")
        self.assertNotContains(response, 'class="contact-percent"')

    def test_revoked_investigator_cannot_publish_comparison(self):
        run = self.start()
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, AnalysisRun.Status.FAILED)
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())
