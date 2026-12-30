"""Synthetic organizer notices with independently retained intake dates."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from cases.transfer_graph import capture
from cases.transfer_records import GraphError
from cases.transfer_validation import validate
from core.analysis.errors import AnalysisError
from core.analysis.navigation import run_url
from core.analysis.retries import retry_analysis
from core.analysis.services import start_run
from core.analysis.source_picker import source_choices
from core.analysis.tests.testing import mock_worker_operation
from core.analysis.worker import process_run
from core.evidence_chat.analysis_reports import eligible_results
from core.models import AnalysisResult
from core.parsers import run_parser
from core.tests.testing import EvidenceViewTestMixin
from socialmedia.event_notices import compare
from socialmedia.event_parser import parse
from socialmedia.models import PublicCapture
from text.models import TextEvidence

OPERATION = "event_notices"
FRIDAY = "2027-04-16T19:00:00-04:00"
SATURDAY = "2027-04-17T20:00:00-04:00"
PUBLISHED = datetime(2027, 4, 1, 14, tzinfo=UTC)


def notice(**changes):
    fields = {
        "@context": "https://schema.org",
        "@type": "Event",
        "name": "Quay lights",
        "organizer": {"@type": "Organization", "name": "East Arts"},
        "startDate": FRIDAY,
        "endDate": "2027-04-16T21:00:00-04:00",
        "location": {"@type": "Place", "name": "Pier 4"},
        "eventStatus": "https://schema.org/EventScheduled",
        "image": "https://example.test/remote.png",
        **changes,
    }
    return json.dumps(
        {k: v for k, v in fields.items() if v is not None}, indent=2, ensure_ascii=False
    )


def revision():
    return notice(
        startDate=SATURDAY,
        previousStartDate=FRIDAY,
        endDate=None,
        eventStatus="https://schema.org/EventRescheduled",
        location={"@type": "Place", "name": "Assembly hall"},
    )


def keep(
    case,
    user,
    title,
    body,
    published=PUBLISHED,
    collected=PUBLISHED + timedelta(days=8),
):
    row = TextEvidence.objects.create(
        case=case,
        uploaded_by=user,
        title=title,
        body=body,
        source="Public notice",
        collected_at=collected,
    )
    PublicCapture.objects.create(
        case=case,
        text=row,
        claimed_author="East Arts",
        source_url="https://example.test/events",
        published_at=published,
        collected_at=collected,
    )
    return row


class NoticeParserTests(SimpleTestCase):
    def test_literal_unicode_and_escaped_values_keep_their_exact_ranges(self):
        text = notice(
            name='灯り "Quay" 🌙',
            location={"name": "Pier 4", "url": "https://example.test"},
        )
        parsed = run_parser(OPERATION, text.encode())
        for field, value in (
            ("name", '灯り "Quay" 🌙'),
            ("location", "Pier 4"),
            ("startDate", FRIDAY),
        ):
            cell = parsed["fields"][field]
            self.assertEqual(cell["value"], value)
            self.assertEqual(json.loads(text[cell["start"] : cell["end"]]), value)
        self.assertNotIn("remote.png", str(parsed))

    def test_reject_ambiguous_nonliteral_and_unbounded_inputs(self):
        for body in (
            notice(**{"@context": "https://example.test/context"}),
            notice(**{"@type": "Person"}),
            notice(location={"@context": "https://example.test", "name": "Hall"}),
            notice(name=None),
            notice(name=" " * 1200),
            notice(location=["a", "b"]),
            notice(startDate="2026-02-29"),
            notice(endDate="2027-04-16T25:00:00"),
            notice().replace('"name":', '"name":"Lost","name":', 1),
            notice().replace('"Pier 4"', '"Pier 4","name":"Other"'),
            notice() + "{}",
            notice().replace('"Pier 4"', "NaN"),
            notice().replace('"Pier 4"', r'"\ud800"'),
            "[" * 2000 + "]" * 2000,
            notice() + " " * 32768,
        ):
            with self.subTest(sample=body[:20]):
                self.assertIn("unsupported", parse(OPERATION, body.encode(), {}))


@override_settings(PANDECT_AIRGAP=True)
class NoticeComparisonTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("editor")
        self.a = keep(self.case, self.users["owner"], "Printed program", notice())
        self.b = keep(
            self.case,
            self.users["editor"],
            "Venue update",
            revision(),
            PUBLISHED + timedelta(days=3),
            PUBLISHED + timedelta(days=4),
        )

    def start(self, *items, role="editor", **kwargs):
        return start_run(
            self.users[role],
            self.case.pk,
            OPERATION,
            [{"kind": "text", "id": str(t.pk)} for t in items],
            **kwargs,
        )

    def complete(self, *items):
        run, created = self.start(*items)
        self.assertTrue(created)
        with patch("core.analysis.gateway.GatewayClient.infer") as infer:
            process_run(run.pk)
        infer.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, "complete", run.error_code)
        return run

    def test_publication_order_and_changes_reopen_the_exact_fields(self):
        run = self.complete(self.a, self.b)
        data = run.result.data
        self.assertIn("A was published before B", data["summary"])
        self.assertIn("rescheduled", data["summary"].lower())
        rows = {row["label"]: row for row in data["items"]}
        self.assertEqual(rows["Venue"]["values"]["Notice A"], "Pier 4")
        self.assertEqual(rows["Venue"]["values"]["Notice B"], "Assembly hall")
        self.assertTrue(all(row["report_only"] for row in rows.values()))
        self.assertFalse(run.result.findings.exists())
        self.login("viewer")
        with timezone.override("UTC"):
            page = self.client.get(run_url(self.case.pk, run.pk))
        self.assertContains(page, "1 Apr 2027, 14:00:00 UTC")
        self.assertContains(page, "Assembly hall")
        self.assertContains(page, "#capture-published")
        self.assertContains(page, "#capture-collected")
        for key, expected in (
            ("Reported start", SATURDAY),
            ("Venue", "Assembly hall"),
            ("Previous start", FRIDAY),
        ):
            anchor = rows[key]["anchors"][1]
            left, right = anchor["start"], anchor["end"]
            self.assertEqual(json.loads(self.b.body[left:right]), expected)
            self.assertContains(page, f"passage={left}-{right}")
        self.assertContains(page, "attendance")
        self.assertContains(page, "booking")

    def test_compare_like_for_like_starts_without_losing_literal_precision(self):
        for start, previous, expected in (
            ("2027-04-16T23:00:00Z", None, "same instant"),
            ("2027-04-16T19:00-04:00", None, "same instant"),
            ("2027-04-16", None, "unresolved"),
            ("2027-04-16T19:00", None, "unresolved"),
            (SATURDAY, "2027-04-16T23:00Z", "reported start changed"),
            (SATURDAY, "2027-04-16", "unresolved"),
        ):
            with self.subTest(start=start, previous=previous):
                later = keep(
                    self.case,
                    self.users["owner"],
                    "Update",
                    notice(startDate=start, previousStartDate=previous),
                    PUBLISHED + timedelta(days=1),
                )
                data = self.complete(self.a, later).result.data
                self.assertIn(expected, data["summary"])
                row = next(
                    row for row in data["items"] if row["label"] == "Reported start"
                )
                self.assertEqual(row["values"]["Notice B"], start)
                self.assertEqual(row["values"]["Notice A"], FRIDAY)

    def test_case_packages_cannot_swap_field_citations_or_change_dates(self):
        self.complete(self.a, self.b)
        graph, _ = capture(self.case)
        for mismatch in (
            "source_ids",
            "anchors",
            "literal",
            "published",
            "collected",
            "label",
            "missing",
            "summary",
            "warnings",
            "status",
        ):
            with self.subTest(mismatch=mismatch):
                modified = deepcopy(graph)
                data = modified["records"]["core.analysisresult"][0]["data"]
                rows = {row["label"]: row for row in data["items"]}
                if mismatch == "label":
                    rows["Venue"]["label"], rows["Organizer"]["label"] = (
                        "Organizer",
                        "Venue",
                    )
                elif mismatch == "missing":
                    data["items"] = [rows["Publication"], rows["Collection"]]
                elif mismatch == "summary":
                    data["summary"] = "Unverified event"
                elif mismatch == "warnings":
                    data["warnings"] = []
                elif mismatch == "status":
                    modified["records"]["core.analysisrun"][0]["status"] = "partial"
                elif mismatch == "literal":
                    rows["Venue"]["values"]["Notice A"] = "Hidden change"
                elif mismatch == "published":
                    rows["Publication"]["anchors"][0]["capture_field"] = "collected"
                elif mismatch == "collected":
                    rows["Collection"]["values"]["Notice B"] = PUBLISHED.isoformat()
                else:
                    rows["Venue"][mismatch].reverse()
                with self.assertRaisesMessage(GraphError, "notice"):
                    validate(modified)

    def test_transfer_rechecks_each_original_once_per_validation(self):
        self.complete(self.a, self.b)
        self.complete(self.b, self.a)
        graph, _ = capture(self.case)
        with patch("socialmedia.event_notices.run_parser", wraps=run_parser) as reader:
            validate(graph)
            self.assertEqual(reader.call_count, 2)
        with patch(
            "socialmedia.event_notices.run_parser",
            side_effect=AnalysisError("parser_unavailable"),
        ):
            with self.assertRaisesMessage(GraphError, "notice"):
                validate(graph)

    def test_transfer_preserves_history_when_an_original_is_unavailable(self):
        run = self.complete(self.a, self.b)
        TextEvidence.objects.filter(pk=self.a.pk).delete()
        graph, _ = capture(self.case)
        self.assertIn(
            {"model": "text.textevidence", "id": str(self.a.pk)}, graph["unavailable"]
        )
        self.assertNotContains(
            self.client.get(run_url(self.case.pk, run.pk)), "Assembly hall"
        )
        self.assertEqual(len(graph["records"]["core.analysisresult"]), 1)

    def test_postponement_cancellation_syndication_and_reversed_selection(self):
        for state, start, phrase in (
            ("EventPostponed", None, "No replacement date"),
            ("EventPostponed", FRIDAY, "No replacement date"),
            ("EventCancelled", FRIDAY, "cancelled plan"),
            ("EventScheduled", FRIDAY, "venue wording changed"),
        ):
            with self.subTest(state=state, start=start):
                update = keep(
                    self.case,
                    self.users["owner"],
                    "Correction",
                    notice(
                        eventStatus="https://schema.org/" + state,
                        startDate=start,
                        location="Room B",
                    ),
                    PUBLISHED + timedelta(days=1),
                )
                data = self.complete(update, self.a).result.data
                self.assertIn("B was published before A", data["summary"])
                self.assertIn(phrase, data["summary"])
                if not start:
                    row = next(
                        row for row in data["items"] if row["label"] == "Reported start"
                    )
                    self.assertEqual(row["values"]["Notice A"], "Not supplied")
                    self.assertNotIn("start", row["anchors"][0])

        copy = keep(
            self.case,
            self.users["editor"],
            "Wire copy",
            notice(image="https://example.test/other.png"),
            PUBLISHED + timedelta(days=2),
        )
        data = self.complete(self.a, copy).result.data
        self.assertIn("syndicated copy", data["summary"])
        self.assertEqual(len(data["items"][0]["anchors"]), 2)

    def test_never_infer_order_from_retrieval_or_resolve_conflicting_claims(self):
        for date, body in (
            (None, revision()),
            (PUBLISHED, revision()),
            (PUBLISHED + timedelta(days=9), revision()),
            (PUBLISHED + timedelta(days=2), notice(name="Different festival")),
            (PUBLISHED + timedelta(days=2), notice(previousStartDate=SATURDAY)),
        ):
            with self.subTest(date=date):
                later = keep(
                    self.case,
                    self.users["owner"],
                    "Notice",
                    body,
                    date,
                    PUBLISHED + timedelta(days=3),
                )
                data = self.complete(self.a, later).result.data
                self.assertIn("unresolved", data["summary"])
                self.assertNotIn("rescheduled", data["summary"])
                self.assertEqual(
                    data["items"][0]["values"]["Notice B"],
                    date.isoformat() if date else "Not recorded",
                )

    def test_unsupported_original_yields_partial_comparison_and_markup_is_inert(self):
        attack = '<img src="https://example.test/a" onerror="alert()">'
        a = keep(self.case, self.users["owner"], "Handbill", notice(location=attack))
        b = keep(
            self.case,
            self.users["editor"],
            "Unknown",
            "<script>" + revision() + "</script>",
        )
        run, _ = self.start(a, b)
        process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, "partial")
        page = self.client.get(run_url(self.case.pk, run.pk))
        self.assertContains(page, "Unsupported notice")
        self.assertContains(page, "&lt;img")
        self.assertNotContains(page, attack)
        self.assertNotContains(page, "Assembly hall")
        self.assertNotContains(page, "remote.png")
        capture(self.case)

    def test_only_an_exact_pair_of_active_case_excerpts_can_start(self):
        foreign = keep(self.other_case, self.users["outsider"], "Foreign", notice())
        plain = self.text()
        with self.assertRaises(Http404):
            self.start(self.a, foreign)
        with self.assertRaises(PermissionDenied):
            self.start(self.a, self.b, role="viewer")
        with self.assertRaises(Http404):
            self.start(self.a, self.b, role="outsider")
        huge = keep(self.case, self.users["owner"], "Too large", "x" * 32768)
        for items in (
            (self.a,),
            (self.a, self.a),
            (self.b, plain),
            (self.b, huge),
            (self.a, self.b, plain),
        ):
            with self.assertRaises(ValidationError):
                self.start(*items)
        self.assertFalse(
            source_choices(self.case, OPERATION, selected=[f"text:{plain.pk}"]).retained
        )
        for field, value in (
            ("result_id", str(self.case.pk)),
            ("attachment_id", str(self.case.pk)),
            ("geocode_candidate", 0),
        ):
            with self.assertRaises(ValidationError):
                start_run(
                    self.users["owner"],
                    self.case.pk,
                    OPERATION,
                    [
                        {"kind": "text", "id": str(self.a.pk), field: value},
                        {"kind": "text", "id": str(self.b.pk)},
                    ],
                )
        self.assertEqual(
            set(dict(source_choices(self.case, OPERATION))),
            {f"text:{row.pk}" for row in (self.a, self.b, huge)},
        )

    @override_settings(PANDECT_AIRGAP=False)
    def test_search_stays_local_and_no_generated_report_is_offered_to_chat(self):
        self.case.external_ai_enabled = True
        self.case.save(update_fields=["external_ai_enabled"])
        path = reverse("core:analysis:create", args=[self.case.pk])
        with patch("core.analysis.submission_views.related_sources") as search:
            page = self.client.post(
                path, {"operation": OPERATION, "q": "Venue", "browse_sources": "search"}
            )
        search.assert_not_called()
        self.assertContains(page, "Venue update")
        self.assertNotContains(page, "Printed program")
        self.assertFalse(page.context["search_permitted"])
        run = self.complete(self.a, self.b)
        self.assertFalse(run.external_processing)
        self.assertFalse(eligible_results(self.case).filter(pk=run.result.pk).exists())

    def test_parser_interruption_allows_one_explicit_retry_with_the_same_sources(self):
        run, _ = self.start(self.a, self.b)
        with patch(
            "socialmedia.event_notices.run_parser",
            side_effect=AnalysisError("parser_timeout"),
        ):
            self.assertEqual(process_run(run.pk), "parser_timeout")
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())
        receipt = uuid4()

        def retry():
            return retry_analysis(
                self.users["owner"], self.case.pk, run.pk, submission_id=receipt
            )

        again, created, code = retry()
        self.assertTrue(created, code)
        self.assertEqual(again.inputs, run.inputs)
        self.assertEqual(retry(), (again, False, ""))
        process_run(again.pk)
        process_run(again.pk)
        self.assertEqual(AnalysisResult.objects.filter(run=again).count(), 1)

    def test_two_invalid_notices_retain_only_the_capture_details_and_missing_fields(
        self,
    ):
        a = keep(self.case, self.users["owner"], "Handbill", "Friday")
        b = keep(self.case, self.users["owner"], "Page", "<p>Saturday</p>")
        run, _ = self.start(a, b)
        process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, "unsupported")
        self.assertNotIn("Friday", str(run.result.data))
        self.assertNotIn("Saturday", str(run.result.data))
        self.assertIn("unresolved", run.result.data["summary"])
        capture(self.case)

    def test_pinned_dates_protect_replay_history_export_and_case_transfer(self):
        done = self.complete(self.a, self.b)
        detail = run_url(self.case.pk, done.pk)
        download = reverse("core:analysis:download", args=[self.case.pk, done.pk])
        saved = json.loads(self.client.get(download).content)
        self.assertEqual(
            saved["inputs"][0]["notice_capture"]["published"], PUBLISHED.isoformat()
        )
        graph, _ = capture(self.case)
        graph["records"]["socialmedia.publiccapture"][0]["published_at"] = None
        with self.assertRaisesMessage(GraphError, "public capture"):
            validate(graph)
        queued, _ = self.start(self.a, self.b)
        PublicCapture.objects.filter(text=self.b).update(published_at=None)
        self.assertEqual(process_run(queued.pk), "source_changed")
        with self.assertRaisesMessage(AnalysisError, "source_changed"):
            self.start(self.a, self.b, previous_run=queued)
        self.assertContains(self.client.get(detail), "Result withheld")
        self.assertEqual(self.client.get(download).status_code, 404)

    def test_archive_tamper_and_revocation_stop_publication_and_access(self):
        done = self.complete(self.a, self.b)
        detail = run_url(self.case.pk, done.pk)
        download = reverse("core:analysis:download", args=[self.case.pk, done.pk])
        queued, _ = self.start(self.a, self.b)
        self.client.post(self.url("archive", self.a))
        self.assertEqual(process_run(queued.pk), "source_archived")
        self.assertNotContains(self.client.get(detail), "Assembly hall")
        self.assertEqual(self.client.get(download).status_code, 404)
        self.client.post(self.url("restore", self.a))
        TextEvidence.objects.filter(pk=self.b.pk).update(body=notice())
        self.assertContains(self.client.get(detail), "Result withheld")
        TextEvidence.objects.filter(pk=self.b.pk).update(body=self.b.body)
        self.assertContains(self.client.get(detail), "Assembly hall")
        queued, _ = self.start(self.a, self.b)

        def revoke(*args, **kwargs):
            result = compare(*args, **kwargs)
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            return result

        with mock_worker_operation(queued, revoke):
            self.assertEqual(process_run(queued.pk), "access_removed")
        self.assertFalse(AnalysisResult.objects.filter(run=queued).exists())
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(self.client.get(download).status_code, 404)
