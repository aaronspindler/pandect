"""Offline trial with independent coverage and copy records from the fixture."""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import Http404
from django.test import TestCase, override_settings
from django.utils import timezone

from cases.models import CaseMembership
from cases.permissions import get_case
from core.evidence.queries import active_at_cutoff, scoped_evidence
from core.tests.testing import EvidenceViewTestMixin
from phone.call_history import phone_match_key
from phone.call_history_jobs import (
    confirm_call_history,
    process_call_history,
    retain_call_history,
    retain_call_history_upload,
)
from phone.models import CallHistoryImport
from phone.tests.test_call_history_jobs import NUMBER, csv_bytes

START = datetime(2026, 6, 1, tzinfo=UTC)
SPLIT = START + timedelta(days=7)
END = START + timedelta(days=28)
FULL_WINDOW = frozenset(range(1, 29))
MIN_BASELINE_DAYS = 3


@dataclass(frozen=True)
class Coverage:
    batch_id: UUID
    expected_rows: int
    covered_days: frozenset[int]
    copies: tuple[tuple[int, int], ...] = ()
    sampled: bool = False


def call(day, number=NUMBER, time="12:00:00"):
    return {"Date": f"2026-06-{day:02d} {time}", "Number": number}


@override_settings(PANDECT_AIRGAP=True)
class RenewedContactTests(EvidenceViewTestMixin, TestCase):
    def history(self, *rows, label="Fictional line"):
        actor = self.users["editor"]
        document = retain_call_history_upload(
            actor,
            self.case.pk,
            submission_id=uuid4(),
            original=SimpleUploadedFile("calls.csv", csv_bytes(*rows), "text/csv"),
        )
        batch = retain_call_history(
            actor,
            self.case.pk,
            submission_id=uuid4(),
            document=document,
            source=None,
            source_label=label,
            timezone="UTC",
        )
        self.assertEqual(
            process_call_history.call(str(batch.pk), str(batch.attempt_id)), "review"
        )
        batch.refresh_from_db()
        batch = confirm_call_history(
            actor, self.case.pk, batch.pk, reviewed_attempt=batch.attempt_id
        )
        self.assertEqual(
            process_call_history.call(str(batch.pk), str(batch.attempt_id)), "completed"
        )
        return batch

    def qualify(self, coverage, *, minimum_days=14):
        """Compare the last baseline call with the first subsequent call, once."""
        if type(minimum_days) is not int or minimum_days not in (14, 15):
            raise ValueError("Choose the 14- or 15-day trial.")
        case = get_case(self.users["viewer"], self.case.pk)
        batch = CallHistoryImport.objects.get(case=case, pk=coverage.batch_id)
        result = {
            "rule": {
                "version": "renewed-contact.v1",
                "window": (START, SPLIT, END),
                "baseline_days_required": MIN_BASELINE_DAYS,
                "minimum_break_days": minimum_days,
            },
            "coverage": coverage,
            "source": {
                "line": batch.source_id,
                "document": batch.document_id,
                "sha256": batch.source_sha256,
                "parser": batch.parser_version,
                "timezone": batch.timezone,
            },
            "status": "Insufficient coverage",
            "candidates": [],
            "insufficient_baseline": 0,
            "short_break": 0,
        }
        if (
            coverage.sampled
            or coverage.covered_days != FULL_WINDOW
            or not 1 <= coverage.expected_rows <= 256
            or batch.status != "completed"
            or batch.rows.count() != coverage.expected_rows
        ):
            return result
        calls = (
            active_at_cutoff(scoped_evidence(case, "phone-call"), "phone-call", None)
            .filter(import_row__batch=batch, import_row__disposition="published")
            .select_related("import_row")
            .order_by("occurred_at", "import_row__number")
        )
        rows = {item.import_row.number: item for item in calls}
        if len(rows) != coverage.expected_rows:
            return result
        # An original must survive even when copy declarations arrive out of order.
        for copy, original in sorted(coverage.copies):
            if (
                copy not in rows
                or original not in rows
                or copy <= original
                or rows[copy].import_row.raw != rows[original].import_row.raw
            ):
                return result
            del rows[copy]

        def reference(item):
            return {
                "row": item.import_row.number,
                "time": item.occurred_at,
                "sha256": item.sha256,
                "url": self.url("detail", item, "phone-call"),
            }

        by_number = defaultdict(list)
        for item in rows.values():
            number = phone_match_key(item.import_row.identifier)
            if not number or not START <= item.occurred_at < END:
                return result
            by_number[number].append(item)
        result["status"] = "Compared"
        for number, history in by_number.items():
            prior = [item for item in history if item.occurred_at < SPLIT]
            days = len({item.occurred_at.date() for item in prior})
            if days < MIN_BASELINE_DAYS:
                result["insufficient_baseline"] += 1
                continue
            if len(history) == len(prior):
                continue
            first_return = history[len(prior)]
            elapsed = first_return.occurred_at - prior[-1].occurred_at
            if elapsed < timedelta(days=minimum_days):
                result["short_break"] += 1
                continue
            result["candidates"].append(
                {
                    "number": number,
                    "baseline": [reference(item) for item in prior],
                    "return": reference(first_return),
                    "calculation": (
                        f"{len(prior)} calls on {days} days. "
                        f"{elapsed} >= {minimum_days} days."
                    ),
                }
            )
        return result

    def test_saved_sources_replay_and_parameter_change(self):
        batch = self.history(
            call(7), call(1), call(4), call(4), call(21, "202-555-0100"), call(21)
        )
        coverage = Coverage(batch.pk, 6, FULL_WINDOW, copies=((5, 4),))
        result = self.qualify(coverage)
        self.assertEqual(result, self.qualify(coverage))
        self.assertEqual(result["source"]["sha256"], batch.document.sha256)
        [lead] = result["candidates"]
        self.assertEqual(lead["number"], NUMBER)
        self.assertEqual(
            lead["calculation"], "3 calls on 3 days. 14 days, 0:00:00 >= 14 days."
        )
        self.assertEqual([row["row"] for row in lead["baseline"]], [3, 4, 2])
        self.assertEqual(lead["return"]["row"], 6)
        self.assertEqual(batch.rows.count(), 6)
        [unverified] = self.qualify(replace(coverage, copies=()))["candidates"]
        self.assertEqual(len(unverified["baseline"]), 4)
        self.login("viewer")
        for record in [*lead["baseline"], lead["return"]]:
            response = self.client.get(record["url"])
            self.assertContains(response, "View retained CSV")
            self.assertContains(response, "Fictional line")
            self.assertContains(response, f"Inspect source row {record['row']}")
        longer = self.qualify(coverage, minimum_days=15)
        self.assertEqual(longer["source"], result["source"])
        self.assertNotEqual(longer["rule"], result["rule"])
        self.assertEqual(longer["candidates"], [])
        with self.assertRaises(ValueError):
            self.qualify(coverage, minimum_days=0)

    def test_copy_chains_cannot_stand_in_for_verified_originals(self):
        batch = self.history(call(1), call(1), call(1), call(4), call(7), call(21))
        coverage = Coverage(batch.pk, 6, FULL_WINDOW, copies=((4, 2), (3, 2)))
        self.assertEqual(len(self.qualify(coverage)["candidates"]), 1)
        for copies in (((3, 2), (4, 3)), ((4, 3), (3, 2))):
            result = self.qualify(replace(coverage, copies=copies))
            self.assertEqual(result["status"], "Insufficient coverage")

    def test_unreported_interval_and_lost_middle_call(self):
        rows = [call(day) for day in (1, 2, 4, 5, 7, 14, 21, 25)]
        complete = self.history(*rows)
        control = self.qualify(Coverage(complete.pk, 8, FULL_WINDOW))
        self.assertEqual(control["short_break"], 1)
        self.assertEqual(control["candidates"], [])
        batch = self.history(*rows[::2], label="Sampled line")
        gap = Coverage(batch.pk, 4, FULL_WINDOW - {13, 14})
        for history in (
            gap,
            Coverage(batch.pk, 8, FULL_WINDOW),
            Coverage(batch.pk, 4, FULL_WINDOW, sampled=True),
            Coverage(batch.pk, 4, frozenset()),
            Coverage(batch.pk, 4, FULL_WINDOW, copies=((4, 2),)),
        ):
            with self.subTest(history=history):
                result = self.qualify(history)
                self.assertEqual(result["coverage"], history)
                self.assertEqual(result["status"], "Insufficient coverage")
                self.assertEqual(result["candidates"], [])
        # The same omission would look convincing with a false completeness claim.
        self.assertEqual(
            len(self.qualify(Coverage(batch.pk, 4, FULL_WINDOW))["candidates"]), 1
        )

    def test_long_tail_regular_calls_short_breaks_and_sparse_baselines(self):
        rows = [
            *(call(day) for day in (1, 4, 7, 21)),
            *(call(day, "+12025550101") for day in range(1, 29)),
            *(call(day, "+12025550102") for day in (1, 4, 7, 14, 21)),
            *(call(day, "+12025550103") for day in (1, 1, 7, 21)),
            *(call(day, "+12025550104") for day in (1, 4, 7)),
            call(21, "+12025550104", "11:59:59"),
            *(call(21, f"+120255501{i:02d}") for i in range(5, 100)),
        ]
        batch = self.history(*rows)
        result = self.qualify(Coverage(batch.pk, len(rows), FULL_WINDOW))
        self.assertEqual(result["insufficient_baseline"], 96)
        self.assertEqual(result["short_break"], 3)
        self.assertEqual([lead["number"] for lead in result["candidates"]], [NUMBER])

    def test_unusable_row(self):
        batch = self.history(call(1), call(4), call(7), call(21), call(11, "Private"))
        coverage = Coverage(batch.pk, 5, FULL_WINDOW)
        self.assertEqual(self.qualify(coverage)["status"], "Insufficient coverage")

    def test_no_partial_scan_past_the_trial_limit(self):
        rows = [call(1), call(4), call(7), call(21)] + [call(22)] * 253
        batch = self.history(*rows)
        result = self.qualify(Coverage(batch.pk, len(rows), FULL_WINDOW))
        self.assertEqual(result["status"], "Insufficient coverage")
        self.assertEqual(result["candidates"], [])

    def test_archived_call_and_revoked_reader(self):
        batch = self.history(call(1), call(4), call(7), call(14), call(21))
        coverage = Coverage(batch.pk, 5, FULL_WINDOW)
        scoped_evidence(self.case, "phone-call").filter(
            import_row__batch=batch, import_row__number=5
        ).update(
            is_archived=True,
            archive_changed_by=self.users["owner"],
            archive_changed_at=timezone.now(),
        )
        self.assertEqual(self.qualify(coverage)["status"], "Insufficient coverage")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        with self.assertRaises(Http404):
            self.qualify(coverage)
