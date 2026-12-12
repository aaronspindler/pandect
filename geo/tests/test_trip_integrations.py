"""Saved trip invalidation at the evidence/import/deletion boundaries."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.evidence.deletion import execute_deletion, plan_deletion, plan_deletions
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from geo.models import (
    VehicleLocationEvidence,
    VehicleLocationImport,
    VehicleTripGeneration,
    VehicleTripInput,
    VehicleTripState,
)
from geo.tests.testing import LOCAL_GEOCODER
from geo.trip_jobs import process_trips
from geo.trip_processing import (
    invalidate_vehicle_trips,
    prepare_case_trips,
    saved_trips,
)
from vehicle.models import Vehicle


class TripEvidenceIntegrationTests(EvidenceViewTestMixin, TestCase):
    def source(self, minute, address, **values):
        return VehicleLocationEvidence.objects.create(
            **(
                {
                    "case": self.case,
                    "vehicle": self.vehicle,
                    "uploaded_by": self.users["owner"],
                    "title": "Retained vehicle observation",
                    "address": address,
                    "observed_at": datetime(2026, 11, 1, tzinfo=UTC)
                    + timedelta(minutes=minute),
                }
                | values
            )
        )

    def build(self):
        generations = prepare_case_trips(self.users["owner"], self.case.pk)
        for generation in generations:
            for _ in range(10):
                generation.refresh_from_db()
                if generation.status != "queued":
                    break
                process_trips(str(generation.pk), str(generation.token))
            generation.refresh_from_db()
            self.assertEqual(generation.status, "complete", generation.error_code)
        return generations[0]

    def test_add_archive_restore_and_duplicate_submission_queue_atomically(self):
        self.source(0, "10 Example Street")
        self.source(5, "20 Example Street")
        self.build()
        self.login("editor")
        payload = self.payload(
            "vehicle-location",
            address="30 Example Street",
            observed_at="2026-11-01T00:10:00Z",
        )
        response = self.client.post(
            self.url("create"), payload, HTTP_ACCEPT="application/json"
        )
        self.assertEqual(response.status_code, 201, response.content)
        source = VehicleLocationEvidence.objects.get(pk=response.json()["id"])
        state = VehicleTripState.objects.get(vehicle=self.vehicle)
        self.assertIsNone(state.current_generation_id)
        self.assertFalse(saved_trips(self.case).exists())
        count = VehicleTripGeneration.objects.count()
        retry = self.client.post(
            self.url("create"), payload, HTTP_ACCEPT="application/json"
        )
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(VehicleTripGeneration.objects.count(), count)
        self.build()
        for action in ("archive", "restore"):
            response = self.client.post(self.url(action, source, "vehicle-location"))
            self.assertEqual(response.status_code, 302)
            self.assertFalse(saved_trips(self.case).exists())
            self.build()
        with patch("geo.tasks.process_vehicle_trips") as task:
            task.enqueue.side_effect = RuntimeError
            with self.assertRaises(RuntimeError):
                self.client.post(self.url("archive", source, "vehicle-location"))
        source.refresh_from_db()
        self.assertFalse(source.is_archived)
        self.assertTrue(saved_trips(self.case).exists())

    def test_deletion_inventory_includes_generation_even_for_nontrip_input(self):
        self.source(0, "10 Example Street")
        self.source(5, "20 Example Street")
        untimed = self.source(10, "30 Example Street", observed_at=None)
        generation = self.build()
        self.assertFalse(
            generation.trips.filter(sources__input__observation=untimed).exists()
        )
        plan = plan_deletion(untimed, "vehicle-location")
        self.assertFalse(plan.blocker)
        self.assertIn(str(generation.pk), {entry["id"] for entry in plan.entries})
        actor = self.users["viewer"]
        actor.is_superuser = True
        actor.save(update_fields=("is_superuser",))
        execute_deletion(plan, actor)
        self.assertFalse(
            VehicleTripGeneration.objects.filter(pk=generation.pk).exists()
        )
        self.assertFalse(VehicleTripInput.objects.exists())
        self.assertFalse(saved_trips(self.case).exists())
        self.build()
        self.assertTrue(saved_trips(self.case).exists())

    def test_viewer_superuser_deletes_archived_input_without_hiding_current_trips(self):
        self.source(0, "10 Example Street")
        self.source(5, "20 Example Street")
        archived = self.source(10, "30 Example Street")
        obsolete = self.build()
        self.login("editor")
        response = self.client.post(self.url("archive", archived, "vehicle-location"))
        self.assertEqual(response.status_code, 302)
        current = self.build()
        trips = list(saved_trips(self.case).values_list("pk", flat=True))
        self.assertTrue(trips)

        actor = self.users["viewer"]
        actor.is_superuser = True
        actor.save(update_fields=("is_superuser",))
        self.login("viewer")
        url = self.url("delete", archived, "vehicle-location")
        review = self.client.get(url)
        self.assertEqual(review.status_code, 200)
        manifest = self.client.get(url, {"download": "manifest"})
        inventory = b"".join(manifest.streaming_content).decode()
        self.assertIn(str(obsolete.pk), inventory)
        self.assertNotIn(str(current.pk), inventory)
        response = self.client.post(
            url, {"confirm": "on", "revision": review.context["deletion_revision"]}
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            VehicleLocationEvidence.objects.filter(pk=archived.pk).exists()
        )
        self.assertFalse(VehicleTripGeneration.objects.filter(pk=obsolete.pk).exists())
        state = VehicleTripState.objects.get(vehicle=self.vehicle)
        self.assertEqual(state.current_generation_id, current.pk)
        self.assertEqual(state.revision, current.revision)
        self.assertEqual(
            list(saved_trips(self.case).values_list("pk", flat=True)), trips
        )

    def test_archived_input_still_linked_to_current_generation_queues_rebuild(self):
        self.source(0, "10 Example Street")
        self.source(5, "20 Example Street")
        archived = self.source(10, "30 Example Street")
        current = self.build()
        actor = self.users["owner"]
        actor.is_superuser = True
        actor.save(update_fields=("is_superuser",))
        # An out-of-band archive leaves the retained generation dependency intact.
        VehicleLocationEvidence.objects.filter(pk=archived.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=actor,
        )

        plan = plan_deletion(archived, "vehicle-location")
        self.assertFalse(plan.blocker)
        self.assertIn(str(current.pk), {entry["id"] for entry in plan.entries})
        execute_deletion(plan, actor)

        state = VehicleTripState.objects.get(vehicle=self.vehicle)
        replacement = state.generations.get()
        self.assertIsNone(state.current_generation_id)
        self.assertEqual(state.revision, current.revision + 1)
        self.assertEqual(replacement.status, "queued")
        self.assertEqual(replacement.total_sources, 2)
        self.assertEqual(self.build().pk, replacement.pk)

    def test_bulk_import_deletion_preserves_unrelated_pending_trip_processing(self):
        owner = self.users["owner"]
        other_vehicle = Vehicle.objects.create(case=self.case, model="Other vehicle")
        documents = []
        for vehicle, archived in ((self.vehicle, True), (other_vehicle, False)):
            document = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=owner,
                title="Synthetic vehicle export",
                file=SimpleUploadedFile("vehicle.csv", b"Address\n30 Example Street\n"),
            )
            batch = VehicleLocationImport.objects.create(
                case=self.case, uploaded_by=owner, document=document, timezone="UTC"
            )
            self.source(
                10,
                "30 Example Street",
                vehicle=vehicle,
                import_batch=batch,
                source_row=2,
                raw_row={"Address": "30 Example Street"},
                is_archived=archived,
                archive_changed_at=timezone.now() if archived else None,
                archive_changed_by=owner if archived else None,
            )
            documents.append(document)
        self.source(0, "10 Example Street")
        self.source(5, "20 Example Street")
        pending = {
            row.vehicle_id: row for row in prepare_case_trips(owner, self.case.pk)
        }
        unrelated, affected = pending[self.vehicle.pk], pending[other_vehicle.pk]
        actor = self.users["viewer"]
        actor.is_superuser = True
        actor.save(update_fields=("is_superuser",))

        plan = plan_deletions(documents, "document")
        self.assertFalse(plan.blocker)
        execute_deletion(plan, actor)

        self.assertFalse(VehicleLocationImport.objects.exists())
        self.assertFalse(
            VehicleLocationEvidence.objects.filter(import_batch__isnull=False).exists()
        )
        affected.refresh_from_db()
        self.assertEqual(affected.status, "superseded")
        self.assertEqual(
            process_trips(str(unrelated.pk), str(unrelated.token)), "queued"
        )
        unrelated.refresh_from_db()
        self.assertEqual(
            process_trips(str(unrelated.pk), str(unrelated.token)), "complete"
        )
        self.assertTrue(saved_trips(self.case).filter(generation=unrelated).exists())

    def test_processing_trip_recovery_refuses_stale_and_unverified_work(
        self,
    ):
        owner = self.users["owner"]
        self.source(0, "10 Example Street")
        generation = prepare_case_trips(owner, self.case.pk)[0]
        self.login("owner")
        processing = reverse("core:analysis:processing", args=(self.case.pk,))
        prepare = reverse("geo:prepare_trips", args=(self.case.pk,))
        queued_snapshot = generation.recovery["snapshot"]
        payload = {
            "vehicle_id": self.vehicle.pk,
            "expected_recovery": queued_snapshot,
        }
        response = self.client.get(processing)
        self.assertContains(response, "<summary>Recovery options</summary>", html=True)
        self.assertContains(response, f'value="{queued_snapshot}"')

        current = invalidate_vehicle_trips(owner, self.case, [self.vehicle.pk])[0]
        self.assertEqual(current.pk, generation.pk)
        response = self.client.post(prepare, payload, HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(VehicleTripGeneration.objects.count(), 1)

        VehicleTripGeneration.objects.filter(pk=generation.pk).update(status="running")
        legacy = self.client.get(processing)
        self.assertContains(legacy, "ask an operator to review it")
        self.assertNotContains(legacy, "Check and retry trip processing")
        payload["expected_recovery"] = (
            f"trips/{current.pk}/{current.revision}/running/1/{current.token}"
        )
        response = self.client.post(prepare, payload, HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(VehicleTripGeneration.objects.count(), 1)

        VehicleTripGeneration.objects.filter(pk=current.pk).update(
            progress_at=timezone.now()
        )
        response = self.client.post(prepare, payload)
        self.assertRedirects(response, processing, fetch_redirect_response=False)
        replacement = VehicleTripGeneration.objects.get(previous_generation=generation)
        self.assertEqual(replacement.attempts, 2)

        response = self.client.post(prepare, payload, HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 400)
        replacement.refresh_from_db()
        self.assertEqual(replacement.status, "queued")
        self.assertEqual(VehicleTripGeneration.objects.count(), 2)

    def test_processing_address_recovery_refuses_a_stale_attempt(self):
        owner = self.users["owner"]
        self.source(0, "10 Example Street")
        generation = self.build()
        with self.settings(**LOCAL_GEOCODER):
            generation = prepare_case_trips(owner, self.case.pk)[0]
            VehicleTripGeneration.objects.filter(pk=generation.pk).update(
                geocode_status="failed"
            )
            self.login("owner")
            query = {"trips_page": 1}
            processing = reverse(
                "core:analysis:processing", args=(self.case.pk,), query=query
            )
            prepare = reverse("geo:prepare_trips", args=(self.case.pk,), query=query)
            payload = {
                "vehicle_id": self.vehicle.pk,
                "expected_recovery": (
                    f"addresses/{generation.pk}/{generation.revision}/failed/1/{generation.token}"
                ),
            }
            self.assertContains(
                self.client.get(processing), f'value="{payload["expected_recovery"]}"'
            )
            response = self.client.post(prepare, payload)
            self.assertRedirects(response, processing, fetch_redirect_response=False)
            generation.refresh_from_db()
            self.assertEqual(generation.geocode_attempts, 2)

            VehicleTripGeneration.objects.filter(pk=generation.pk).update(
                geocode_status="failed"
            )
            response = self.client.post(
                prepare, payload, HTTP_ACCEPT="application/json"
            )
            self.assertEqual(response.status_code, 400)
            generation.refresh_from_db()
            self.assertEqual(generation.geocode_attempts, 2)
            self.assertEqual(generation.geocode_status, "failed")

    def test_processing_history_and_whole_case_deletion(self):
        self.source(0, "10 Example Street")
        self.source(5, "20 Example Street")
        generation = self.build()
        for geocode_status in ("queued", "complete"):
            VehicleTripGeneration.objects.filter(pk=generation.pk).update(
                geocode_status=geocode_status
            )
            for role in ("owner", "editor", "viewer"):
                self.login(role)
                response = self.client.get(
                    reverse("core:analysis:processing", args=(self.case.pk,)),
                    {"history": "1"},
                )
                self.assertContains(response, str(self.vehicle))
                self.assertContains(
                    response,
                    "Trip processing history",
                    count=int(geocode_status == "complete"),
                )
                self.assertContains(
                    response,
                    "Preparing local address lookups",
                    count=int(geocode_status == "queued"),
                )
        self.case.delete()
        self.assertFalse(
            VehicleTripGeneration.objects.filter(pk=generation.pk).exists()
        )
        self.assertFalse(VehicleTripInput.objects.exists())
