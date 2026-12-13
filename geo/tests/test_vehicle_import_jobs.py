import io
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connections, transaction
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from cases.deletion import CaseDeletionBlocked, delete_case_record
from cases.transfer_graph import capture
from cases.transfer_publication import insert
from core.attempts import worker_attempt
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from geo.models import VehicleLocationEvidence, VehicleLocationImport
from geo.tests.testing import csv_content, parse_csv
from geo.vehicle_import_jobs import (
    enqueue_completion,
    enqueue_preparation,
    process_import,
    retry_import,
)
from geo.vehicle_imports import HEADERS, iter_csv
from vehicle.models import Vehicle


class StreamingVehicleCSVTests(SimpleTestCase):
    def test_stream_reads_are_bounded_and_multiline_record_allocation_is_bounded(self):
        class TrackedFile(io.BytesIO):
            def read(self, size=-1):
                self.assert_bounded(size)
                return super().read(size)

            @staticmethod
            def assert_bounded(size):
                if not 0 < size <= 64 * 1024:
                    raise AssertionError(f"Unbounded source read: {size}")

        self.assertEqual(len(list(iter_csv(TrackedFile(csv_content()), "UTC"))), 1)
        # Many tiny quoted fields across short physical lines must not let the
        # csv parser allocate an entire 100 MiB logical record before validation.
        hostile = ",".join(HEADERS).encode() + b"\n" + b'"x\n",' * 18_000 + b'"last"\n'
        with self.assertRaisesMessage(ValidationError, "oversized record"):
            parse_csv(hostile, "UTC")


