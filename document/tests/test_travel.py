"""A generated, one-leg-per-message flight itinerary. No provider accounts."""

import json
from datetime import UTC, datetime
from email.message import EmailMessage
from email.policy import SMTP
from html import escape
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.http import Http404
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from cases.permissions import get_case_for_verified_user
from cases.transfer_archive import TransferError
from cases.transfer_graph import capture
from cases.transfer_large_records import DiskRecords
from cases.transfer_publication import insert
from cases.transfer_records import GraphError, graph_file_id
from cases.transfer_validation import validate, validate_files
from core.analysis.bulk import prepare_case_analysis_batch
from core.analysis.errors import AnalysisError
from core.analysis.retries import retry_analysis, start_failed_retries
from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.evidence.retention import set_evidence_archive
from core.models import AnalysisReportIndex, AnalysisResult, AnalysisRun
from core.parsers import run_parser
from core.storage import open_private_file
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence

OPERATION = "travel_history"
REFERENCE = "TEST-FQ912"
TRAVELER = "Arden Example"
EARLY = "2027-06-01T18:20:00-04:00"
LATE = "2027-06-01T20:30:00-04:00"


def reservation():
    return {
        "@context": "https://schema.org",
        "@type": "FlightReservation",
        "reservationNumber": REFERENCE,
        "reservationStatus": "https://schema.org/ReservationConfirmed",
        "underName": {"@type": "Person", "name": TRAVELER},
        "reservationFor": {
            "@type": "Flight",
            "flightNumber": "317",
            "airline": {"@type": "Airline", "name": "Harbour Air Example"},
            "departureAirport": {"@type": "Airport", "iataCode": "AAA"},
            "arrivalAirport": {"@type": "Airport", "iataCode": "BBB"},
            "departureTime": EARLY,
            "arrivalTime": "2027-06-02T10:40:00+02:00",
        },
    }


def email_bytes(
    day=1,
    *,
    status="Confirmed",
    depart=EARLY,
    leg="1 of 2",
    traveler=TRAVELER,
    booking=REFERENCE,
    markup=None,
    extra="",
    plain=False,
    attachment=False,
    omit=(),
):
    message = EmailMessage(policy=SMTP)
    message["From"] = "reservations@example.test"
    message["Subject"] = "Your flight"
    if day:
        message["Date"] = datetime(2027, 5, day, 16, 0, tzinfo=UTC)
    fields = {
        "Booking reference": booking,
        "Status": status,
        "Traveler": traveler,
        "Leg": leg,
        "Airline": "Harbour Air Example",
        "Flight": "317",
        "From": "AAA",
        "To": "BBB",
        "Departure": depart,
        "Arrival": "2027-06-02T10:40:00+02:00",
    }
    lines = ["Flight itinerary"] + [
        f"{k}: {v}" for k, v in fields.items() if k not in omit
    ]
    if plain:
        message.set_content("\n".join(lines) + extra)
    else:
        html = "".join(f"<p>{escape(line)}</p>" for line in lines)
        if markup is not None:
            html += (
                '<script type="application/ld+json">' + json.dumps(markup) + "</script>"
            )
        message.set_content(html + extra, subtype="html")
    if attachment:
        message.add_attachment("Unrelated private text", filename="note.txt")
    return message.as_bytes()


def document(case, name, content):
    return DocumentEvidence.objects.create(
        case=case,
        uploaded_by=case.owner,
        title=name,
        file=ContentFile(content, name=name),
    )


