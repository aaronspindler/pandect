"""Qualification only. The recorder statement and six histories are synthetic."""

import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import Http404
from django.test import TestCase, override_settings

from cases.models import CaseMembership
from cases.permissions import get_case_for_verified_user
from core.analysis.reports import report
from core.evidence.queries import active_at_cutoff, scoped_evidence
from core.evidence.retention import set_evidence_archive
from core.tests.testing import EvidenceViewTestMixin
from geo.models import VehicleLocationEvidence, VehicleLocationImport
from geo.tests.testing import csv_content
from geo.vehicle_import_jobs import enqueue_completion, process_import, retain_import
from text.models import TextEvidence
from vehicle.models import Vehicle

START = datetime(2026, 9, 16, 14, 10, tzinfo=UTC)
END = START + timedelta(hours=1)
SERIALS = tuple(f"S{n}" for n in range(7, 13))
QUIET = (-10, 0, 60, 70)
REGULAR = tuple(range(-10, 71, 10))
CUTOFF = (-10, 0)
SIX_GAPS = (QUIET,) * 6
ONE_GAP = (QUIET,) + (REGULAR,) * 5
ROW_LIMIT = 96


@override_settings(PANDECT_AIRGAP=True)
class ReportingGapTests(EvidenceViewTestMixin, TestCase):
    def export(self, histories, *, name="Fleet", zone="UTC", delay=0, case=None):
        def stamp(minute):
            value = START + timedelta(minutes=minute)
            return value.astimezone(ZoneInfo(zone)).strftime("%Y-%m-%d %H:%M:%S")

        rows = [
            {
                "Asset": f"{name} {serial}",
                "Serial Number": serial,
                "Address": "Fictional depot",
                "Created Time": stamp(minute) if minute is not None else "",
                "Received Time": stamp(minute + delay) if minute is not None else "",
            }
            for serial, minutes in zip(SERIALS, histories, strict=True)
            for minute in minutes
        ]
        case = case or self.case
        owner = case.owner
        batch, _ = retain_import(
            owner,
            case.pk,
            submission_id=uuid4(),
            original=SimpleUploadedFile("fleet.csv", csv_content(*rows), "text/csv"),
            timezone=zone,
            vehicle=None,
            source=name,
        )
        batch.refresh_from_db()
        self.assertEqual(process_import(batch.pk, batch.job_token), "review")
        batch.refresh_from_db()
        if batch.invalid_count:
            return batch
        vehicles = Vehicle.objects.bulk_create(
            [Vehicle(case=case, model=asset) for asset, _ in batch.groups]
        )
        job = enqueue_completion(
            owner,
            case.pk,
            batch.pk,
            {str(i): str(v.pk) for i, v in enumerate(vehicles)},
            confirm_duplicates=True,
        )
        self.assertEqual(process_import(job.pk, job.job_token), "complete")
        batch.refresh_from_db()
        return batch

    def statement(
        self,
        batch,
        *,
        cadence=(10,) * 6,
        until=END + timedelta(minutes=10),
        outage=False,
        uncertain_clocks=(),
    ):
        # A separate fixture supplies the export window and expected reporting.
        # Do not learn either from the observed timestamps.
        return TextEvidence.objects.create(
            case=batch.case,
            uploaded_by=batch.uploaded_by,
            title="Recorder log",
            body=json.dumps(
                {
                    "batch": str(batch.pk),
                    "sha256": batch.document.sha256,
                    "timezone": batch.timezone,
                    "from": (START - timedelta(minutes=10)).isoformat(),
                    "until": until.isoformat(),
                    "outage": [START.isoformat(), END.isoformat()] if outage else None,
                    "minutes": dict(zip(SERIALS, cadence, strict=True)),
                    "uncertain_clocks": uncertain_clocks,
                }
            ),
        )

    def compare(self, batch_id, statement_id=None, *, tolerance=0):
        """One selected S7 interval. Only the generated log format is in scope."""
        if tolerance not in (0, 60):
            raise ValueError("Use exact boundaries or allow one minute for peers.")
        case = get_case_for_verified_user(self.users["viewer"].pk, self.case.pk)
        batch = VehicleLocationImport.objects.select_related("document").get(
            case=case, pk=batch_id, document__case=case, document__is_archived=False
        )
        result = {
            "method": "reporting-gap.v1",
            "clock": "Created Time",
            "interval": (START, END),
            "peer_tolerance_seconds": tolerance,
            "maximum_minutes": 20,
            "status": "Unknown coverage",
            "export": batch,
            "statement": None,
            "eligible": 0,
            "excluded": Counter(),
            "streams": {},
        }

        def exclude(reason):
            result["excluded"][reason] = len(batch.groups)
            return result

        if (
            batch.status != "complete"
            or batch.invalid_count
            or batch.processed_rows != batch.row_count
        ):
            return exclude("Incomplete import")
        if batch.duplicate_count:
            return exclude("Possible copies")
        if (
            not 1 <= batch.row_count <= ROW_LIMIT
            or len(batch.groups) != 6
            or {serial for _, serial in batch.groups} != set(SERIALS)
            or len(set(batch.vehicle_mapping.values())) != 6
        ):
            return exclude("Outside trial limits")
        rows = (
            active_at_cutoff(
                scoped_evidence(case, "vehicle-location"), "vehicle-location", None
            )
            .filter(import_batch=batch)
            .order_by("observed_at", "source_row")
        )
        observations = list(rows[: ROW_LIMIT + 1])
        if len(observations) != batch.row_count:
            return exclude("Unavailable rows")

        log = {}
        if statement_id:
            record = scoped_evidence(case, "text").get(
                pk=statement_id, is_archived=False
            )
            supplied = json.loads(record.body)
            if (
                supplied["batch"] == str(batch.pk)
                and supplied["sha256"] == batch.document.sha256
                and supplied["timezone"] == batch.timezone
                and datetime.fromisoformat(supplied["from"]) <= START
            ):
                result["statement"] = record
                log = supplied

        for serial in SERIALS:
            track = [
                row for row in observations if row.raw_row["Serial Number"] == serial
            ]
            last = next(
                (row for row in reversed(track) if row.observed_at <= START), None
            )
            after = next((row for row in track if row.observed_at >= END), None)
            during = [row for row in track if START < row.observed_at < END]
            minutes = log.get("minutes", {}).get(serial)
            allowance = timedelta(seconds=0 if serial == "S7" else tolerance)
            reason = None
            if not last or not after:
                reason = "Missing boundary"
            elif (
                START - last.observed_at > allowance
                or after.observed_at - END > allowance
            ):
                reason = "Unaligned boundary"
            elif not log or datetime.fromisoformat(log["until"]) < after.observed_at:
                reason = "Window unknown"
            elif serial in log["uncertain_clocks"]:
                reason = "Clock uncertain"
            elif minutes is None:
                reason = "Cadence unknown"
            elif not 0 < minutes <= result["maximum_minutes"]:
                reason = "Cadence too slow"
            if reason:
                result["excluded"][reason] += 1
            else:
                result["eligible"] += 1
            result["streams"][serial] = {
                "last": last,
                "during": during,
                "next": after,
                "minutes": minutes,
                "basis": reason or "Same export, matching boundaries and schedule",
            }

        streams = result["streams"]
        reporting = {serial for serial in streams if streams[serial]["during"]}
        if log.get("until") == START.isoformat():
            if all(
                s["last"]
                and s["last"].observed_at == START
                and not s["during"]
                and not s["next"]
                for s in streams.values()
            ):
                result["status"] = "Export ends"
        elif result["eligible"] == 6:
            if log["outage"] == [START.isoformat(), END.isoformat()]:
                result["status"] = (
                    "Conflicting rows" if reporting else "Reported outage"
                )
            elif not reporting:
                result["status"] = "Shared gap"
            elif "S7" in reporting:
                result["status"] = "Target reported"
            elif len(reporting) == 5:
                result["status"] = "Five peers reported"
            else:
                result["status"] = "Mixed reporting"
        return result

    def separate_reports(self, batch):
        case = get_case_for_verified_user(self.users["viewer"].pk, self.case.pk)
        return [
            report(case, "vehicle-coverage", vehicle_id=vehicle)
            for vehicle in batch.vehicle_mapping.values()
        ]

    def test_aligned_rows_against_separate_vehicle_reports(self):
        for name, histories, schedule, status, flags in (
            ("Resumed", SIX_GAPS, {}, "Shared gap", 6),
            ("Outage", SIX_GAPS, {"outage": True}, "Reported outage", 6),
            ("Isolated", ONE_GAP, {}, "Five peers reported", 1),
            ("Mixed", (QUIET,) * 3 + (REGULAR,) * 3, {}, "Mixed reporting", 3),
            ("Cutoff", (CUTOFF,) * 6, {"until": START}, "Export ends", 0),
            ("Intermittent", ((0, 30, 60),) * 6, {}, "Target reported", 6),
            ("Hourly", ((0, 60),) * 6, {"cadence": (60,) * 6}, "Unknown coverage", 6),
            ("Shifted", (QUIET,) * 5 + ((-1, 61),), {}, "Unknown coverage", 6),
        ):
            with self.subTest(name=name):
                batch = self.export(histories, name=name)
                reports = self.separate_reports(batch)
                self.assertEqual(
                    sum(
                        bool(r["metrics"]["Intervals of at least 30 minutes"])
                        for r in reports
                    ),
                    flags,
                )
                statement = self.statement(batch, **schedule)
                result = self.compare(batch.pk, statement.pk)
                self.assertEqual(result["status"], status)
                relaxed = self.compare(batch.pk, statement.pk, tolerance=60)
                self.assertEqual(
                    relaxed["status"], "Shared gap" if name == "Shifted" else status
                )
                self.assertEqual(len(result["streams"]), 6)
                self.assertEqual(
                    result["eligible"] + sum(result["excluded"].values()), 6
                )

    def test_tolerance_only_applies_outside_the_selected_hour(self):
        for name, peer, status in (
            ("Inside", (-1, 1, 61), "Mixed reporting"),
            ("Distant", (-2, 62), "Unknown coverage"),
        ):
            batch = self.export((QUIET,) * 5 + (peer,), name=name)
            result = self.compare(batch.pk, self.statement(batch).pk, tolerance=60)
            self.assertEqual(result["status"], status)

    def test_a_fast_clock_can_hide_the_only_interior_observation(self):
        # S12 really reported at 15:09, but its clock was two minutes fast.
        actual = (-3, 59)
        reported = tuple(minute + 2 for minute in actual)
        batch = self.export((QUIET,) * 5 + (reported,), delay=95)
        false_alert = self.compare(batch.pk, self.statement(batch).pk, tolerance=60)
        self.assertEqual(false_alert["status"], "Shared gap")
        log = self.statement(batch, uncertain_clocks=("S12",))
        checked = self.compare(batch.pk, log.pk, tolerance=60)
        self.assertEqual(checked["status"], "Unknown coverage")
        self.assertEqual(checked["excluded"], {"Clock uncertain": 1})
        self.assertEqual(
            checked["streams"]["S12"]["next"].observed_at, END + timedelta(minutes=1)
        )

    def test_shared_cutoff_and_reported_outage_require_matching_evidence(self):
        batch = self.export((CUTOFF,) * 6)
        end = self.statement(batch, until=START)
        self.assertEqual(self.compare(batch.pk)["status"], "Unknown coverage")
        result = self.compare(batch.pk, end.pk)
        self.assertEqual(result["status"], "Export ends")
        self.assertEqual(result["excluded"], {"Missing boundary": 6})

        resumed = self.export(SIX_GAPS, name="Resumed")
        outage = self.statement(resumed, outage=True)
        self.assertEqual(self.compare(resumed.pk, end.pk)["status"], "Unknown coverage")
        result = self.compare(resumed.pk, outage.pk)
        self.assertEqual(result["status"], "Reported outage")
        self.assertEqual(result["statement"], outage)

        mixed = self.export(ONE_GAP, name="Continuing")
        claim = self.statement(mixed, outage=True)
        self.assertEqual(self.compare(mixed.pk, claim.pk)["status"], "Conflicting rows")

    def test_exclusions_clocks_and_delayed_receipts(self):
        histories = (QUIET, QUIET, QUIET, (60, 70), REGULAR, QUIET)
        batch = self.export(histories, zone="America/Toronto", delay=95)
        record = self.statement(batch, cadence=(10, 60, None, 10, 5, 15))
        result = self.compare(batch.pk, record.pk)
        self.assertEqual(result["status"], "Unknown coverage")
        self.assertEqual(result["eligible"], 3)
        self.assertEqual(
            result["excluded"],
            {
                "Missing boundary": 1,
                "Cadence unknown": 1,
                "Cadence too slow": 1,
            },
        )
        self.assertEqual(result["export"].timezone, "America/Toronto")
        first = result["streams"]["S7"]
        self.assertEqual(first["during"], [])
        self.assertEqual(first["last"].observed_at, START)
        self.assertEqual(first["next"].observed_at, END)
        self.assertEqual(first["last"].source_row, 3)
        self.assertEqual(first["next"].source_row, 4)
        self.assertEqual(first["last"].received_at, START + timedelta(minutes=95))
        self.assertEqual(first["last"].raw_row["Created Time"], "2026-09-16 10:10:00")
        self.assertEqual(len(result["streams"]["S11"]["during"]), 5)
        self.assertEqual(result["streams"]["S12"]["minutes"], 15)

    def test_import_identity_takes_precedence_over_filters_and_copies(self):
        batch = self.export(ONE_GAP)
        record = self.statement(batch)
        other = self.export(SIX_GAPS, name="Second feed")
        duplicate = self.export(ONE_GAP)
        self.assertEqual(duplicate.document.sha256, batch.document.sha256)
        self.assertEqual(duplicate.duplicate_count, batch.row_count)
        self.assertEqual(self.compare(duplicate.pk)["excluded"], {"Possible copies": 6})
        self.assertEqual(
            self.compare(other.pk, record.pk)["status"], "Unknown coverage"
        )
        filtered = report(
            self.case,
            "vehicle-coverage",
            vehicle_id=batch.vehicle_mapping["1"],
            start=END,
        )
        self.assertEqual(filtered["metrics"]["Selected records"], 2)
        result = self.compare(batch.pk, record.pk)
        self.assertEqual(result["status"], "Five peers reported")
        self.assertEqual(len(result["streams"]["S8"]["during"]), 5)
        self.assertEqual(result["export"].document_id, batch.document_id)

    def test_incomplete_excess_and_missing_rows_are_not_silence(self):
        invalid = self.export((QUIET,) * 5 + ((0, None),))
        self.assertEqual(invalid.invalid_count, 1)
        self.assertEqual(invalid.observations.count(), 0)
        self.assertEqual(self.compare(invalid.pk)["excluded"], {"Incomplete import": 6})
        large = self.export((tuple(range(17)),) * 6, name="Long")
        self.assertEqual(
            self.compare(large.pk)["excluded"], {"Outside trial limits": 6}
        )
        batch = self.export(ONE_GAP, name="Intact")
        record = self.statement(batch)
        row = self.compare(batch.pk, record.pk)["streams"]["S8"]["during"][0]
        self.login("viewer")
        self.assertEqual(
            self.client.get(self.url("detail", row, "vehicle-location")).status_code,
            200,
        )
        owner = self.users["owner"]
        set_evidence_archive(
            owner, self.case.pk, "vehicle-location", row.pk, archived=True
        )
        self.assertEqual(
            self.compare(batch.pk, record.pk)["excluded"], {"Unavailable rows": 6}
        )
        set_evidence_archive(
            owner, self.case.pk, "vehicle-location", row.pk, archived=False
        )
        self.assertEqual(
            self.compare(batch.pk, record.pk)["status"], "Five peers reported"
        )
        set_evidence_archive(
            owner, self.case.pk, "document", batch.document_id, archived=True
        )
        with self.assertRaises(VehicleLocationImport.DoesNotExist):
            self.compare(batch.pk, record.pk)

    def test_interrupted_local_review_rechecks_access_and_inputs(self):
        batch = self.export(SIX_GAPS)
        record = self.statement(batch)
        other = self.export(SIX_GAPS, case=self.other_case)
        with self.assertRaises(VehicleLocationImport.DoesNotExist):
            self.compare(other.pk, record.pk)
        with self.assertRaises(TextEvidence.DoesNotExist):
            self.compare(batch.pk, self.statement(other).pk)
        before = self.compare(batch.pk, record.pk)

        @classmethod
        def interrupted(cls, *args):
            raise InterruptedError

        with (
            patch.object(VehicleLocationEvidence, "from_db", interrupted),
            self.assertRaises(InterruptedError),
        ):
            self.compare(batch.pk, record.pk)
        with patch("socket.socket.connect", side_effect=AssertionError):
            self.assertEqual(self.compare(batch.pk, record.pk), before)
        self.assertEqual(batch.observations.count(), 24)
        set_evidence_archive(
            self.users["owner"], self.case.pk, "text", record.pk, archived=True
        )
        with self.assertRaises(TextEvidence.DoesNotExist):
            self.compare(batch.pk, record.pk)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        with self.assertRaises(Http404):
            self.compare(batch.pk)
