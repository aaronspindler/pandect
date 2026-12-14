from copy import deepcopy
from uuid import UUID, uuid4

from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse

from cases.deletion import CaseDeletionBlocked, case_deletion_review, delete_case_record
from cases.models import CaseMembership
from cases.transfer_graph import capture
from cases.transfer_large_records import DiskRecords
from cases.transfer_publication import insert
from cases.transfer_records import GraphError
from cases.transfer_validation import validate
from core.evidence.deletion import execute_deletion, plan_deletion
from core.tests.testing import EvidenceViewTestMixin
from geo.models import DeviceAssociationReview, VehicleLocationImport
from geo.tests.testing import csv_content, parse_csv, publish_locations
from vehicle.models import Vehicle


@override_settings(PANDECT_AIRGAP=True)
class DeviceAssociationTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.users["owner"]
        self.editor = self.users["editor"]
        self.row = parse_csv(csv_content(), "UTC")[0].raw
        self.vehicle.license_plate = "SHARED"
        self.vehicle.save()
        self.alternative = Vehicle.objects.create(
            pk=UUID("abcdef01-2345-4678-9012-3456789abcde"),
            case=self.case,
            model="Blue van",
            license_plate="SHARED",
            vin="VIN-1",
        )
        self.first = publish_locations(self.vehicle, self.editor, "first.csv")
        self.second = publish_locations(self.alternative, self.owner, "second.csv")
        self.detail = self.comparison(self.first, self.second)
        self.login("owner")

    def comparison(self, first, second, group=0):
        return reverse(
            "geo:device_association",
            args=(self.case.pk, first.pk, group, second.pk),
        )

    def overview(self, batch):
        return reverse("geo:vehicle_import_review", args=(self.case.pk, batch.pk))

    def decide(self, decision="unresolved", revision=None):
        if revision is None:
            revision = self.client.get(self.detail).context["revision"]
        return self.client.post(
            self.detail, {"decision": decision, "revision": revision}
        )

    def test_competing_confirmations_show_skips_and_ambiguous_plates_without_sightings(
        self,
    ):
        self.assertFalse(self.second.observations.exists())
        self.assertContains(self.client.get(self.overview(self.first)), self.detail)
        self.login("viewer")
        response = self.client.get(self.detail)
        for batch, actor, vehicle in (
            (self.first, "editor", self.vehicle),
            (self.second, "owner", self.alternative),
        ):
            self.assertContains(response, f"Confirmed by {actor}")
            self.assertContains(
                response, self.overview(batch) + "?assignment=0#assignment-0"
            )
            self.assertContains(
                response, self.url("detail", batch.document, "document")
            )
            self.assertContains(
                response, reverse("vehicle:detail", args=(self.case.pk, vehicle.pk))
            )
        self.assertContains(response, "Plate SHARED", count=2)
        self.assertContains(response, "Serial Number is not a VIN")
        self.assertContains(response, "uses no sightings")
        self.assertContains(response, "000000000000123")
        self.assertContains(response, "Row 2", count=2)
        self.assertContains(response, "Possible duplicate skipped")
        self.assertContains(
            response,
            self.url("detail", self.first.observations.get(), "vehicle-location"),
        )
        self.assertNotContains(response, "Save decision")
        self.assertEqual(self.decide().status_code, 403)

    def test_reused_partial_labels_and_same_assignments_do_not_link(self):
        variants = (
            {"Asset": ""},
            {"Serial Number": " "},
            {"Asset": "Another asset"},
            {"Serial Number": "123"},
            {"Asset": "synthetic van"},
            {"Serial Number": self.row["Serial Number"] + " "},
        )
        incomplete = publish_locations(
            self.alternative,
            self.editor,
            "partial.csv",
            *(self.row | changes for changes in variants),
        )
        page = self.client.get(self.overview(incomplete))
        self.assertContains(page, "2 assignments excluded")
        self.assertContains(page, "Asset missing")
        self.assertContains(page, "Serial Number missing")
        self.assertFalse(page.context["disputes"])
        same = publish_locations(self.vehicle, self.owner, "unchanged.csv")
        for invalid in (self.first, same, incomplete):
            url = self.comparison(self.first, invalid)
            self.assertEqual(self.client.get(url).status_code, 404)
            self.assertEqual(self.client.post(url).status_code, 404)
        self.assertEqual(
            self.client.get(self.comparison(self.first, self.second, 100)).status_code,
            404,
        )

    def test_paginated_rows_use_original_numbers_and_exact_group_even_if_order_changes(
        self,
    ):
        multiple = publish_locations(
            self.alternative,
            self.owner,
            "multiple.csv",
            self.row | {"Asset": "Unrelated"},
            *(self.row | {"Address": f"Place {i}"} for i in range(26)),
            self.row,
            keep=True,
        )
        url = self.comparison(multiple, self.first, 1)
        page = self.client.get(url)
        self.assertContains(page, "Inspect 27 CSV rows")
        self.assertContains(page, "Place 0<")
        self.assertNotContains(page, "Unrelated")
        self.assertNotContains(page, "Place 25")
        next_page = self.client.get(url, {"source_rows": 2})
        self.assertContains(next_page, "Place 25")
        self.assertContains(next_page, "Row 29")
        self.assertContains(next_page, "Possible duplicate kept")
        self.assertEqual(page.context["revision"], next_page.context["revision"])

    def test_largest_label_set_pages_disputes_separately_from_observations(self):
        rows = [
            self.row | {"Asset": f"Asset {number}", "Serial Number": f"{number:04}"}
            for number in range(100)
        ]
        current = publish_locations(self.vehicle, self.owner, "fleet.csv", *rows)
        other = publish_locations(self.alternative, self.editor, "reused.csv", *rows)
        page = self.client.get(self.overview(current), {"page": 2, "disputes": 4})
        self.assertEqual(page.context["disputes"].paginator.count, 100)
        self.assertEqual(len(page.context["disputes"]), 25)
        self.assertEqual(page.context["observations"].number, 2)
        self.assertContains(page, self.comparison(current, other, 99))
        self.assertNotContains(page, self.comparison(current, other, 0))

    def test_invalid_or_unconfirmed_rows_cannot_authorize_a_decision(self):
        revision = self.client.get(self.detail).context["revision"]
        self.first.requested_by = self.owner
        with self.assertRaisesMessage(ValidationError, "cannot change"):
            self.first.save()
        self.first.rows.update(fingerprint="0" * 64)
        self.assertEqual(self.decide("rejected", revision).status_code, 404)
        self.assertFalse(DeviceAssociationReview.objects.exists())

    def test_append_only_decisions_shared_from_both_imports_leave_originals_unchanged(
        self,
    ):
        observation = self.first.observations.get()
        original = observation.original_bytes(), observation.sha256
        before = list(
            VehicleLocationImport.objects.values_list(
                "vehicle_mapping", "document__sha256"
            )
        )
        case_revision = case_deletion_review(self.case)[1]
        self.login("editor")
        self.assertEqual(self.decide("guess").status_code, 400)
        for decision in ("accepted", "rejected", "unresolved"):
            self.assertEqual(self.decide(decision).status_code, 302)
        reviews = list(DeviceAssociationReview.objects.all())
        self.assertEqual(
            [r.decision for r in reviews], ["unresolved", "rejected", "accepted"]
        )
        self.assertEqual({r.reviewed_by_id for r in reviews}, {self.editor.pk})
        self.assertEqual(len({r.source_sha256 for r in reviews}), 1)
        self.assertNotEqual(case_revision, case_deletion_review(self.case)[1])
        with self.assertRaises(ValidationError):
            reviews[0].save()
        opposite = self.client.get(self.comparison(self.second, self.first))
        self.assertEqual(opposite.context["latest"], reviews[0])
        self.assertContains(opposite, "Review history · 3")
        observation.refresh_from_db()
        self.assertEqual((observation.original_bytes(), observation.sha256), original)
        self.assertEqual(
            list(
                VehicleLocationImport.objects.values_list(
                    "vehicle_mapping", "document__sha256"
                )
            ),
            before,
        )

    def test_stale_decisions_changed_details_and_archived_sources_require_review(self):
        revision = self.client.get(self.detail).context["revision"]
        self.assertEqual(self.decide("accepted", revision).status_code, 302)
        stale = self.decide("rejected", revision)
        self.assertContains(stale, "This comparison changed", status_code=409)
        self.assertEqual(stale.context["form"]["decision"].value(), "rejected")
        self.vehicle.color = "Green"
        self.vehicle.save()
        stale = self.decide("rejected", stale.context["revision"])
        self.assertContains(stale, "Green", status_code=409)
        self.assertContains(stale, "changed since this decision", status_code=409)
        self.client.post(self.url("archive", self.first.document, "document"))
        self.assertContains(
            self.client.get(self.detail), "Both source CSVs must be active"
        )
        self.assertEqual(self.decide().status_code, 409)
        self.assertEqual(DeviceAssociationReview.objects.count(), 1)

    def test_foreign_assignments_sources_and_revoked_access_are_denied(self):
        outsider = self.users["outsider"]
        self.login("outsider")
        self.assertEqual(self.client.get(self.detail).status_code, 404)
        self.assertEqual(self.client.post(self.detail).status_code, 404)
        foreign = Vehicle.objects.create(case=self.other_case, model="Foreign van")
        external = publish_locations(foreign, outsider, "external.csv")
        CaseMembership.objects.create(
            case=self.other_case, user=self.editor, role="editor"
        )
        self.login("editor")
        self.assertEqual(
            self.client.get(self.comparison(self.first, external)).status_code, 404
        )
        revision = self.client.get(self.detail).context["revision"]
        self.case.memberships.filter(user=self.editor).delete()
        self.assertEqual(self.decide("accepted", revision).status_code, 404)
        self.login("owner")
        VehicleLocationImport.objects.filter(pk=self.second.pk).update(
            vehicle_mapping={"0": str(foreign.pk)}
        )
        self.assertNotContains(
            self.client.get(self.overview(self.first)), "Foreign van"
        )
        self.assertEqual(self.client.get(self.detail).status_code, 404)
        self.assertEqual(self.decide("accepted", revision).status_code, 404)
        self.assertFalse(DeviceAssociationReview.objects.exists())

    def capture_skipped_assignment(self):
        self.assertFalse(self.second.observations.exists())
        self.assertIsNone(self.second.selected_vehicle_id)
        graph, _ = capture(self.case)
        return graph, next(
            row
            for row in graph["records"]["geo.vehiclelocationimport"]
            if row["id"] == str(self.second.pk)
        )

    def test_transfer_rejects_changed_spelling_of_reviewed_skipped_assignment(self):
        self.assertEqual(self.decide("accepted").status_code, 302)
        graph, skipped = self.capture_skipped_assignment()
        skipped["vehicle_mapping"]["0"] = str(self.alternative.pk).upper()
        with self.assertRaisesMessage(GraphError, "vehicle import"):
            validate(graph)
        with DiskRecords.open(1024**2) as records:
            large, _ = capture(self.case, records=records)
            records.replace("geo.vehiclelocationimport", skipped)
            with self.assertRaisesMessage(GraphError, "vehicle import"):
                validate(large)
        self.alternative.delete()
        with self.assertRaisesMessage(GraphError, "case vehicle"):
            capture(self.case)

    def test_transfer_keeps_skipped_assignments_to_previously_deleted_vehicles(self):
        # Older releases allowed deletion when all rows were skipped.
        vehicle_id = str(self.alternative.pk)
        self.alternative.delete()
        graph, skipped = self.capture_skipped_assignment()
        self.assertEqual(skipped["vehicle_mapping"], {"0": vehicle_id})
        for mapping in (
            {},
            {"0": vehicle_id.upper()},
            {"0": vehicle_id.replace("-", "", 1) + "-"},
            {"1": vehicle_id},
            {"0": vehicle_id, "1": vehicle_id},
        ):
            with (
                self.subTest(mapping=mapping),
                self.assertRaisesMessage(GraphError, "vehicle import"),
            ):
                skipped["vehicle_mapping"] = mapping
                validate(graph)

    def test_old_mixed_case_assignment_blocks_deletion_but_cannot_support_review(self):
        revision = self.client.get(self.detail).context["revision"]
        VehicleLocationImport.objects.filter(pk=self.second.pk).update(
            vehicle_mapping={"0": str(self.alternative.pk).capitalize()}
        )
        with self.assertRaises(CaseDeletionBlocked):
            delete_case_record(self.alternative, self.case.pk)
        self.assertEqual(self.decide("accepted", revision).status_code, 404)
        self.assertFalse(DeviceAssociationReview.objects.exists())

    def test_review_travels_with_attribution_and_is_removed_with_either_source(self):
        self.assertEqual(self.decide().status_code, 302)
        graph, files = capture(self.case)
        broken = deepcopy(graph)
        broken["records"]["geo.deviceassociationreview"][0]["source_sha256"] = "0" * 64
        with self.assertRaisesMessage(GraphError, "device association"):
            validate(broken)
        destination = {}
        for row in files:
            key = f"evidence/cases/{self.case.pk}/{row['model']}/{uuid4().hex}"
            path = self.media_root / key
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((self.media_root / row["key"]).read_bytes())
            destination[row["id"]] = key
        self.case.delete()
        self.assertFalse(DeviceAssociationReview.objects.exists())
        with transaction.atomic():
            self.case = insert(graph, self.owner, "Restored", destination)
        review = DeviceAssociationReview.objects.get()
        self.assertEqual(review.reviewed_by.historical_attribution.label, "owner")
        self.assertEqual(self.client.get(self.detail).context["latest"], review)
        for batch in VehicleLocationImport.objects.all():
            plan = plan_deletion(batch.document, "document")
            self.assertFalse(plan.blocker)
            self.assertIn(str(review.pk), {item["id"] for item in plan.entries})
        self.owner.is_superuser = True
        execute_deletion(plan, self.owner)
        self.assertFalse(DeviceAssociationReview.objects.exists())
        self.assertEqual(VehicleLocationImport.objects.count(), 1)
        self.assertEqual(self.case.vehicles.count(), 2)
