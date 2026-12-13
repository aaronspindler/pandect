from copy import deepcopy
from datetime import timedelta

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from cases.deletion import CaseDeletionBlocked, delete_case_record
from cases.models import Case, CaseMembership
from cases.transfer_graph import capture
from cases.transfer_large_records import DiskRecords
from cases.transfer_publication import insert
from cases.transfer_records import GraphError
from cases.transfer_validation import validate
from core.evidence.deletion import plan_deletion
from core.models import CaseAnalysisBatch
from people.models import Person
from socialmedia.models import (
    SherlockCandidate,
    SherlockReview,
    SherlockScan,
    SherlockSiteResult,
    SocialAccount,
)
from text.models import TextEvidence


class SherlockLifecycleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user(
            username="sherlock-owner", email="sherlock-owner@example.test"
        )
        EmailAddress.objects.create(
            user=cls.owner, email=cls.owner.email, verified=True, primary=True
        )
        cls.editor = users.create_user(username="sherlock-editor")
        cls.destination = users.create_user(username="sherlock-destination")
        cls.case = Case.objects.create(owner=cls.owner, name="Synthetic scan case")
        CaseMembership.objects.create(case=cls.case, user=cls.editor, role="editor")
        cls.person = Person.objects.create(case=cls.case, first_name="Avery Example")
        cls.evidence = TextEvidence.objects.create(
            case=cls.case,
            uploaded_by=cls.owner,
            title="Account reference",
            body="Example",
        )
        cls.account = SocialAccount.objects.create(
            person=cls.person,
            platform="GitHub",
            username="riverfox",
            source="Existing citation",
        )
        cls.scan = cls.make_scan(cls.person, "complete")
        cls.candidate = SherlockCandidate.objects.create(
            person=cls.person,
            site="GitHub",
            username="riverfox",
            profile_url="https://github.com/riverfox",
            status="attached",
            social_account=cls.account,
        )
        SherlockSiteResult.objects.create(
            scan=cls.scan,
            site="GitHub",
            status="found",
            candidate=cls.candidate,
            is_new=True,
        )
        cls.review = SherlockReview.objects.create(
            candidate=cls.candidate,
            scan=cls.scan,
            reviewed_by=cls.editor,
            decision="attached",
            evidence_kind="text",
            evidence_id=cls.evidence.pk,
            evidence_title=cls.evidence.title,
            evidence_sha256=cls.evidence.sha256,
        )

    @classmethod
    def make_scan(cls, person, status, *, username="riverfox"):
        now = timezone.now()
        return SherlockScan.objects.create(
            person=person,
            requested_by=cls.editor,
            username=username,
            status=status,
            sherlock_version="0.16.2" if status == "complete" else "",
            catalogue="a" * 64 if status == "complete" else "",
            started_at=now if status == "complete" else None,
            finished_at=now if status == "complete" else None,
            expires_at=now + timedelta(hours=1),
        )

    def test_case_transfer_preserves_decision_and_omits_unfinished_scan(self):
        queued = self.make_scan(self.person, "queued")
        expired = self.make_scan(self.person, "running", username="other-example")
        deadline = timezone.now() - timedelta(minutes=1)
        SherlockScan.objects.filter(pk=expired.pk).update(expires_at=deadline)
        graph, files = capture(self.case)
        self.assertFalse(files)
        self.assertEqual(graph["omissions"]["socialmedia.sherlockscan"], 1)
        self.case.delete()
        with transaction.atomic():
            restored = insert(graph, self.destination, "Restored scan case", {})

        review = SherlockReview.objects.get(pk=self.review.pk)
        self.assertEqual(review.scan.person.case, restored)
        self.assertEqual(
            review.reviewed_by.historical_attribution.label, self.editor.username
        )
        self.assertEqual(review.evidence_id, self.evidence.pk)
        self.assertEqual(review.candidate.social_account.source, "Existing citation")
        self.assertFalse(SherlockScan.objects.filter(pk=queued.pk).exists())
        expired.refresh_from_db()
        self.assertEqual(expired.status, "failed")
        self.assertEqual(expired.error_code, "interrupted")
        self.assertEqual(expired.finished_at, deadline)

    def test_large_transfer_preserves_live_and_unavailable_sherlock_citations(self):
        other_evidence = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Another account reference",
            body="Secondary synthetic account reference",
        )
        deleted_id = other_evidence.pk
        missing_review = SherlockReview.objects.create(
            candidate=self.candidate,
            scan=self.scan,
            reviewed_by=self.editor,
            decision="attached",
            evidence_kind="text",
            evidence_id=deleted_id,
            evidence_title=other_evidence.title,
            evidence_sha256=other_evidence.sha256,
        )
        other_evidence.delete()
        with DiskRecords.open(1024**2) as records:
            graph, files = capture(self.case, records=records)
            self.assertFalse(files)
            self.case.delete()
            with transaction.atomic():
                restored = insert(graph, self.destination, "Restored large case", {})
        review = SherlockReview.objects.get(pk=self.review.pk)
        self.assertEqual(review.scan.person.case, restored)
        self.assertEqual(review.evidence_sha256, self.evidence.sha256)
        missing_review.refresh_from_db()
        self.assertEqual(missing_review.evidence_id, deleted_id)
        self.assertFalse(TextEvidence.objects.filter(pk=deleted_id).exists())

    def test_transfer_omits_message_lead_execution_and_grant(self):
        CaseAnalysisBatch.objects.create(
            case=self.case,
            requested_by=self.owner,
            status="complete",
            scope={
                "type": "message_leads",
                "execution": {"account": "source-account", "gateway": "source-gateway"},
                "grant": "source-approval",
                "analysis_version": 2,
            },
        )
        graph, _ = capture(self.case)
        batch = graph["records"]["core.caseanalysisbatch"][0]
        self.assertEqual(
            batch["scope"], {"type": "message_leads", "analysis_version": 2}
        )
        batch["scope"]["grant"] = "source-approval"
        with self.assertRaisesRegex(GraphError, "Invalid saved analysis batch"):
            validate(graph)

    def test_transfer_rejects_a_review_crossing_people_and_a_wrong_checksum(self):
        another = Person.objects.create(case=self.case, first_name="Morgan Example")
        other_scan = self.make_scan(another, "complete")
        graph, _ = capture(self.case)
        invalid = deepcopy(graph)
        invalid["records"]["socialmedia.sherlockreview"][0]["scan_id"] = str(
            other_scan.pk
        )
        with self.assertRaisesRegex(GraphError, "different profile"):
            validate(invalid)
        graph["records"]["socialmedia.sherlockreview"][0]["evidence_sha256"] = "b" * 64
        with self.assertRaisesRegex(GraphError, "source checksum"):
            validate(graph)

    def test_transfer_rejects_review_without_a_found_result_on_its_scan(self):
        wrong_scan = self.make_scan(self.person, "complete")
        graph, _ = capture(self.case)
        graph["records"]["socialmedia.sherlockreview"][0]["scan_id"] = str(
            wrong_scan.pk
        )
        with self.assertRaisesRegex(GraphError, "no matching scan result"):
            validate(graph)
        with DiskRecords.open(1024**2) as records:
            for label, rows in graph["records"].items():
                for record in rows:
                    records.add(label, record)
            with self.assertRaisesRegex(GraphError, "no matching scan result"):
                validate({**graph, "records": records})

    def test_person_delete_confirmation_lists_history_without_an_attached_account(self):
        self.account.delete()
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("people:delete", args=[self.case.pk, self.person.pk])
        )
        self.assertContains(response, "1 Sherlock scan")
        self.assertContains(response, "1 review decision")
        self.assertContains(response, "citations saved with those decisions")
        self.assertContains(response, "View Sherlock scan history")

    def test_evidence_removal_inventories_and_preserves_historical_citation(self):
        plan = plan_deletion(self.evidence, "text")
        self.assertFalse(plan.blocker)
        self.assertIn(
            ("Sherlock review citation", str(self.review.pk)),
            {(entry["type"], entry["id"]) for entry in plan.entries},
        )
        self.evidence.delete()
        graph, _ = capture(self.case)
        self.assertIn(
            {
                "model": "text.textevidence",
                "id": str(self.review.evidence_id),
            },
            graph["unavailable"],
        )
        self.assertTrue(SherlockReview.objects.filter(pk=self.review.pk).exists())

    def test_case_deletion_rejects_a_scan_link_that_crosses_cases(self):
        foreign_case = Case.objects.create(owner=self.owner, name="Another case")
        foreign_person = Person.objects.create(case=foreign_case, first_name="Foreign")
        foreign_scan = self.make_scan(foreign_person, "complete")
        SherlockReview.objects.filter(pk=self.review.pk).update(scan=foreign_scan)
        with self.assertRaises(CaseDeletionBlocked):
            delete_case_record(self.case, self.case.pk)

    def test_processing_links_to_case_scans(self):
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("core:analysis:processing", args=[self.case.pk])
        )
        self.assertContains(response, "Recent Sherlock scans")
        self.assertContains(
            response,
            reverse(
                "socialmedia:sherlock_scan",
                args=[self.case.pk, self.person.pk, self.scan.pk],
            ),
        )
