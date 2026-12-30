"""Calendar dates cannot supply clock readings for an elapsed-time comparison."""

import json
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from allauth.account.models import EmailAddress
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import TestCase
from django.urls import reverse

from cases import permissions
from cases.models import CaseMembership
from cases.transfer_graph import capture
from cases.transfer_large_records import DiskRecords
from cases.transfer_publication import insert
from cases.transfer_records import GraphError
from cases.transfer_validation import validate
from core.analysis.errors import AnalysisError
from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.evidence import time_sources
from core.evidence.deletion import execute_deletion, plan_deletion
from core.evidence.retention import set_evidence_archive
from core.evidence.time_comparison import elapsed_seconds
from core.models import AnalysisResult, TimeComparison
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from document.tests.test_statement import statement_page, statement_pdf
from geo.models import VehicleLocationEvidence
from geo.tests.testing import publish_locations
from geo.trip_jobs import process_trips
from geo.trip_processing import (
    invalidate_vehicle_trips,
    prepare_case_trips,
    saved_trips,
)
from geo.trip_retention import retire_snapshots
from phone.call_history_jobs import (
    confirm_call_history,
    process_call_history,
    retain_call_history,
    retain_call_history_upload,
)
from phone.models import FaceTimeEvidence, PhoneCallEvidence
from phone.tests.test_call_history_jobs import csv_bytes

START = datetime(2026, 12, 13, 9, 2, tzinfo=UTC)


def publish_trip(case):
    (generation,) = prepare_case_trips(case.owner, case.pk)
    for _ in range(5):
        process_trips(str(generation.pk), str(generation.token))
        generation.refresh_from_db()
        if generation.status == "complete":
            break
    return saved_trips(case).get()


def example(case, vehicle, person):
    common = {"case": case, "uploaded_by": case.owner}
    for title, hour in (("Gate call", 9), ("Evening call", 20)):
        call = PhoneCallEvidence.objects.create(
            **common,
            sender=person,
            recipient=person,
            title=title,
            occurred_at=START.replace(hour=hour),
            duration=timedelta(minutes=11),
        )
        if hour == 9:
            first = call
    for number, minutes in enumerate([5, 7, 29], 1):
        VehicleLocationEvidence.objects.create(
            **common,
            vehicle=vehicle,
            title=f"Van sample {number}",
            address=f"{number} Synthetic Road",
            observed_at=START + timedelta(minutes=minutes),
        )
    trip = publish_trip(case)
    content = statement_pdf(
        statement_page(
            [
                (
                    "1",
                    "2026-12-14",
                    "2026-12-13",
                    "S-10",
                    "Market",
                    "Purchase",
                    "-12.30",
                ),
                ("2", "2026-12-14", "", "S-11", "Account", "Subtotal", "-12.30"),
            ]
        ),
        statement_page(
            [
                (
                    "3",
                    "2026-12-14",
                    "",
                    "S-10",
                    "Market",
                    "Posted replacement",
                    "-12.30",
                ),
                ("4", "2026-12-19", "", "S-10", "Market", "Refund", "+12.30"),
            ]
        ),
    )
    statement = DocumentEvidence.objects.create(
        **common,
        title="December statement",
        file=SimpleUploadedFile("december.pdf", content),
    )
    run, _ = start_run(
        case.owner,
        case.pk,
        "native_text",
        [{"kind": "document", "id": str(statement.pk)}],
    )
    process_run(run.pk)
    return first, trip, statement, run.result


def choices(call, trip, result):
    return {
        "rows": [
            f"{index}.{row['line_object']}"
            for index, item in enumerate(result.data["items"])
            for row in item["transactions"]["entries"]
            if "context" not in row
        ],
        "zone": "UTC",
        "minutes": "5",
        "call": f"{call.communication_kind}:{call.pk}",
        "member": str(trip.sources.first().pk),
    }


@contextmanager
def replaced(document):
    storage, name = document.file.storage, document.file.name
    with storage.open(name) as source:
        data = source.read()
    with storage.open(name, "wb") as target:
        target.write(bytes([data[0] ^ 1]) + data[1:])
    try:
        yield
    finally:
        with storage.open(name, "wb") as target:
            target.write(data)


class TimeComparisonTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("editor")
        self.call, self.trip, self.statement, self.result = example(
            self.case, self.vehicle, self.person
        )
        self.options = choices(self.call, self.trip, self.result)
        self.start = reverse(
            "core:evidence:compare_times", args=(self.case.pk, self.result.pk)
        )

    def review(self, **changes):
        return reverse(
            "core:evidence:compare_times",
            args=(self.case.pk, self.result.pk),
            query=self.options | changes,
        )

    def save(self, **changes):
        url = self.review(**changes)
        preview = self.client.get(url)
        self.assertEqual(preview.status_code, 200)
        revision = preview.context["revision"]
        saved = self.client.post(url, {"revision": revision})
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(self.client.post(url, {"revision": revision}).url, saved.url)
        return saved.url

    def test_document_history_includes_the_statement_extraction(self):
        history = reverse(
            "core:analysis:processing", args=(self.case.pk,), query={"kind": "document"}
        )
        self.assertContains(
            self.client.get(self.url("time_comparisons")),
            f'href="{history}#processing-history"',
        )
        run = reverse("core:analysis:detail", args=(self.case.pk, self.result.run_id))
        self.assertContains(self.client.get(history), f'href="{run}?kind=document"')

    def test_start_and_observation_only_with_exact_returns_and_date_only_lanes(self):
        saved = self.save()
        self.login("viewer")
        page = self.client.get(saved)
        self.assertContains(page, "5 minutes")
        self.assertContains(page, "22 minutes")
        self.assertContains(page, "1 pair within")
        self.assertContains(page, "2026-12-13")
        self.assertContains(page, "2026-12-19")
        self.assertContains(page, "Refund")
        self.assertNotContains(page, "Save comparison")
        for step in range(1, 6):
            response = self.client.get(saved, {"step": step})
            lane = response.context["current"]
            reader = self.client.get(lane["url"])
            back = reader.context["citation_back_url"]
            self.assertEqual(parse_qs(urlsplit(back).query)["step"], [str(step)])
            self.assertEqual(urlsplit(back).path, saved)
            if step > 2:
                query = parse_qs(urlsplit(lane["url"]).query)
                self.assertEqual(
                    query["statement_cell"],
                    [f"{self.result.pk}.{self.options['rows'][step - 3]}"],
                )
                self.assertContains(reader, "document-preview")
        download = self.client.get(saved, {"download": "1"})
        self.assertEqual(download["Content-Type"], "application/octet-stream")
        self.assertIn("attachment", download["Content-Disposition"])
        data = json.loads(download.content)
        self.assertEqual(data["comparison"]["elapsed_seconds"], 300)
        self.assertEqual(data["comparison"]["window_minutes"], 5)
        self.assertEqual(data["comparison"]["timezone"], "UTC")
        self.assertEqual(
            data["comparison"]["member"]["observation_id"],
            str(self.trip.sources.first().input.observation_id),
        )
        self.assertEqual(data["comparison"]["call"]["id"], str(self.call.pk))
        self.assertEqual(len(data["comparison"]["rows"]), 3)
        self.assertNotIn("T00:00", download.content.decode())
        self.assertNotIn("T12:00", download.content.decode())
        self.assertNotIn("purchase_count", data["comparison"])
        self.assertContains(self.client.get(self.url("time_comparisons")), "editor")

    def test_settings_and_pickers_keep_dates_distinct_from_filters(self):
        self.assertContains(self.client.get(self.start), "Statement lines")
        params = {k: v for k, v in self.options.items() if k not in ("call", "member")}
        page = self.client.get(self.start, params)
        self.assertContains(page, "Evening call")
        self.assertContains(
            self.client.get(self.start, params | {"day": "2026-12-14"}), "No eligible"
        )
        self.assertContains(
            self.client.get(
                self.start, params | {"day": "2026-12-13", "call": self.options["call"]}
            ),
            "Van sample 1",
        )
        for changes in (
            {"day": "9999-12-31"},
            {"minutes": "1441"},
            {"zone": "Moon"},
            {"rows": [*params["rows"], params["rows"][0]]},
            {"rows": ["0.-1"]},
        ):
            self.assertEqual(
                self.client.get(self.start, params | changes).status_code, 400
            )
        later = PhoneCallEvidence.objects.get(title="Evening call")
        saved = self.save(call=f"phone-call:{later.pk}", zone="America/Toronto")
        page = self.client.get(saved)
        self.assertContains(page, "0 pairs within")
        self.assertContains(page, "15:02:00 EST")
        self.assertContains(page, "2026-12-13")
        self.assertContains(page, "04:07:00 EST")
        self.assertEqual(
            page.context["current"]["id"],
            self.trip.sources.first().input.observation_id,
        )
        self.assertEqual(self.client.get(saved, {"step": 6}).status_code, 404)

    def test_clock_controls_with_explicit_noon_missing_time_and_repeated_hour(self):
        noon = datetime.fromisoformat("2026-12-13T12:00:00-05:00")
        self.assertEqual(elapsed_seconds(self.call.occurred_at, noon), 28680)
        self.assertEqual(elapsed_seconds(self.trip.start_at, noon), 28380)
        for unknown in (None, noon.date(), noon.replace(tzinfo=None)):
            self.assertIsNone(elapsed_seconds(START, unknown))
        first = datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/Toronto"))
        self.assertEqual(elapsed_seconds(first, first.replace(fold=1)), 3600)

    def test_partial_telephone_export_and_trip_gap_remain_visible_at_zero(self):
        actor = self.case.owner
        content = csv_bytes(
            {"Date": "2026-12-13 04:02:00", "Service": "FaceTime Audio"},
            {"Date": "2026-11-01 01:30:00"},
        )
        document = retain_call_history_upload(
            actor,
            self.case.pk,
            submission_id=uuid4(),
            original=SimpleUploadedFile("partial.csv", content, "text/csv"),
        )
        batch = retain_call_history(
            actor,
            self.case.pk,
            submission_id=uuid4(),
            document=document,
            source=None,
            source_label="Gate phone",
            timezone="America/Toronto",
        )

        def work():
            process_call_history.call(str(batch.pk), str(batch.attempt_id))
            batch.refresh_from_db()

        work()
        confirm_call_history(
            actor, self.case.pk, batch.pk, reviewed_attempt=batch.attempt_id
        )
        batch.refresh_from_db()
        work()
        call = FaceTimeEvidence.objects.get()
        saved = self.save(call=f"facetime:{call.pk}", minutes=4)
        page = self.client.get(saved)
        self.assertContains(page, "0 pairs within")
        self.assertContains(page, "Partial telephone import")
        self.assertContains(page, "Largest sampling gap 22 minutes")
        self.assertContains(page, "2026-12-13 04:02:00")
        self.assertContains(page, "America/Toronto")
        self.assertContains(page, "Retained export · Row 2")
        self.assertNotContains(page, "2026-11-01")
        data = json.loads(self.client.get(saved, {"download": 1}).content)
        self.assertEqual(data["coverage"]["unpublished_call_rows"], 1)
        self.assertEqual(data["comparison"]["call"]["kind"], "facetime")
        with replaced(document):
            self.unavailable(saved)
        set_evidence_archive(
            actor, self.case.pk, "document", document.pk, archived=True
        )
        self.unavailable(saved)

    def test_bound_preview_roles_revocation_and_foreign_keys(self):
        self.login("owner")
        self.assertEqual(
            self.client.post(self.review(), {"revision": "invalid"}).status_code, 409
        )
        revision = self.client.get(self.review()).context["revision"]
        self.assertEqual(
            self.client.post(
                self.review(minutes=60), {"revision": revision}
            ).status_code,
            409,
        )
        self.login("editor")
        self.assertEqual(
            self.client.post(self.review(), {"revision": revision}).status_code, 409
        )
        self.assertFalse(TimeComparison.objects.exists())
        saved = self.save()
        self.assertEqual(TimeComparison.objects.count(), 1)
        comparison = TimeComparison.objects.get()
        with self.assertRaises(ValidationError):
            comparison.save()
        self.login("viewer")
        self.assertEqual(self.client.get(self.start).status_code, 403)
        self.assertEqual(
            self.client.post(self.review(), {"revision": revision}).status_code, 403
        )
        self.assertEqual(self.client.get(saved, {"download": "1"}).status_code, 200)
        self.login("outsider")
        for link in (
            saved,
            saved + "?download=1",
            self.start,
            self.url("time_comparisons"),
        ):
            self.assertEqual(self.client.get(link).status_code, 404)
        self.login("editor")
        for changes in (
            {"member": str(uuid4())},
            {"call": "document:" + str(self.statement.pk)},
            {"call": "phone-call:bad"},
        ):
            self.assertEqual(self.client.get(self.review(**changes)).status_code, 404)
        foreign = reverse(
            "core:evidence:time_comparison", args=(self.other_case.pk, comparison.pk)
        )
        CaseMembership.objects.create(
            case=self.other_case, user=self.users["editor"], role="editor"
        )
        self.assertEqual(self.client.get(foreign).status_code, 404)
        self.assertEqual(
            self.client.get(
                reverse(
                    "core:evidence:compare_times",
                    args=(self.other_case.pk, self.result.pk),
                )
            ).status_code,
            404,
        )
        original = time_sources.selected_member

        def revoke(*args):
            member = original(*args)
            CaseMembership.objects.filter(
                user=self.users["editor"], case=self.case
            ).delete()
            return member

        with patch.object(time_sources, "selected_member", side_effect=revoke):
            self.assertEqual(self.client.get(saved, {"download": 1}).status_code, 404)
        self.assertEqual(self.client.get(saved).status_code, 404)

    def unavailable(self, saved):
        page = self.client.get(saved)
        self.assertContains(page, "withheld")
        self.assertContains(page, "editor")
        self.assertNotContains(page, "Market")
        self.assertNotContains(page, "Gate call")
        self.assertNotContains(page, "Download comparison")
        self.assertEqual(self.client.get(saved, {"download": 1}).status_code, 404)

    def test_archive_stale_statement_and_superseded_trip_do_not_retarget(self):
        saved = self.save()
        for kind, item in (("document", self.statement), ("phone-call", self.call)):
            set_evidence_archive(
                self.case.owner, self.case.pk, kind, item.pk, archived=True
            )
            self.unavailable(saved)
            set_evidence_archive(
                self.case.owner, self.case.pk, kind, item.pk, archived=False
            )
            self.assertContains(self.client.get(saved), "Refund")
        data = self.result.data
        entry = data["items"][0]["transactions"]["entries"][0]
        entry["posted"] = "2026-12-15"
        result = AnalysisResult.objects.filter(pk=self.result.pk)
        result.update(data=data)
        self.unavailable(saved)
        entry["posted"] = "2026-12-14"
        result.update(data=data)
        self.assertContains(self.client.get(saved), "Refund")
        current = invalidate_vehicle_trips(
            self.case.owner, self.case, [self.vehicle.pk]
        )[0]
        for _ in range(5):
            current.refresh_from_db()
            if current.status == "complete":
                break
            process_trips(str(current.pk), str(current.token))
        self.assertEqual(retire_snapshots(current.pk), "complete")
        self.assertTrue(self.trip.sources.exists())
        self.unavailable(saved)
        self.assertEqual(self.client.get(self.review()).status_code, 404)
        validate(capture(self.case)[0])

    def test_transfer_and_each_deletion_inventory_keep_the_same_dependencies(self):
        saved = self.save()
        comparison = TimeComparison.objects.get()
        for kind, item in (
            ("phone-call", self.call),
            ("document", self.statement),
            ("vehicle-location", self.trip.sources.first().input.observation),
        ):
            plan = plan_deletion(item, kind)
            self.assertFalse(plan.blocker, plan.blocker)
            self.assertIn(str(comparison.pk), [row["id"] for row in plan.entries])
        graph, files = capture(self.case)
        with self.assertNumQueries(0):
            validate(graph)
        record = graph["records"]["core.timecomparison"][0]
        for field, value in (
            ("rows", ["0.0"]),
            ("timezone", "America/Toronto"),
            ("version", 2),
            (
                "phone_call_id",
                str(PhoneCallEvidence.objects.get(title="Evening call").pk),
            ),
            ("member_id", str(self.trip.sources.last().pk)),
        ):
            previous = record[field]
            record[field] = value
            with self.assertRaises(GraphError):
                validate(graph)
            record[field] = previous
        with DiskRecords.open(1024**2) as records:
            large, _ = capture(self.case, records=records)
            validate(large)
        self.case.delete()
        with transaction.atomic():
            self.case = insert(
                graph,
                self.users["owner"],
                "Restored",
                {f["id"]: f["key"] for f in files},
            )
        self.login("owner")
        restored = self.client.get(saved)
        self.assertContains(restored, "editor (imported)")
        self.assertContains(restored, "5 minutes apart")
        actor = self.users["owner"]
        actor.is_superuser = True
        execute_deletion(
            plan_deletion(PhoneCallEvidence.objects.get(pk=self.call.pk), "phone-call"),
            actor,
        )
        self.assertFalse(TimeComparison.objects.exists())
        self.assertTrue(AnalysisResult.objects.filter(pk=self.result.pk).exists())

    def test_changed_bytes_and_busy_verification_never_release_a_comparison(self):
        saved = self.save()
        pending = self.review(minutes=10)
        revision = self.client.get(pending).context["revision"]
        with replaced(self.statement):
            self.unavailable(saved)
            self.assertEqual(self.client.get(pending).status_code, 404)
            self.assertEqual(
                self.client.post(pending, {"revision": revision}).status_code, 404
            )
        self.assertEqual(TimeComparison.objects.count(), 1)
        with patch.object(
            time_sources,
            "verify_file_contents",
            side_effect=AnalysisError("preview_busy"),
        ):
            for url in (saved, saved + "?download=1", pending):
                response = self.client.get(url)
                self.assertContains(response, "Try again", status_code=503)
                self.assertNotContains(response, "Market", status_code=503)
        self.assertContains(self.client.get(saved), "Refund")

    def test_changed_vehicle_export_is_withheld(self):
        batch = publish_locations(
            self.vehicle,
            self.case.owner,
            "sample.csv",
            *[
                {
                    "Asset": "Van 7",
                    "Serial Number": "00000001",
                    "Address": f"{minute} West Road",
                    "Speed": "35 km/h",
                    "Trigger": "Movement",
                    "Created Time": f"2026-12-13, 9:{minute}:00 AM",
                    "Received Time": f"2026-12-13, 9:{minute}:08 AM",
                }
                for minute in (10, 11)
            ],
        )
        trip = publish_trip(self.case)
        selected = trip.sources.get(
            input__observation__import_batch=batch, input__observation__source_row=2
        )
        saved = self.save(member=str(selected.pk))
        self.assertContains(self.client.get(saved), "8 minutes apart")
        with replaced(batch.document):
            self.unavailable(saved)

    def test_superseded_extraction_withholds_readings_and_stale_actions(self):
        saved = self.save()
        url = reverse(
            "core:analysis:detail",
            args=(self.case.pk, self.result.run_id),
            query={"finding": 1},
        )
        self.assertContains(self.client.get(url), self.start)
        again, _ = start_run(
            self.case.owner,
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(self.statement.pk)}],
            previous_run=self.result.run,
        )
        process_run(again.pk)
        again.refresh_from_db()
        self.assertEqual(again.status, "complete")
        self.assertNotEqual(again.pk, self.result.run_id)
        self.assertEqual(again.equivalence_key, self.result.run.equivalence_key)
        self.unavailable(saved)
        self.assertNotContains(self.client.get(url), self.start)
        self.assertEqual(self.client.get(self.review()).status_code, 404)
        validate(capture(self.case)[0])

    def test_archived_observation_keeps_the_historical_comparison_transferable(self):
        saved = self.save()
        set_evidence_archive(
            self.case.owner,
            self.case.pk,
            "vehicle-location",
            self.trip.sources.first().input.observation_id,
            archived=True,
        )
        self.unavailable(saved)
        validate(capture(self.case)[0])

    def test_transfer_checks_the_other_document_in_a_statement_review(self):
        other = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Second statement",
            file=SimpleUploadedFile(
                "other.pdf",
                statement_pdf(
                    statement_page(
                        [("5", "2026-12-15", "", "S-10", "Market", "Refund", "+12.30")]
                    )
                ),
            ),
        )
        again, _ = start_run(
            self.case.owner,
            self.case.pk,
            "native_text",
            [
                {"kind": "document", "id": str(doc.pk)}
                for doc in [self.statement, other]
            ],
        )
        process_run(again.pk)
        self.result = again.result
        self.options = choices(self.call, self.trip, self.result)
        self.save(rows=self.options["rows"][:1])
        graph, _ = capture(self.case)
        validate(graph)
        selected = self.result.data["items"][0]["source_ids"][0]
        unselected = next(s["evidence_id"] for s in again.inputs if s["id"] != selected)
        original = next(
            d
            for d in graph["records"]["document.documentevidence"]
            if d["id"] == unselected
        )
        source_file = next(f for f in graph["files"] if f["id"] == original["file"])
        original["sha256"] = source_file["sha256"] = "1" * 64
        with self.assertRaises(GraphError):
            validate(graph)

    def test_citation_pins_the_highlight_and_the_packaged_passage(self):
        saved = self.save(rows=self.options["rows"][:1])
        graph, _ = capture(self.case)
        data = deepcopy(self.result.data)
        rows = data["items"][0]["statement"]["rows"]
        self.assertNotEqual(rows[0][0]["region"], rows[1][0]["region"])
        rows[0][0]["region"] = rows[1][0]["region"]
        AnalysisResult.objects.filter(pk=self.result.pk).update(data=data)
        with self.subTest(mutation="highlight"):
            self.unavailable(saved)
        for mutation in (
            "region",
            "passage",
            "file",
            "missing",
            "duplicate",
            "input",
            "other input",
            "end",
        ):
            with self.subTest(mutation=mutation):
                package = deepcopy(graph)
                records = package["records"]
                if mutation == "region":
                    records["core.analysisresult"][0]["data"] = data
                elif mutation == "passage":
                    next(
                        p
                        for p in records["core.extractedpassage"]
                        if p["item_index"] == 1
                    )["anchors"] = []
                elif mutation in ("input", "other input"):
                    edge = (
                        self.trip.sources.first()
                        if mutation == "input"
                        else self.trip.sources.last()
                    )
                    selected = next(
                        p
                        for p in records["geo.vehicletripinput"]
                        if p["id"] == str(edge.input_id)
                    )
                    selected["snapshot"]["observed_at"] = "2026-12-13T13:16:00+00:00"
                elif mutation == "end":
                    records["geo.vehicletrip"][0]["end_at"] = (
                        "2026-12-13T13:16:00+00:00"
                    )
                elif mutation == "missing":
                    # Page two supplied a possible replacement on the reviewed page.
                    records["core.extractedpassage"] = [
                        row
                        for row in records["core.extractedpassage"]
                        if row["item_index"] == 0
                    ]
                elif mutation == "duplicate":
                    passages = records["core.extractedpassage"]
                    passages.append(passages[0] | {"id": str(uuid4())})
                else:
                    records["document.documentevidence"][0]["sha256"] = "1" * 64
                    package["files"][0]["sha256"] = "1" * 64
                with self.assertRaises(GraphError):
                    validate(package)
                with DiskRecords.open(1024**2) as disk:
                    for label, entries in records.items():
                        for record in entries:
                            disk.add(label, record)
                    with self.assertRaises(GraphError):
                        validate(package | {"records": disk})

    def test_verification_lost_while_waiting_for_the_save_lock(self):
        url = self.review()
        revision = self.client.get(url).context["revision"]
        original = permissions.get_case_with_role

        def acquire(*args, **kwargs):
            result = original(*args, **kwargs)
            if kwargs.get("lock"):
                EmailAddress.objects.filter(user=self.users["editor"]).update(
                    verified=False
                )
            return result

        with patch.object(permissions, "get_case_with_role", side_effect=acquire):
            response = self.client.post(url, {"revision": revision})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(TimeComparison.objects.exists())

    def test_archive_during_storage_check_withholds_download(self):
        saved = self.save()
        original = time_sources.verify_file_contents

        def archive(*args, **kwargs):
            original(*args, **kwargs)
            set_evidence_archive(
                self.case.owner,
                self.case.pk,
                "document",
                self.statement.pk,
                archived=True,
            )

        with patch.object(time_sources, "verify_file_contents", side_effect=archive):
            self.assertEqual(self.client.get(saved, {"download": 1}).status_code, 404)

    def test_changed_or_missing_passage_and_missing_original_are_withheld(self):
        saved = self.save()
        passage = self.result.passages.get(item_index=0)
        self.result.passages.filter(pk=passage.pk).update(anchors=[])
        self.unavailable(saved)
        self.result.passages.filter(pk=passage.pk).update(anchors=passage.anchors)
        self.assertContains(self.client.get(saved), "Refund")
        self.statement.file.storage.delete(self.statement.file.name)
        self.unavailable(saved)

    def test_step_selection_orders_statement_rows_and_does_not_sort_by_date(self):
        keys = self.options["rows"]
        saved = self.save(rows=keys[::-1])
        self.assertEqual(self.save(), saved)
        self.assertEqual(TimeComparison.objects.get().rows, keys)
        self.assertEqual(
            self.client.get(saved, {"step": 3}).context["current"]["entry"]["kind"],
            "Purchase",
        )
        self.assertContains(
            self.client.get(self.review(rows=keys, zone="UTC", step=5)), "Refund"
        )
