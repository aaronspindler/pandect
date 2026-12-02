import csv
import hashlib
import io
import json
from decimal import Decimal
from unittest.mock import patch

from allauth.account.models import EmailAddress
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.http import Http404
from django.test import TestCase
from django.utils import timezone

from core.analysis.errors import AnalysisError
from core.storage import open_private_file
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from geo.mitrail_history import SOURCE, link_history
from geo.models import (
    VehicleLocationEvidence,
    VehicleLocationGpsLink,
    VehicleLocationImport,
)
from geo.tests.testing import csv_content, parse_csv
from geo.vehicle_imports import MITRAIL_HISTORY_HEADERS
from vehicle.models import Vehicle

EXPORT_ZONE = "America/Toronto"
ONE_HOUR_LATER = {
    "Created Time": "2026-09-16 15:57:22",
    "Received Time": "2026-09-16 15:57:25",
}


class MiTrailHistoryTests(EvidenceViewTestMixin, TestCase):
    def observation(self, *, case=None, vehicle=None, **changes):
        case = case or self.case
        user = case.owner
        vehicle = vehicle or self.vehicle
        content = csv_content(**changes)
        document = DocumentEvidence.objects.create(
            case=case,
            uploaded_by=user,
            title="Synthetic asset export",
            file=SimpleUploadedFile("address.csv", content, "text/csv"),
        )
        batch = VehicleLocationImport.objects.create(
            case=case,
            uploaded_by=user,
            document=document,
            status="complete",
            completed_at=timezone.now(),
            timezone=EXPORT_ZONE,
        )
        parsed = parse_csv(content, EXPORT_ZONE)[0]
        return VehicleLocationEvidence.objects.create(
            case=case,
            vehicle=vehicle,
            uploaded_by=user,
            import_batch=batch,
            source_row=2,
            title="Synthetic address observation",
            raw_row=parsed.raw,
            **parsed.values,
        )

    def detailed(self, name, *changes):
        original = parse_csv(csv_content(), EXPORT_ZONE)[0].raw
        row = {column: original.get(column, "") for column in MITRAIL_HISTORY_HEADERS}
        row.update(
            {
                "Created Time": "2026-09-16 14:57:22",
                "Received Time": "2026-09-16 14:57:25",
                "Latitude": "43.611111",
                "Longitude": "-79.388888",
            }
        )
        path = self.media_root / name
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, MITRAIL_HISTORY_HEADERS)
            writer.writeheader()
            writer.writerows(row | change for change in (changes or ({},)))
        return path

    def link(
        self, *paths, apply=False, actor="editor", export_zone=EXPORT_ZONE, offset=0
    ):
        return link_history(
            self.users[actor].pk,
            self.case.pk,
            paths,
            export_zone,
            apply=apply,
            observation_time_offset_minutes=offset,
        )

    def test_cli_previews_then_links_one_original_and_replay_is_idempotent(self):
        observation = self.observation()
        checksum = observation.sha256
        address = observation.address
        path = self.detailed(
            "detailed.csv",
            {"Address": address.upper().replace(", ", ",   ").strip()},
        )
        args = (
            "link_mitrail_history",
            "--case",
            str(self.case.pk),
            "--actor",
            str(self.users["editor"].pk),
            "--timezone",
            EXPORT_ZONE,
            str(path),
        )

        output = io.StringIO()
        call_command(*args, stdout=output)
        self.assertEqual(json.loads(output.getvalue())["eligible"], 1)
        self.assertFalse(VehicleLocationGpsLink.objects.exists())
        self.assertFalse(DocumentEvidence.objects.filter(source=SOURCE).exists())

        output = io.StringIO()
        call_command(*args, "--apply", stdout=output)
        self.assertEqual(json.loads(output.getvalue())["linked"], 1)
        link = VehicleLocationGpsLink.objects.get()
        self.assertEqual(link.observation_id, observation.pk)
        self.assertEqual(link.observation_sha256, checksum)
        self.assertEqual(link.source_row, 2)
        self.assertEqual(link.latitude, Decimal("43.611111"))
        self.assertEqual(link.longitude, Decimal("-79.388888"))
        self.assertEqual(link.timezone, EXPORT_ZONE)
        self.assertEqual(link.observation_time_offset_minutes, 0)
        self.assertEqual(link.document.uploaded_by_id, self.users["editor"].pk)
        original = path.read_bytes()
        self.assertEqual(link.document.sha256, hashlib.sha256(original).hexdigest())
        with open_private_file(link.document, self.case.pk) as stream:
            self.assertEqual(stream.read(), original)
        observation.refresh_from_db()
        self.assertEqual(observation.sha256, checksum)
        self.assertEqual(observation.address, address)
        self.assertIsNone(observation.latitude)
        self.assertIsNone(observation.longitude)

        replay = self.link(path, apply=True)
        self.assertEqual(replay["already_linked"], 1)
        self.assertEqual(replay["linked"], 0)
        self.assertEqual(VehicleLocationEvidence.objects.count(), 1)
        self.assertEqual(VehicleLocationGpsLink.objects.count(), 1)
        self.assertEqual(DocumentEvidence.objects.filter(source=SOURCE).count(), 1)

    def test_requires_exact_device_and_both_times_and_valid_coordinates(self):
        self.observation()
        path = self.detailed(
            "ineligible.csv",
            {"Serial Number": "123"},
            {"Received Time": "2026-09-16 14:57:26"},
            {"Received Time": ""},
            {"Latitude": "90.000001"},
            {"Latitude": "43.6111111"},
        )
        summary = self.link(path, apply=True)
        self.assertEqual(summary["rows"], 5)
        self.assertEqual(summary["unmatched"], 2)
        self.assertEqual(summary["invalid"], 3)
        self.assertEqual(summary["linked"], 0)
        self.assertFalse(DocumentEvidence.objects.filter(source=SOURCE).exists())
        self.assertEqual(
            self.link(self.detailed("zone.csv"), export_zone="UTC")["unmatched"], 1
        )

    def test_ambiguous_observations_and_conflicting_points_are_skipped(self):
        self.observation()
        self.observation(Address="Another original at the same time")
        distinct = {"Received Time": "2026-09-16 14:57:28"}
        self.observation(**distinct)
        summary = self.link(
            self.detailed("first.csv", {}, distinct, distinct),
            self.detailed("second.csv", distinct | {"Longitude": "-80.000000"}),
            apply=True,
        )
        self.assertEqual(summary["ambiguous"], 1)
        self.assertEqual(summary["duplicate_rows"], 1)
        self.assertEqual(summary["conflicting"], 2)
        self.assertEqual(summary["linked"], 0)
        self.assertEqual(VehicleLocationEvidence.objects.count(), 3)

    def test_export_timezone_can_differ_from_the_original_import_timezone(self):
        observation = self.observation()
        path = self.detailed(
            "utc.csv",
            {
                "Created Time": "2026-09-16 18:57:22",
                "Received Time": "2026-09-16 18:57:25",
            },
        )
        self.assertEqual(self.link(path, apply=True, export_zone="UTC")["linked"], 1)
        link = VehicleLocationGpsLink.objects.get()
        self.assertEqual(link.observation_id, observation.pk)
        self.assertEqual(link.timezone, "UTC")

    def test_default_rejects_false_time_collision_and_explicit_offset_links(self):
        collision = self.observation(
            Address="Another location", Speed="5 km/h", Heading="E", Trigger="Moving"
        )
        observation = self.observation(**ONE_HOUR_LATER)
        path = self.detailed("offset.csv")

        default = self.link(path, apply=True)
        self.assertEqual(default["telemetry_mismatch"], 1)
        self.assertEqual(default["linked"], 0)
        self.assertFalse(VehicleLocationGpsLink.objects.exists())

        stdout = io.StringIO()
        call_command(
            "link_mitrail_history",
            "--case",
            str(self.case.pk),
            "--actor",
            str(self.users["editor"].pk),
            "--timezone",
            EXPORT_ZONE,
            "--observation-time-offset-minutes",
            "60",
            "--apply",
            str(path),
            stdout=stdout,
        )
        summary = json.loads(stdout.getvalue())
        self.assertEqual(summary["linked"], 1)
        self.assertEqual(summary["observation_time_offset_minutes"], 60)
        link = VehicleLocationGpsLink.objects.get()
        self.assertEqual(link.observation_id, observation.pk)
        self.assertEqual(link.observation_time_offset_minutes, 60)
        self.assertFalse(
            VehicleLocationGpsLink.objects.filter(observation=collision).exists()
        )

        replay = self.link(path, apply=True, offset=60)
        self.assertEqual(replay["already_linked"], 1)
        self.assertEqual(replay["linked"], 0)

    def test_offset_does_not_choose_between_qualifying_observations(self):
        first = self.observation()
        self.observation(**ONE_HOUR_LATER)
        path = self.detailed("alternative.csv")
        with self.assertRaisesMessage(ValidationError, "offset"):
            self.link(path, offset=1441)
        self.assertEqual(self.link(path, apply=True, offset=60)["ambiguous"], 1)
        self.assertFalse(VehicleLocationGpsLink.objects.exists())

        self.assertEqual(self.link(path, apply=True)["linked"], 1)
        first.is_archived = True
        first.archive_changed_at = timezone.now()
        first.archive_changed_by = self.users["editor"]
        first.save()
        self.assertEqual(self.link(path, apply=True, offset=60)["conflicting"], 1)
        self.assertEqual(VehicleLocationGpsLink.objects.get().observation_id, first.pk)

    def test_same_point_repeated_is_linked_once_without_overwriting_conflicts(self):
        self.observation()
        first = self.detailed("first.csv", {}, {})
        summary = self.link(first, apply=True)
        self.assertEqual(summary["duplicate_rows"], 1)
        self.assertEqual(summary["linked"], 1)
        replacement = self.detailed("new.csv", {"Latitude": "44.000000"})
        self.assertEqual(self.link(replacement, apply=True)["conflicting"], 1)
        self.assertEqual(
            VehicleLocationGpsLink.objects.get().latitude, Decimal("43.611111")
        )
        self.assertEqual(DocumentEvidence.objects.filter(source=SOURCE).count(), 1)

    def test_authorization_case_boundary_and_archived_originals(self):
        observation = self.observation()
        other_vehicle = Vehicle.objects.create(case=self.other_case, model="Test van")
        self.observation(case=self.other_case, vehicle=other_vehicle)
        path = self.detailed("default.csv")
        for role, exception in (("viewer", PermissionDenied), ("outsider", Http404)):
            with self.subTest(role=role), self.assertRaises(exception):
                self.link(path, actor=role, apply=True)
        self.assertEqual(self.link(path)["eligible"], 1)
        document = observation.import_batch.document
        document.is_archived = True
        document.archive_changed_at = timezone.now()
        document.archive_changed_by = self.users["editor"]
        document.save()
        self.assertEqual(self.link(path, apply=True)["unmatched"], 1)
        self.assertFalse(VehicleLocationGpsLink.objects.exists())
        EmailAddress.objects.filter(user=self.users["editor"]).update(verified=False)
        with self.assertRaises(PermissionDenied):
            self.link(path)

    def test_preview_before_migration_and_failed_write_leave_no_sources(self):
        self.observation()
        path = self.detailed("default.csv")
        with patch(
            "geo.mitrail_history.connection.introspection.table_names", return_value=[]
        ):
            self.assertEqual(self.link(path)["eligible"], 1)
            with self.assertRaisesMessage(ValidationError, "migration"):
                self.link(path, apply=True)

        before = set(self.media_root.rglob("*"))
        with (
            patch.object(
                VehicleLocationGpsLink.objects,
                "bulk_create",
                side_effect=ValidationError("Synthetic publication failure"),
            ),
            self.assertRaisesMessage(ValidationError, "Synthetic publication failure"),
        ):
            self.link(path, apply=True)
        self.assertFalse(DocumentEvidence.objects.filter(source=SOURCE).exists())
        self.assertFalse(VehicleLocationGpsLink.objects.exists())
        self.assertEqual(
            {file for file in self.media_root.rglob("*") if file.is_file()},
            {file for file in before if file.is_file()},
        )

    def test_reuses_only_an_intact_previously_retained_export(self):
        self.observation()
        path = self.detailed("history.csv")
        original = path.read_bytes()
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Previously retained GPS report",
            file=SimpleUploadedFile("detailed.csv", original, "text/csv"),
        )
        with document.file.storage.open(document.file.name, "wb") as retained:
            retained.write(b"Synthetic corrupt contents")
        with self.assertRaises(AnalysisError):
            self.link(path, apply=True)
        self.assertFalse(VehicleLocationGpsLink.objects.exists())
        with document.file.storage.open(document.file.name, "wb") as retained:
            retained.write(original)

        summary = self.link(path, apply=True)
        self.assertEqual(summary["linked"], 1)
        self.assertEqual(summary["documents_retained"], 0)
        self.assertEqual(VehicleLocationGpsLink.objects.get().document_id, document.pk)