class TravelFieldsTests(SimpleTestCase):
    def test_the_normal_reader_omits_structured_conflict_and_never_opens_it(self):
        message = email_bytes(
            2, status="Amended", depart=LATE, markup=reservation(), attachment=True
        )
        manual = run_parser("document_preview", message, options={"email": True})
        self.assertIn(LATE, manual["text"])
        self.assertNotIn(EARLY, manual["text"])
        parsed = run_parser(OPERATION, message)
        field = parsed["fields"]["departure"]
        self.assertEqual(field["value"], LATE)
        self.assertEqual(field["markup"], EARLY)
        self.assertEqual(field["path"], "reservationFor.departureTime")
        self.assertEqual(field["part"], "1")
        self.assertEqual(field["line"], 10)
        self.assertTrue(field["conflict"])
        self.assertNotIn("Unrelated private text", str(parsed))
        self.assertIn("skipped", str(parsed))

    def test_literal_header_and_decoded_body_each_have_their_own_address(self):
        date = "1 May 2027 11:00:00 -0500"
        message = email_bytes(plain=True).replace(
            b"Sat, 01 May 2027 16:00:00 +0000", date.encode()
        )
        parsed = run_parser(OPERATION, message)
        self.assertEqual(parsed["order"], "2027-05-01T11:00:00-05:00")
        self.assertEqual(parsed["fields"]["date"], {"header": "Date", "value": date})
        self.assertEqual(
            parsed["fields"]["booking"], {"part": "1", "line": 2, "value": REFERENCE}
        )
        for invalid in (
            message.replace(b"-0500", b"-0000"),
            message.replace(b"-0500", b"+0060"),
            message.replace(b"-0500", b"+0000 +0800"),
            message.replace(b"-0500", b"+200"),
            message.replace(b"-0500", b"1234"),
            message.replace(b"1 May", b"Fri, 1 May"),
            message.replace(b"2027", b"0028"),
            message.replace(b"2027", b"0000"),
            message.replace(b"2027", b"0099"),
            message.replace(b"Date: ", b"Date: duplicate\r\nDate: "),
            email_bytes(None),
        ):
            self.assertIsNone(run_parser(OPERATION, invalid)["order"])

    def test_ambiguous_markup_is_never_used_as_the_text(self):
        inline = '<script type="application/ld+json">{}</script>'
        for extra in (
            inline.replace("{}", '{"@type":"Other",' + json.dumps(reservation())[1:]),
            inline.replace("{}", json.dumps(reservation())) * 2,
            inline.replace(
                "{}", json.dumps(reservation() | {"@context": "https://example.test"})
            ),
            inline.replace(
                "{}", json.dumps(reservation() | {"underName": {"name": "\udfff"}})
            ),
            inline.replace("{}", json.dumps(reservation() | {"long": "a" * 32768})),
            inline.replace("{}", json.dumps(reservation() | {"@graph": []})),
        ):
            parsed = run_parser(OPERATION, email_bytes(extra=extra))
            self.assertIn("ambiguous reservation markup", str(parsed["notes"]))
            self.assertEqual(parsed["fields"]["departure"]["value"], EARLY)
            self.assertNotIn("markup", parsed["fields"]["departure"])

    def test_missing_and_duplicate_wording_and_equivalent_instants(self):
        parsed = run_parser(
            OPERATION,
            email_bytes(
                markup=reservation(),
                depart="2027-06-01T22:20:00Z",
                omit=("From",),
                extra="<p>Traveler: Another name</p><p>More text</p>",
            ),
        )
        self.assertFalse(parsed["fields"]["departure"]["conflict"])
        self.assertFalse(parsed["fields"]["status"]["conflict"])
        self.assertEqual(parsed["fields"]["origin"]["markup"], "AAA")
        for key in ("origin", "traveler"):
            self.assertNotIn("value", parsed["fields"][key])
        self.assertIn("Repeated or invalid fields skipped · Traveler", str(parsed))
        self.assertIn("Other body lines skipped", str(parsed))

    def test_other_markup_fields_do_not_enter_the_saved_comparison(self):
        markup = reservation()
        markup["reservationFor"]["ticket"] = "Exclude this"
        parsed = run_parser(OPERATION, email_bytes(markup=markup))
        self.assertIn("Other markup fields skipped · 1", str(parsed))
        self.assertNotIn("Exclude this", str(parsed))

    def test_unrelated_and_empty_layout_cannot_claim_coverage(self):
        for content in (
            b"Subject: Test\r\n\r\nOnly a ticket",
            b"Subject: Test\r\n\r\nFlight itinerary\r\nNo recognized labels",
            email_bytes(plain=True, extra="\nEnd" * 130),
            email_bytes(plain=True, extra="\x00"),
        ):
            self.assertFalse(run_parser(OPERATION, content)["supported"])