class VehicleImportJobBoundaryTests(EvidenceViewTestMixin, TestCase):
    def batch(self, content=None, *, prepare=True):
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            title="Synthetic CSV",
            file=SimpleUploadedFile(
                "synthetic.csv", content or csv_content(), "text/csv"
            ),
        )
        batch = VehicleLocationImport.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            document=document,
            timezone="UTC",
        )
        enqueue_preparation(self.users["editor"], self.case.pk, batch.pk)
        batch.refresh_from_db()
        if prepare:
            self.assertEqual(self.run_job(batch), "review")
        return batch

    def run_job(self, batch):
        result = process_import(str(batch.pk), str(batch.job_token))
        batch.refresh_from_db()
        return result

    def queue_completion(self, batch, *, duplicates=False):
        enqueue_completion(
            self.users["editor"],
            self.case.pk,
            batch.pk,
            {str(index): str(self.vehicle.pk) for index in range(len(batch.groups))},
            confirm_duplicates=duplicates,
        )
        batch.refresh_from_db()

    def test_new_duplicates_after_preview_are_skipped_before_publication(self):
        first, second = self.batch(), self.batch()
        self.assertEqual(second.duplicate_count, 0)
        self.queue_completion(first)
        self.assertEqual(self.run_job(first), "complete")
        self.queue_completion(second)
        self.assertEqual(self.run_job(second), "complete")
        self.assertEqual(second.duplicate_count, 1)
        self.assertTrue(second.rows.get().duplicate)
        self.assertFalse(second.observations.exists())
        self.assertEqual(VehicleLocationEvidence.objects.count(), 1)

    def test_all_skipped_reviewed_assignment_blocks_deletion_in_product_and_admin(self):
        first = self.batch()
        self.queue_completion(first)
        self.assertEqual(self.run_job(first), "complete")
        second = self.batch()
        self.vehicle = Vehicle.objects.create(case=self.case, model="Second")
        self.queue_completion(second)
        self.assertEqual(self.run_job(second), "complete")
        self.assertIsNone(second.selected_vehicle_id)
        self.assertFalse(second.observations.exists())
        with self.assertRaises(CaseDeletionBlocked):
            delete_case_record(self.vehicle, self.case.pk)

        owner = self.users["owner"]
        owner.is_staff = owner.is_superuser = True
        owner.save(update_fields=("is_staff", "is_superuser"))
        self.login("owner")
        delete = reverse("vehicle:delete", args=(self.case.pk, self.vehicle.pk))
        review = reverse("geo:vehicle_import_review", args=(self.case.pk, second.pk))
        self.assertContains(self.client.get(delete), review)
        self.assertContains(
            self.client.post(delete, {"confirm": "on"}), review, status_code=400
        )
        admin = reverse("admin:vehicle_vehicle_delete", args=(self.vehicle.pk,))
        for response in (
            self.client.get(admin),
            self.client.post(admin, {"post": "yes"}),
        ):
            self.assertContains(response, "linked to a retained location import")
        self.assertTrue(Vehicle.objects.filter(pk=self.vehicle.pk).exists())

    def test_live_claim_blocks_recovery_even_after_a_long_pause(self):
        batch = self.batch(prepare=False)
        token = str(batch.job_token)
        VehicleLocationImport.objects.filter(pk=batch.pk).update(
            status="running", progress_at=timezone.now().replace(year=2001)
        )
        claimed, release = Event(), Event()

        def hold_claim():
            try:
                with worker_attempt(token):
                    claimed.set()
                    release.wait(timeout=10)
            finally:
                connections.close_all()

        def retry():
            return retry_import(
                self.users["editor"], self.case.pk, batch.pk, expected_attempt=token
            )

        with ThreadPoolExecutor(1) as executor:
            live = executor.submit(hold_claim)
            try:
                self.assertTrue(claimed.wait(timeout=5))
                with self.assertRaisesMessage(ValidationError, "still active"):
                    retry()
            finally:
                release.set()
            live.result()
        replacement = retry()
        self.assertNotEqual(str(replacement.job_token), token)
        self.assertEqual(replacement.attempts, 2)
        with self.assertRaisesMessage(ValidationError, "changed"):
            retry()
        self.assertEqual(process_import(batch.pk, token), "queued")
        self.assertEqual(self.run_job(replacement), "review")
        self.assertEqual(replacement.rows.count(), 1)

    def test_abandoned_final_claim_closes_without_another_delivery(self):
        batch = self.batch(prepare=False)
        VehicleLocationImport.objects.filter(pk=batch.pk).update(
            status="running", progress_at=timezone.now(), attempts=3
        )
        self.login("owner")
        url = reverse("geo:vehicle_import_review", args=(self.case.pk, batch.pk))
        response = self.client.get(url)
        self.assertContains(response, "Last progress")
        self.assertContains(response, "Check final attempt")
        self.assertContains(response, f'value="{batch.job_token}"')
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertNotContains(response, "worker_stopped")
        response = self.client.post(
            url,
            {"action": "retry", "expected_attempt": str(batch.job_token)},
            follow=True,
        )
        self.assertContains(response, "The final attempt was interrupted")
        self.assertNotContains(response, "queued for another attempt")
        batch.refresh_from_db()
        self.assertEqual((batch.status, batch.attempts), ("failed", 3))

    def test_retry_with_missing_target_reopens_review_with_remaining_attempts(self):
        batch = self.batch()
        self.queue_completion(batch)
        for attempt, status in enumerate(("failed", "running"), start=2):
            old_token = batch.job_token
            saved = VehicleLocationImport.objects.filter(pk=batch.pk)
            saved.update(status=status, progress_at=timezone.now())
            with self.assertRaises(CaseDeletionBlocked):
                delete_case_record(self.vehicle, self.case.pk)
            # Simulate a mapping left by an earlier release.
            saved.update(vehicle_mapping={"0": str(uuid4())})
            batch = retry_import(
                self.users["editor"],
                self.case.pk,
                batch.pk,
                expected_attempt=str(old_token),
            )
            self.assertEqual(batch.status, "review")
            self.assertEqual(batch.error_code, "vehicle_unavailable")
            self.assertNotEqual(old_token, batch.job_token)
            self.queue_completion(batch)
            self.assertEqual(batch.attempts, attempt)
        self.assertEqual(self.run_job(batch), "complete")
        self.assertEqual(batch.observations.get().vehicle, self.vehicle)

    def test_failed_publication_retries_without_reassignment_for_same_confirmer(self):
        batch = self.batch()
        self.queue_completion(batch)
        VehicleLocationImport.objects.filter(pk=batch.pk).update(status="failed")
        retried = retry_import(self.users["editor"], self.case.pk, batch.pk)
        self.assertEqual(retried.attempts, 2)
        self.assertEqual(self.run_job(retried), "complete")
        self.assertEqual(retried.observations.get().uploaded_by, self.users["editor"])

    def test_deleted_matches_stop_suppressing_the_first_row_across_chunks(self):
        first = self.batch()
        self.queue_completion(first)
        self.assertEqual(self.run_job(first), "complete")
        row = parse_csv(csv_content(), "UTC")[0].raw
        with patch("geo.vehicle_import_jobs.CHUNK_SIZE", 1):
            second = self.batch(csv_content(row, row))
            self.assertEqual(second.duplicate_count, 2)
            self.queue_completion(second)
            first.observations.all().delete()
            self.assertEqual(self.run_job(second), "complete")
        self.assertEqual(second.duplicate_count, 1)
        self.assertEqual(second.observations.get().source_row, 2)
        self.assertEqual(
            list(second.rows.values_list("duplicate", flat=True)), [False, True]
        )

    def test_v1_jobs_retain_their_original_rules_and_can_still_complete(self):
        for speed in ("-", "0 km/h"):
            with self.subTest(speed=speed):
                batch = self.batch(csv_content(**{"Speed": speed}), prepare=False)
                VehicleLocationImport.objects.filter(pk=batch.pk).update(
                    parser_version="asset-location.v1"
                )
                self.assertEqual(self.run_job(batch), "review")
                self.assertEqual(batch.invalid_count, int(speed == "-"))
                if speed == "-":
                    with self.assertRaises(ValidationError):
                        self.queue_completion(batch)
                    self.assertFalse(batch.observations.exists())
                else:
                    self.queue_completion(batch)
                    self.assertEqual(self.run_job(batch), "complete")
                    item = batch.observations.get()
                    self.assertEqual(item.speed_kmh, 0)
                    self.assertEqual(
                        item.original_data()["import"]["parser_version"],
                        "asset-location.v1",
                    )

    def test_eof_checksum_failure_never_publishes_or_marks_review_ready(self):
        row = parse_csv(csv_content(), "UTC")[0].raw
        batch = self.batch(csv_content(row, row | {"Heading": "E"}), prepare=False)
        with batch.document.file.storage.open(
            batch.document.file.name, "wb"
        ) as original:
            original.write(csv_content(row, row | {"Heading": "W"}))
        with patch("geo.vehicle_import_jobs.CHUNK_SIZE", 1):
            self.assertEqual(self.run_job(batch), "failed")
        self.assertEqual(batch.error_code, "source_invalid")
        self.assertEqual(batch.row_count, 0)
        self.assertIsNone(batch.completed_at)
        self.assertFalse(batch.observations.exists())

    def test_job_deadline_groups_and_operator_byte_bounds_fail_recoverably(self):
        deadline = self.batch(prepare=False)
        with patch("geo.vehicle_import_jobs.MAX_JOB_SECONDS", -1):
            self.assertEqual(self.run_job(deadline), "failed")
        self.assertEqual(deadline.error_code, "limit_exceeded")
        row = parse_csv(csv_content(), "UTC")[0].raw
        groups = self.batch(
            csv_content(row, row | {"Asset": "Another asset"}), prepare=False
        )
        with patch("geo.vehicle_import_jobs.MAX_GROUPS", 1):
            self.assertEqual(self.run_job(groups), "failed")
        self.assertEqual(groups.error_code, "limit_exceeded")
        byte_limit = self.batch(prepare=False)
        with self.settings(PANDECT_MAX_FILE_BYTES=100):
            self.assertEqual(self.run_job(byte_limit), "failed")
        self.assertEqual(byte_limit.error_code, "source_invalid")
        self.assertFalse(VehicleLocationEvidence.objects.exists())

    def test_cross_case_source_corruption_records_safe_failure_after_claim(self):
        batch = self.batch(prepare=False)
        DocumentEvidence.objects.filter(pk=batch.document_id).update(
            case=self.other_case
        )
        self.assertEqual(self.run_job(batch), "failed")
        self.assertEqual(batch.error_code, "source_invalid")
        self.assertFalse(batch.rows.exists())
        self.assertFalse(VehicleLocationEvidence.objects.exists())

    def test_access_removed_during_final_chunk_rolls_back_publication(self):
        batch = self.batch()
        self.queue_completion(batch)
        create = VehicleLocationEvidence.objects.bulk_create

        def revoke_after_insert(items, **kwargs):
            result = create(items, **kwargs)
            self.case.memberships.filter(user=self.users["editor"]).update(
                role="viewer"
            )
            return result

        with patch.object(
            VehicleLocationEvidence.objects,
            "bulk_create",
            side_effect=revoke_after_insert,
        ):
            self.assertEqual(self.run_job(batch), "failed")
        self.assertEqual(batch.error_code, "access_removed")
        self.assertIsNone(batch.completed_at)
        self.assertFalse(batch.observations.exists())

    def test_queued_imports_require_current_email_verification(self):
        pending = self.batch(prepare=False)
        staged = self.batch()
        self.queue_completion(staged)
        EmailAddress.objects.filter(user=self.users["editor"]).update(verified=False)

        with patch("geo.vehicle_import_jobs.iter_import") as read_source:
            for batch in (pending, staged):
                with self.subTest(phase=batch.phase):
                    self.assertEqual(self.run_job(batch), "failed")
                    self.assertEqual(batch.error_code, "access_removed")
                    self.assertIsNone(batch.completed_at)
            read_source.assert_not_called()
        self.assertFalse(pending.rows.exists())
        self.assertEqual(staged.rows.count(), 1)
        self.assertFalse(VehicleLocationEvidence.objects.exists())

        self.login("owner")
        url = reverse("geo:vehicle_import_review", args=(self.case.pk, staged.pk))
        review = self.client.post(url, {"action": "retry"}, follow=True)
        self.assertContains(review, "Another investigator confirmed this import")
        self.assertContains(review, f'value="{self.vehicle.pk}" selected')
        staged.refresh_from_db()
        self.assertEqual(staged.requested_by, self.users["editor"])
        self.assertEqual(self.run_job(staged), "review")
        self.assertFalse(staged.observations.exists())
        data = {"vehicle_0": str(self.vehicle.pk)}
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.assertEqual(
            self.client.post(url, data | {"confirm": "on"}).status_code, 302
        )
        staged.refresh_from_db()
        self.assertEqual(staged.attempts, 2)
        self.assertEqual(self.run_job(staged), "complete")
        self.assertEqual(staged.observations.get().uploaded_by, self.users["owner"])

        graph, files = capture(self.case)
        destination = {}
        for row in files:
            key = f"evidence/cases/{self.case.pk}/{row['model']}/{uuid4().hex}"
            path = self.media_root / key
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((self.media_root / row["key"]).read_bytes())
            destination[row["id"]] = key
        self.case.delete()
        with transaction.atomic():
            insert(graph, self.users["owner"], "Restored case", destination)
        restored = VehicleLocationImport.objects.get(pk=staged.pk)
        self.assertEqual(restored.uploaded_by.historical_attribution.label, "editor")
        self.assertEqual(restored.requested_by.historical_attribution.label, "owner")
        self.assertEqual(restored.observations.get().uploaded_by, restored.requested_by)
