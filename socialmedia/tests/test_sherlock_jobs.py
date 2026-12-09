from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.tests.testing import verify_test_email
from cases.models import Case, CaseMembership
from core.celery_tasks import app as celery_app
from core.task_delivery import TaskDelivery, TaskStatus, execute_delivery
from people.models import Person
from socialmedia.models import SherlockReview, SherlockScan, SocialAccount
from socialmedia.sherlock_jobs import (
    normalize_username,
    queue_scan,
    retry_scan,
    review_candidate,
    scan_status,
)
from socialmedia.sherlock_runner import SherlockScanError
from text.models import TextEvidence

RUNNER = "socialmedia.sherlock_runner.run_sherlock"
TASK = "socialmedia.tasks.process_sherlock_scan"
VERSION = "0.16.2"
CATALOGUE = "b" * 64
HANDLE = "example.person"


def site_result(site, status="found"):
    url = f"https://{site.lower()}.example/{HANDLE}" if status == "found" else ""
    return {"site": site, "status": status, "profile_url": url}


class SherlockJobsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        for role in ("owner", "editor", "viewer", "outside"):
            user = get_user_model().objects.create_user(
                username=f"sherlock-{role}", email=f"sherlock-{role}@example.com"
            )
            verify_test_email(user)
            setattr(cls, role, user)
        cls.case = Case.objects.create(name="Test case", owner=cls.owner)
        cls.membership = CaseMembership.objects.create(
            case=cls.case, user=cls.editor, role=CaseMembership.Role.EDITOR
        )
        CaseMembership.objects.create(case=cls.case, user=cls.viewer)
        cls.person = Person.objects.create(case=cls.case, first_name="Example Person")
        cls.other_person = Person.objects.create(
            case=cls.case, first_name="Other Person"
        )

    def _delivery(self, scan):
        return TaskDelivery.objects.get(
            task_path=TASK, args_kwargs__args__0=str(scan.pk)
        )

    def _run(self, scan, *outcomes):
        delivery = self._delivery(scan)
        with patch(RUNNER, return_value=(VERSION, CATALOGUE, list(outcomes))) as runner:
            celery_app.tasks[TASK].run(str(delivery.pk))
        runner.assert_called_once()
        delivery.refresh_from_db()
        scan.refresh_from_db()
        self.assertEqual(delivery.status, TaskStatus.SUCCESSFUL)
        self.assertEqual(scan.status, "complete")
        return scan

    def test_queues_once_and_publishes_coverage_without_automatic_attachment(self):
        before = self.case.activity.work
        scan = queue_scan(self.editor, self.person, " @" + HANDLE + " ")
        self.assertEqual(queue_scan(self.owner, self.person, HANDLE).pk, scan.pk)
        self.assertEqual(scan.username, HANDLE)
        self.assertEqual(self._delivery(scan).queue_name, "analysis")
        self.assertEqual(
            self._delivery(scan).args_kwargs["args"],
            [str(scan.pk), str(self.case.external_ai_revision)],
        )
        self._run(
            scan,
            site_result("Match"),
            site_result("NoHit", "not_found"),
            site_result("Denied", "blocked"),
            site_result("Skipped", "skipped"),
            site_result("TimedOut", "failed"),
        )
        self.assertEqual((scan.sherlock_version, scan.catalogue), (VERSION, CATALOGUE))
        self.assertCountEqual(
            scan.site_results.values_list("status", flat=True),
            ("found", "not_found", "blocked", "skipped", "failed"),
        )
        self.assertTrue(scan.site_results.get(status="found").is_new)
        self.assertFalse(self.person.social_accounts.exists())
        self.assertFalse(execute_delivery(self._delivery(scan).pk))
        self.case.activity.refresh_from_db()
        self.assertGreater(self.case.activity.work, before)

    def test_invalid_claimed_profile_keeps_other_results_and_transfer_valid_urls(self):
        scan = self._run(
            queue_scan(self.owner, self.person, HANDLE),
            site_result("Example"),
            {
                "site": "Invalid host",
                "status": "found",
                "profile_url": "https://synthetic_test.example.org",
            },
        )
        invalid = scan.site_results.get(site="Invalid host")
        self.assertEqual(invalid.status, "failed")
        self.assertIsNone(invalid.candidate)
        candidate = scan.site_results.get(site="Example", status="found").candidate
        candidate._meta.get_field("profile_url").run_validators(candidate.profile_url)

    def test_active_scan_blocks_other_case_scans_and_retries_until_it_expires(self):
        failed = queue_scan(self.owner, self.other_person, "failed")
        SherlockScan.objects.filter(pk=failed.pk).update(status="failed")
        active = queue_scan(self.editor, self.person, HANDLE)

        expected = "Wait for the active Sherlock scan in this case to finish."
        with self.assertRaisesMessage(ValidationError, expected):
            queue_scan(self.editor, self.other_person, "another")
        with self.assertRaisesMessage(ValidationError, expected):
            retry_scan(self.owner, failed)
        self.assertEqual(queue_scan(self.owner, self.person, HANDLE).pk, active.pk)

        other_case = Case.objects.create(owner=self.outside)
        other_person = Person.objects.create(case=other_case, first_name="Example")
        with self.assertRaisesMessage(ValidationError, "Sherlock is busy"):
            queue_scan(self.outside, other_person, HANDLE)

        SherlockScan.objects.filter(pk=active.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        self.assertEqual(retry_scan(self.owner, failed).status, "queued")

    def test_repeat_keeps_review_and_manual_citation_and_marks_new_hits(self):
        account = SocialAccount.objects.create(
            person=self.person,
            platform="Example",
            username="@" + HANDLE,
            source="Manual source",
        )
        scan = self._run(
            queue_scan(self.editor, self.person, HANDLE),
            site_result("Example"),
            site_result("Later"),
        )
        citation = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Source",
            body="Synthetic text.",
        )
        attached = review_candidate(
            self.editor,
            scan,
            scan.site_results.get(site="Example").candidate_id,
            "attached",
            expected_status="pending",
            evidence_kind="text",
            evidence_id=citation.pk,
        )
        self.assertEqual(attached.social_account_id, account.pk)
        account.refresh_from_db()
        self.assertEqual(account.source, "Manual source")
        review = attached.reviews.get()
        self.assertEqual(
            (review.evidence_title, review.evidence_sha256, review.reviewed_by),
            (citation.title, citation.sha256, self.editor),
        )
        repeat = self._run(
            queue_scan(self.owner, self.person, HANDLE),
            site_result("Example"),
            site_result("Later"),
            site_result("Fresh"),
        )
        self.assertEqual(
            repeat.site_results.get(site="Example").candidate_id, attached.pk
        )
        self.assertCountEqual(
            repeat.site_results.filter(candidate__status="pending").values_list(
                "site", "is_new"
            ),
            (("Later", False), ("Fresh", True)),
        )
        self.assertEqual(attached.reviews.get(), review)
        self.assertEqual(self.person.social_accounts.count(), 1)
        account.delete()
        attached.refresh_from_db()
        self.assertEqual(attached.status, "attached")
        self.assertIsNone(attached.social_account_id)
        self.assertEqual(attached.reviews.get(), review)

    def test_reopening_preserves_dismissal_and_rejects_stale_pending_form(self):
        scan = self._run(
            queue_scan(self.owner, self.person, HANDLE), site_result("Example")
        )
        candidate = review_candidate(
            self.owner,
            scan,
            scan.site_results.get().candidate_id,
            "dismissed",
            expected_status="pending",
        )
        review_candidate(
            self.editor,
            scan,
            candidate.pk,
            "pending",
            expected_status="dismissed",
            expected_review_id=candidate.reviews.get().pk,
        )
        with self.assertRaises(ValidationError) as caught:
            review_candidate(
                self.owner, scan, candidate.pk, "attached", expected_status="pending"
            )
        self.assertEqual(caught.exception.code, "stale")
        self.assertEqual(
            list(candidate.reviews.values_list("decision", flat=True)),
            ["pending", "dismissed"],
        )

    def test_roles_person_and_evidence_scope(self):
        with self.assertRaises(PermissionDenied):
            queue_scan(self.viewer, self.person, HANDLE)
        with self.assertRaises(Http404):
            queue_scan(self.outside, self.person, HANDLE)
        scan = self._run(
            queue_scan(self.owner, self.person, HANDLE), site_result("Example")
        )
        other_scan = self._run(
            queue_scan(self.owner, self.other_person, HANDLE), site_result("Example")
        )
        candidate = scan.site_results.get().candidate
        with self.assertRaises(Http404):
            review_candidate(
                self.owner,
                other_scan,
                candidate.pk,
                "attached",
                expected_status="pending",
            )
        other_case = Case.objects.create(owner=self.outside, name="Other case")
        other_evidence = TextEvidence.objects.create(
            case=other_case,
            uploaded_by=self.outside,
            title="Private source",
            body="Synthetic text.",
        )
        with self.assertRaises(ValidationError):
            review_candidate(
                self.owner,
                scan,
                candidate.pk,
                "attached",
                expected_status="pending",
                evidence_kind="text",
                evidence_id=other_evidence.pk,
            )
        self.assertFalse(SherlockReview.objects.exists())

    def test_revocation_while_running_cannot_publish(self):
        scan = queue_scan(self.editor, self.person, HANDLE)

        def revoke(_username, *, still_authorized):
            self.assertTrue(still_authorized())
            self.membership.delete()
            self.assertFalse(still_authorized())
            return VERSION, CATALOGUE, [site_result("Example")]

        with patch(RUNNER, side_effect=revoke):
            execute_delivery(self._delivery(scan).pk)
        scan.refresh_from_db()
        self.assertEqual((scan.status, scan.error_code), ("failed", "access_removed"))
        self.assertFalse(scan.site_results.exists())

    def test_blocked_case_and_installation_cannot_start_or_retry_scans(self):
        scan = queue_scan(self.editor, self.person, HANDLE)
        Case.objects.filter(pk=self.case.pk).update(
            external_ai_enabled=False, external_ai_revision=uuid4()
        )
        with self.assertRaisesMessage(
            ValidationError, "External services are unavailable"
        ):
            queue_scan(self.editor, self.person, "another")
        with patch(RUNNER) as runner:
            execute_delivery(self._delivery(scan).pk)
        runner.assert_not_called()
        scan.refresh_from_db()
        self.assertEqual(
            (scan.status, scan.error_code), ("failed", "external_services_disabled")
        )
        with self.assertRaisesMessage(
            ValidationError, "External services are unavailable"
        ):
            retry_scan(self.editor, scan)

        Case.objects.filter(pk=self.case.pk).update(
            external_ai_enabled=True, external_ai_revision=uuid4()
        )
        with (
            override_settings(PANDECT_AIRGAP=True),
            self.assertRaisesMessage(
                ValidationError, "External services are unavailable"
            ),
        ):
            retry_scan(self.editor, scan)
        self._run(retry_scan(self.editor, scan), site_result("Synthetic"))

    def test_reenabling_external_services_does_not_resume_running_scan(self):
        scan = queue_scan(self.editor, self.person, HANDLE)

        def toggle(_username, *, still_authorized):
            self.assertTrue(still_authorized())
            for enabled in (False, True):
                Case.objects.filter(pk=self.case.pk).update(
                    external_ai_enabled=enabled, external_ai_revision=uuid4()
                )
                self.assertFalse(still_authorized())
            return VERSION, CATALOGUE, [site_result("Example")]

        with patch(RUNNER, side_effect=toggle):
            execute_delivery(self._delivery(scan).pk)
        scan.refresh_from_db()
        self.assertEqual(
            (scan.status, scan.error_code), ("failed", "external_services_disabled")
        )
        self.assertFalse(scan.site_results.exists())

    def test_sanitizes_runner_errors_and_retries_latest_expired_scan(self):
        scan = queue_scan(self.editor, self.person, HANDLE)
        with patch(RUNNER, side_effect=SherlockScanError("private diagnostic")):
            execute_delivery(self._delivery(scan).pk)
        scan.refresh_from_db()
        self.assertEqual((scan.status, scan.error_code), ("failed", "scan_failed"))
        overdue = retry_scan(self.owner, scan)
        SherlockScan.objects.filter(pk=overdue.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        overdue.refresh_from_db()
        self.assertEqual(scan_status(overdue), "failed")
        renewed = retry_scan(self.editor, overdue)
        self.assertNotEqual(overdue.pk, renewed.pk)
        overdue.refresh_from_db()
        self.assertEqual(
            (overdue.status, overdue.error_code), ("failed", "interrupted")
        )
        with self.assertRaises(ValidationError):
            retry_scan(self.owner, overdue)
        with patch(RUNNER) as runner:
            execute_delivery(self._delivery(overdue).pk)
        runner.assert_not_called()

    def test_username_rejects_patterns_urls_and_empty_values(self):
        self.assertEqual(normalize_username(" @river-fox._ "), "river-fox._")
        for invalid in (
            "-._",
            "..",
            "river{?}fox",
            "https://example.com/riverfox",
            "@@riverfox",
            "",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                normalize_username(invalid)