@override_settings(PANDECT_AIRGAP=True)
class TravelHistoryTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("editor")
        self.first = document(self.case, "Confirmation.eml", email_bytes())
        self.update = document(
            self.case,
            "Amendment.EML",
            email_bytes(2, status="Amended", depart=LATE, markup=reservation()),
        )
        self.last = document(
            self.case,
            "Cancellation.eml",
            email_bytes(3, status="Cancelled", depart=LATE),
        )

    def start(self, *emails, role="editor", **kwargs):
        return start_run(
            self.users[role],
            self.case.pk,
            OPERATION,
            [{"kind": "document", "id": str(d.pk)} for d in emails],
            **kwargs,
        )[0]

    def complete(self, *emails):
        run = self.start(*emails)
        with (
            patch("core.analysis.gateway.GatewayClient.request") as gateway,
            patch("core.case_search.indexing.changed") as index,
            self.assertLogs("core.background.analysis", level="INFO") as logs,
        ):
            process_run(run.pk)
        gateway.assert_not_called()
        index.assert_not_called()
        for private in (REFERENCE, TRAVELER):
            self.assertNotIn(private, str(logs.output))
        run.refresh_from_db()
        self.assertIn(run.status, ("complete", "partial"), run.error_code)
        return run

    def test_history_orders_supplied_dates_and_cites_amendment_and_cancellation(self):
        run = self.complete(self.last, self.first, self.update)
        data = run.result.data
        self.assertEqual(
            [item["label"] for item in data["items"]],
            ["Confirmed itinerary", "Amended itinerary", "Cancelled itinerary"],
        )
        self.assertIn("Departure changed", str(data))
        self.assertIn("Missing leg 2", str(data))
        self.assertFalse(run.result.findings.exists())
        self.login("viewer")
        page = self.client.get(
            reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        )
        for value in (
            EARLY,
            LATE,
            "Conflicting markup",
            "payment",
            "boarding",
            "arrival",
            "travel_field=departure",
        ):
            self.assertContains(page, value)

    def urls(self, run):
        return [
            reverse(f"core:analysis:{name}", args=[self.case.pk, run.pk])
            for name in ("detail", "download")
        ]

    def test_coincident_references_do_not_compare_different_travelers(self):
        other = document(
            self.case,
            "Different.eml",
            email_bytes(2, traveler="Sky Example", depart=LATE),
        )
        run = self.complete(self.first, other)
        self.assertEqual(run.status, "partial")
        for row in run.result.data["items"]:
            self.assertIn("Shared reference", row["values"]["Coverage"])
            self.assertEqual(row["text"], "")

    def test_distinct_legs_and_repeated_messages_survive(self):
        other = document(
            self.case, "Second.eml", email_bytes(2, leg="2 of 2", depart=LATE)
        )
        run = self.complete(self.first, other)
        self.assertEqual(run.status, "complete")
        self.assertNotIn("changed", str(run.result.data))
        copy = document(self.case, "Copy.eml", email_bytes())
        run = self.complete(self.first, copy, self.last)
        self.assertEqual(len(run.result.data["items"]), 3)
        self.assertIn("order unresolved", run.result.data["summary"])
        self.assertNotIn("changed", str(run.result.data))

    def test_schedule_wording_and_incomplete_selections(self):
        no_zone = document(
            self.case, "Local.eml", email_bytes(2, depart="2027-06-01T23:00")
        )
        run = self.complete(self.first, no_zone)
        self.assertIn("Timing remains unresolved", str(run.result.data))
        bad = document(self.case, "Invalid.eml", b"not an email")
        run = self.complete(self.first, bad)
        self.assertEqual(run.status, "partial")
        self.assertIn("Unsupported flight email", str(run.result.data))
        self.assertIn("order unresolved", run.result.data["summary"])

    def test_invalid_message_offset_cannot_establish_a_change(self):
        later = document(
            self.case,
            "Ambiguous.eml",
            email_bytes(2, depart=LATE).replace(b"+0000", b"+0060"),
        )
        result = self.complete(self.first, later).result.data
        self.assertIn("+0060", str(result["items"]))
        self.assertIn("order unresolved", result["summary"])
        self.assertNotIn("Departure changed", str(result))

    def test_missing_schedule_is_not_reported_as_unchanged(self):
        later = document(
            self.case, "Next.eml", email_bytes(2, omit=("Departure", "Arrival"))
        )
        run = self.complete(self.first, later)
        self.assertIn("Incomplete schedule", run.result.data["items"][1]["text"])

    def test_access_scope_and_limits(self):
        for role in ("viewer", "outsider"):
            with self.assertRaises((PermissionDenied, Http404)):
                self.start(self.first, self.update, role=role)
        CaseMembership.objects.create(
            case=self.other_case, user=self.users["editor"], role="editor"
        )
        outside = document(self.other_case, "Outside.eml", email_bytes())
        with self.assertRaises(Http404):
            self.start(outside, self.first)
        plain = document(self.case, "Other.txt", email_bytes())
        for invalid in ((self.first,), (self.first, plain)):
            with self.assertRaises(ValidationError):
                self.start(*invalid)
        with (
            self.settings(PANDECT_ANALYSIS_MAX_BYTES=self.first.byte_size + 1),
            self.assertRaises(ValidationError),
        ):
            self.start(self.first, self.update)

    def test_search_stays_local_and_includes_only_eligible_originals(self):
        document(self.case, "Confirmation.txt", email_bytes())
        document(self.other_case, "Confirmation-other.eml", email_bytes())
        with (
            self.settings(PANDECT_AIRGAP=False),
            patch("core.analysis.submission_views.related_sources") as hosted,
        ):
            page = self.client.post(
                reverse("core:analysis:create", args=[self.case.pk]),
                {
                    "browse_sources": "search",
                    "q": "Confirmation",
                    "operation": OPERATION,
                },
            )
        hosted.assert_not_called()
        self.assertContains(page, "Confirmation.eml")
        self.assertNotContains(page, "Confirmation-other.eml")
        self.assertNotContains(page, "Confirmation.txt")

    def test_retry_after_timeout_leaves_one_report_and_no_external_traffic(self):
        run = self.start(self.first, self.update)
        with (
            patch("core.analysis.gateway.GatewayClient.request") as gateway,
            patch(
                "document.analysis.travel.run_parser",
                side_effect=[
                    run_parser(OPERATION, email_bytes()),
                    AnalysisError("parser_timeout"),
                ],
            ),
            self.assertLogs("core.background.analysis", level="INFO") as logs,
        ):
            self.assertEqual(process_run(run.pk), "parser_timeout")
        gateway.assert_not_called()
        self.assertNotIn(REFERENCE, str(logs.output))
        self.assertFalse(AnalysisResult.objects.exists())
        retry, created, error = retry_analysis(
            self.users["editor"], self.case.pk, run.pk
        )
        self.assertTrue(created, error)
        self.assertEqual(retry.inputs, run.inputs)
        process_run(retry.pk)
        process_run(retry.pk)
        self.assertEqual(AnalysisResult.objects.count(), 1)
        self.assertEqual(len(retry.result.data["items"]), 2)

    def test_revocation_before_and_during_run(self):
        pending = self.start(self.first, self.last)
        running = self.start(self.first, self.update)

        def revoke(*args):
            value = run_parser(*args)
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            return value

        with patch("document.analysis.travel.run_parser", side_effect=revoke) as parser:
            self.assertEqual(process_run(running.pk), "access_removed")
            self.assertEqual(process_run(pending.pk), "access_removed")
            parser.assert_called_once()
        self.assertFalse(AnalysisResult.objects.exists())

    def test_originals_rechecked_at_publication_inspection_download_and_retry(self):
        saved = self.complete(self.first, self.update)
        pending = self.start(self.first, self.update)
        detail, download = self.urls(saved)
        self.login("viewer")
        self.assertIn(
            b"reservationFor.departureTime", self.client.get(download).content
        )

        changed = False

        def read(record, case_id, **kwargs):
            if changed and record.pk == self.first.pk:
                return BytesIO(b"changed")
            return open_private_file(record, case_id, **kwargs)

        def swap(*args):
            nonlocal changed
            result = run_parser(*args)
            changed = True
            return result

        with (
            patch("core.storage.open_private_file", side_effect=read),
            patch("document.analysis.travel.run_parser", side_effect=swap),
        ):
            self.assertEqual(process_run(pending.pk), "source_changed")
            self.assertFalse(AnalysisResult.objects.filter(run=pending).exists())
            self.assertContains(self.client.get(detail), "Result withheld")
            self.assertEqual(self.client.get(download).status_code, 404)
            self.assertEqual(
                retry_analysis(self.users["owner"], self.case.pk, saved.pk)[2],
                "source_changed",
            )

    def test_lost_view_access_and_archive_withhold_saved_results(self):
        saved = self.complete(self.first, self.last)
        detail, download = self.urls(saved)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        self.login("viewer")
        for url in (
            detail,
            download,
            self.url("detail", self.first, "document") + "?travel_field=booking",
        ):
            self.assertEqual(self.client.get(url).status_code, 404)
        pending = self.start(self.first, self.last)
        self.login("owner")
        set_evidence_archive(
            self.users["owner"], self.case.pk, "document", self.first.pk, archived=True
        )
        self.assertEqual(process_run(pending.pk), "source_archived")
        self.assertContains(self.client.get(detail), "Result withheld")
        self.assertEqual(self.client.get(download).status_code, 404)
        self.assertEqual(
            retry_analysis(self.users["owner"], self.case.pk, saved.pk)[2],
            "source_archived",
        )

    def test_review_and_download_recheck_access_after_success_and_failure(self):
        saved = self.complete(self.first, self.update)
        self.login("viewer")
        viewer = self.users["viewer"]
        reader = self.url("detail", self.update, "document") + "?travel_field=departure"

        def revoke(*args, **kwargs):
            CaseMembership.objects.filter(case=self.case, user=viewer).delete()
            if fail:
                raise OSError
            return open_private_file(*args, **kwargs)

        for url in (*self.urls(saved), reader):
            for fail in (False, True):
                with (
                    self.subTest(url=url, fail=fail),
                    patch("core.storage.open_private_file", side_effect=revoke),
                ):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 404)
                    self.assertNotIn(REFERENCE.encode(), response.content)
                CaseMembership.objects.create(
                    case=self.case, user=viewer, role="viewer"
                )

    def test_disabling_the_editor_during_final_verification_blocks_publication(self):
        run = self.start(self.first, self.update)
        actor = self.users["editor"]
        reads = []

        def deactivate(record, case_id, **kwargs):
            reads.append((record.pk, kwargs.get("deadline")))
            if len(reads) == 4:
                actor.is_active = False
                actor.save(update_fields=["is_active"])
            return open_private_file(record, case_id, **kwargs)

        with patch("core.storage.open_private_file", side_effect=deactivate):
            self.assertEqual(process_run(run.pk), "access_removed")
        self.assertFalse(AnalysisResult.objects.exists())
        self.assertIsNotNone(reads[-1][1])
        self.assertEqual(reads[-1][1], reads[-2][1])

    def test_retry_and_report_recheck_active_sources_after_read(self):
        saved = self.complete(self.first, self.update)
        self.login("owner")
        actor = self.users["editor"]

        def archive(record, case_id, **kwargs):
            if record.pk == self.update.pk:
                set_evidence_archive(
                    self.case.owner, case_id, "document", record.pk, archived=True
                )
            return open_private_file(record, case_id, **kwargs)

        for url in self.urls(saved):
            with (
                self.subTest(url=url),
                patch("core.storage.open_private_file", side_effect=archive),
            ):
                self.assertNotIn(LATE.encode(), self.client.get(url).content)
            set_evidence_archive(
                self.case.owner,
                self.case.pk,
                "document",
                self.update.pk,
                archived=False,
            )

        def revoke(*args, **kwargs):
            CaseMembership.objects.filter(case=self.case, user=actor).delete()
            return open_private_file(*args, **kwargs)

        with (
            patch("core.storage.open_private_file", side_effect=revoke),
            self.assertRaises(Http404),
        ):
            retry_analysis(actor, self.case.pk, saved.pk)
        self.assertFalse(AnalysisRun.objects.filter(previous_run=saved).exists())

    def test_only_bounded_checks_run_on_interactive_review_and_retry(self):
        saved = self.complete(self.first, self.update)
        self.login("owner")
        detail, download = self.urls(saved)
        with (
            patch("core.analysis.source_resolution.original_exists") as exists,
            patch("core.storage.open_private_file", wraps=open_private_file) as opened,
        ):
            with patch("document.analysis.travel.reserve_request", return_value=False):
                for url in (detail, download):
                    response = self.client.get(url)
                    self.assertContains(
                        response, "Try again in a minute", status_code=429
                    )
                    self.assertEqual(response["Retry-After"], "60")
                    self.assertNotIn(REFERENCE.encode(), response.content)
                self.assertEqual(
                    retry_analysis(self.case.owner, self.case.pk, saved.pk)[2],
                    "original_review_rate_limit",
                )
            with patch(
                "document.analysis.travel.preview_slot",
                side_effect=AnalysisError("preview_busy"),
            ):
                for url in (detail, download):
                    self.assertContains(
                        self.client.get(url), "Try again shortly", status_code=503
                    )
            opened.assert_not_called()
            self.assertFalse(AnalysisRun.objects.filter(previous_run=saved).exists())
            for url in (detail, download):
                opened.reset_mock()
                self.assertEqual(self.client.get(url).status_code, 200)
                first, second = opened.call_args_list
                self.assertIsNotNone(first.kwargs["deadline"])
                self.assertEqual(first.kwargs["deadline"], second.kwargs["deadline"])
            opened.reset_mock()
            retry, created, error = retry_analysis(
                self.case.owner, self.case.pk, saved.pk
            )
            self.assertTrue(created, error)
            self.assertEqual(retry.inputs, saved.inputs)
            self.assertEqual(opened.call_count, len(saved.inputs))
            exists.assert_not_called()

    def test_archive_between_verification_and_retry_lock_prevents_dispatch(self):
        saved = self.complete(self.first, self.update)

        def archive(*args, **kwargs):
            set_evidence_archive(
                self.case.owner, self.case.pk, "document", self.first.pk, archived=True
            )
            return get_case_for_verified_user(*args, **kwargs)

        with patch(
            "core.analysis.retries.get_case_for_verified_user", side_effect=archive
        ):
            self.assertEqual(
                retry_analysis(self.case.owner, self.case.pk, saved.pk)[2],
                "source_archived",
            )
        self.assertFalse(AnalysisRun.objects.filter(previous_run=saved).exists())

    def test_failed_page_checks_pins_without_storage_and_worker_checks_bytes(self):
        saved = self.start(self.first, self.update)
        changed = self.start(self.first, self.update)
        AnalysisRun.objects.filter(pk__in=[saved.pk, changed.pk]).update(
            status="failed", finished_at=timezone.now()
        )
        changed.inputs[1]["sha256"] = "0" * 64
        AnalysisRun.objects.filter(pk=changed.pk).update(inputs=changed.inputs)
        batch, _ = start_failed_retries(
            self.users["editor"],
            self.case.pk,
            submission_id=uuid4(),
            after_batch_id=None,
        )
        with (
            patch("core.analysis.source_resolution.original_exists") as exists,
            patch("core.storage.open_private_file", wraps=open_private_file) as opened,
        ):
            self.assertEqual(prepare_case_analysis_batch(batch.pk), "complete")
            self.assertEqual((exists.call_count, opened.call_count), (0, 0))
        batch.refresh_from_db()
        self.assertEqual((batch.queued_runs, batch.unavailable_sources), (1, 1))
        self.assertFalse(AnalysisRun.objects.filter(previous_run=changed).exists())
        retry = AnalysisRun.objects.get(previous_run=saved)
        self.assertEqual(retry.inputs, saved.inputs)
        with patch("core.storage.open_private_file", return_value=BytesIO(b"changed")):
            self.assertEqual(process_run(retry.pk), "source_changed")
        self.assertFalse(AnalysisResult.objects.exists())

    def test_import_rejects_provider_claims_for_local_runs_even_without_results(self):
        self.complete(self.first, self.update)
        failed = self.start(self.first, self.last)
        AnalysisRun.objects.filter(pk=failed.pk).update(
            status="failed", error_code="parser_timeout", finished_at=timezone.now()
        )
        graph, _ = capture(self.case)
        validate(graph)
        execution = {"location": "external", "model": "Example"}
        for run in graph["records"]["core.analysisrun"]:
            for key, value in (
                ("parameters", {"_execution": execution}),
                ("external_processing", True),
            ):
                original = run[key]
                run[key] = value
                with (
                    self.subTest(status=run["status"], field=key),
                    self.assertRaises(GraphError),
                ):
                    validate(graph)
                run[key] = original
        (result,) = graph["records"]["core.analysisresult"]
        result["provenance"]["execution"] = execution
        with self.assertRaises(GraphError):
            validate_files(graph, self.open_file)

    def test_import_uses_the_checked_bytes_even_if_the_visible_fields_match(self):
        self.complete(self.first, self.update)
        graph, _ = capture(self.case)

        def changed(key):
            with self.open_file(key) as source:
                return BytesIO(b"X-Changed: yes\r\n" + source.read())

        with self.assertRaises(GraphError):
            validate_files(graph, changed)

    def test_import_caps_file_count_bytes_and_time_across_reports(self):
        self.complete(self.first, self.update)
        self.complete(self.first, self.last)
        graph, _ = capture(self.case)
        for name, limit in (
            ("MAX_FLIGHT_FILES", 2),
            ("MAX_FLIGHT_BYTES", self.first.byte_size + self.update.byte_size),
            ("FLIGHT_SECONDS", 0),
        ):
            with (
                self.subTest(limit=name),
                patch("cases.transfer_validation." + name, limit),
                self.assertRaises(TransferError) as raised,
            ):
                validate_files(graph, self.open_file)
            self.assertEqual(raised.exception.code, "flight_limit")

    def open_file(self, key):
        for source in (self.first, self.update, self.last):
            if graph_file_id("document.documentevidence", source.pk) == key:
                return source.file.open("rb")
        self.fail("Unexpected original file")

    def test_transfer_rechecks_fields_against_originals_without_artifacts(self):
        self.complete(self.first, self.update)
        graph, _ = capture(self.case)
        self.assertNotIn("core.analysisartifact", graph["records"])
        validate_files(graph, self.open_file)
        with DiskRecords.open(16 * 1024**2) as records:
            large, _ = capture(self.case, records=records)
            validate_files(large, self.open_file)
        [result] = graph["records"]["core.analysisresult"]
        data = result["data"]
        departure = next(
            a for a in data["items"][1]["anchors"] if a["field"] == "departure"
        )
        for record, field, value in (
            (departure, "value", EARLY),
            (departure, "field", "arrival"),
            (departure, "line", 1),
            (departure, "markup", LATE),
            (data, "summary", "Invented history"),
            (data, "items", data["items"][:1]),
            (result["provenance"], "source_inputs", []),
            (result["provenance"], "method_version", "2"),
            (result["provenance"], "external_processing", True),
            (result["provenance"], "external_processing", 0),
        ):
            original = record[field]
            record[field] = value
            with self.subTest(field=field), self.assertRaises(GraphError):
                validate_files(graph, self.open_file)
            record[field] = original
        with (
            patch(
                "document.analysis.travel.run_parser",
                side_effect=AnalysisError("parser_timeout"),
            ),
            self.assertRaises(GraphError),
        ):
            validate_files(graph, self.open_file)

    def test_repeated_reports_share_reads_only_during_one_validation(self):
        self.complete(self.first, self.update)
        self.complete(self.first, self.last)
        graph, _ = capture(self.case)

        with patch("document.analysis.travel.run_parser", wraps=run_parser) as parse:
            validate_files(graph, self.open_file)
            self.assertEqual(parse.call_count, 3)
            validate_files(graph, self.open_file)
            self.assertEqual(parse.call_count, 6)

    def test_unavailable_original_keeps_withheld_history(self):
        run = self.complete(self.first, self.last)
        DocumentEvidence.objects.filter(pk=self.first.pk).delete()
        graph, _ = capture(self.case)
        self.assertIn(
            {"model": "document.documentevidence", "id": str(self.first.pk)},
            graph["unavailable"],
        )
        validate_files(graph, self.open_file)
        self.assertEqual(len(graph["records"]["core.analysisresult"]), 1)
        detail, download = self.urls(run)
        self.assertNotContains(self.client.get(detail), TRAVELER)
        self.assertEqual(self.client.get(download).status_code, 404)

    def test_transfer_retains_local_report_without_publication_as_findings(self):
        saved = self.complete(self.first, self.update).result
        self.assertFalse(AnalysisReportIndex.objects.filter(result=saved).exists())
        graph, files = capture(self.case)
        self.case.delete()
        restored = insert(
            graph,
            self.users["outsider"],
            "Imported",
            {row["id"]: row["key"] for row in files},
        )
        report = AnalysisResult.objects.get(case=restored, pk=saved.pk)
        self.assertEqual(report.data, saved.data)
        self.assertFalse(AnalysisReportIndex.objects.filter(result=report).exists())
        self.assertFalse(report.findings.exists())
