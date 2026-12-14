"""Synthetic date readings with independent expected calendar and UTC values."""

from datetime import UTC, datetime
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import TestCase
from django.urls import reverse

from cases.models import CaseMembership
from cases.transfer_graph import capture
from cases.transfer_large_records import DiskRecords
from cases.transfer_publication import insert
from cases.transfer_records import GraphError
from cases.transfer_validation import validate
from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.evidence.deletion import execute_deletion, plan_deletion
from core.evidence.retention import set_evidence_archive
from core.models import AnalysisResult, AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from document.tests.test_analysis import pdf_bytes
from phone.models import CommunicationContext, TextMessageEvidence
from text.models import EventDateReview, TextEvidence

EMAIL = (
    b"From: dispatch@example.test\r\n"
    b"Date: Mon, 08 Jun 2026 23:45:00 -0400\r\n"
    b"Subject: Collection\r\n\r\n"
    b"Collect the parcel next Tuesday.\r\n"
)


def extract(case, kind, item):
    choice = {"kind": kind, "id": item.pk}
    if kind == "document":
        run, _ = start_run(case.owner, case.pk, "native_text", [choice])
        process_run(run.pk)
        choice["result_id"] = str(run.result.pk)
    run, _ = start_run(case.owner, case.pk, "entities", [choice])
    process_run(run.pk)
    return run.result.findings.filter(label="Date candidate").first()


class EventDateReviewTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("owner")

    def document(self, data=EMAIL, filename="pickup.eml"):
        return DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Pickup email",
            file=SimpleUploadedFile(filename, data),
            collected_at=datetime(2027, 1, 1, tzinfo=UTC),
        )

    def message(self, text, at=None):
        return TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Dispatch",
            sender=self.person,
            recipient=self.person,
            body=text,
            occurred_at=at,
        )

    def reference_url(self, finding, **query):
        return reverse(
            "core:evidence:date_review", args=(self.case.pk, finding.pk), query=query
        )

    def submit(self, url, choice, *, page=None, status=302):
        page = page or self.client.get(url)
        response = self.client.post(
            url, {"revision": page.context["revision"], "decision": choice}
        )
        self.assertEqual(response.status_code, status)
        return response

    def assert_invalid_review(self, graph, record, **changes):
        with self.subTest(changes=changes), patch.dict(record, changes):
            with self.assertRaisesMessage(GraphError, "Invalid event date review"):
                validate(graph)

    def test_email_date_preserves_sender_day_correction_and_review_history(self):
        mail = self.document()
        claim = extract(self.case, "document", mail)
        correction = self.message(
            "Correction: the pickup is 2026-06-17.",
            datetime(2026, 6, 10, 12, tzinfo=UTC),
        )
        other = extract(self.case, "text-message", correction)
        page = self.client.get(
            self.url("chronology"), {"view": "references", "type": "document"}
        )
        self.assertContains(page, "Review possible dates")
        url = self.reference_url(claim, correction=other.pk, timezone="America/Toronto")
        self.login("editor")
        page = self.client.get(url)
        self.assertContains(page, "Correction: the pickup is 2026-06-17")
        self.assertContains(page, "2026-06-08T23:45:00-04:00")
        self.assertContains(page, "next Tuesday")
        self.assertContains(page, "2026-06-09 · Day only")
        self.assertContains(page, "2026-06-16 · Day only")
        self.assertNotContains(page, "2026-06-09T00:00")
        selected = self.submit(url, "2", page=page)
        decision = EventDateReview.objects.get()
        self.assertEqual(decision.reviewed_by, self.users["editor"])
        self.assertEqual(decision.result_id, claim.result_id)
        self.assertEqual(decision.reference_result_id, other.result_id)
        snapshot = decision.snapshot
        self.assertEqual(snapshot["timezone"], "America/Toronto")
        self.assertEqual(snapshot["claim"]["source_sha256"], mail.sha256)
        self.assertEqual(snapshot["correction"]["source_sha256"], correction.sha256)
        self.assertEqual(
            snapshot["claim"]["anchor"],
            claim.result.data["items"][claim.item_index]["anchors"][0],
        )
        self.assertEqual(
            snapshot["clock"]["anchor"]["derived_result_id"],
            claim.result.run.inputs[0]["result_id"],
        )
        self.assertEqual(
            [c["date"] for c in snapshot["candidates"]],
            ["2026-06-09", "2026-06-16", "2026-06-17"],
        )
        self.assertTrue(
            all(row["precision"] == "day" for row in snapshot["candidates"])
        )
        self.assertEqual(
            snapshot["correction_clock"]["local"], "2026-06-10T08:00:00-04:00"
        )
        self.assertEqual(
            snapshot["candidates"][decision.selected]["basis"], "Dated correction"
        )
        extracted = AnalysisResult.objects.get(
            pk=claim.result.run.inputs[0]["result_id"]
        )
        mail_text = extracted.data["items"][0]["text"]
        for key, text in (
            ("claim", mail_text),
            ("clock", mail_text),
            ("correction", correction.body),
        ):
            anchor = snapshot[key]["anchor"]
            self.assertEqual(
                snapshot[key]["quote"], text[anchor["start"] : anchor["end"]]
            )
        self.submit(url, "0", page=page, status=409)
        self.login("owner")
        self.submit(selected.url, "1")
        self.submit(selected.url, "clear")
        self.login("viewer")
        viewer = self.client.get(selected.url)
        self.assertContains(viewer, "Date cleared")
        self.assertContains(viewer, "Earlier decisions (2)")
        self.assertContains(viewer, "editor")
        self.assertNotContains(viewer, "Save decision")
        self.assertNotContains(viewer, 'type="radio"')
        self.assertEqual(self.client.post(url, {}).status_code, 403)
        self.assertEqual(
            list(EventDateReview.objects.values_list("selected", flat=True)),
            [None, 1, 2],
        )
        correction.refresh_from_db()
        self.assertEqual(correction.body, "Correction: the pickup is 2026-06-17.")
        self.assertEqual(correction.occurred_at, datetime(2026, 6, 10, 12, tzinfo=UTC))
        self.assertEqual(mail.file.read(), EMAIL)
        rows = self.client.get(self.url("chronology")).context["rows"]
        self.assertEqual([row["event_at"] for row in rows], [correction.occurred_at])

    def test_unanchored_and_date_only_inputs_do_not_acquire_a_time(self):
        for data, name in (
            (b"Collect the parcel next Tuesday.", "attachment.txt"),
            (
                b"Subject: Missing Date\r\n\r\n"
                b"Date: Mon, 08 Jun 2026 12:00:00 +0000\r\nnext Tuesday.",
                "no-date.eml",
            ),
            (EMAIL.replace(b"-0400", b"-0000"), "unknown-offset.eml"),
        ):
            with self.subTest(name=name):
                doc = self.document(data, name)
                url = self.reference_url(extract(self.case, "document", doc))
                page = self.client.get(url)
                self.assertContains(page, "No source clock")
                self.assertNotContains(page, "Save decision")
                self.assertEqual(page.context["proposal"]["candidates"], [])
                self.submit(url, "0", page=page, status=400)
        raw = "2026-06-08"
        doc = self.document(raw.encode(), "export.csv")
        message = self.message("Meet next Tuesday.", datetime(2026, 6, 8, tzinfo=UTC))
        CommunicationContext.objects.create(
            case=self.case,
            message=message,
            source_document=doc,
            source_sha256=doc.sha256,
            source_row=2,
            source_start=0,
            source_end=len(raw),
            parser_version="imessage-csv-v1",
            timezone="UTC",
            raw_sender="Dispatch",
            raw_timestamp=raw,
        )
        url = self.reference_url(extract(self.case, "text-message", message))
        self.assertContains(self.client.get(url), "No source clock")
        self.assertFalse(EventDateReview.objects.exists())

    def test_changed_header_or_superseded_extraction_closes_the_exact_review(self):
        mail = self.document()
        claim = extract(self.case, "document", mail)
        url = self.reference_url(claim)
        self.submit(url, "1")
        original = AnalysisResult.objects.get(
            pk=claim.result.run.inputs[0]["result_id"]
        )
        item = original.data["items"][0]
        altered = item["text"].replace("08 Jun", "10 Jun")
        AnalysisResult.objects.filter(pk=original.pk).update(
            data={"items": [item | {"text": altered}]}
        )
        self.assertEqual(self.client.get(url).status_code, 404)
        refs = self.url("chronology") + "?view=references"
        self.assertContains(self.client.get(refs), "Source unavailable")
        AnalysisResult.objects.filter(pk=original.pk).update(data=original.data)
        self.assertContains(self.client.get(url), "Accepted · 2026-06-16")
        later = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.users["owner"],
            operation="native_text",
            method_version=original.run.method_version,
            inputs=original.run.inputs,
            parameters=original.run.parameters,
            status="empty",
        )
        AnalysisResult.objects.create(case=self.case, run=later, data={"items": []})
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertNotContains(self.client.get(refs), "Review possible dates")
        graph, _ = capture(self.case)
        snapshot = graph["records"]["text.eventdatereview"][0]["snapshot"]
        clock = snapshot["clock"]
        self.assert_invalid_review(
            graph, clock, quote=clock["quote"].replace("08 Jun", "10 Jun")
        )
        for key in ("claim", "clock"):
            anchor = snapshot[key]["anchor"]
            self.assert_invalid_review(
                graph, anchor, derived_result_id=str(later.result.pk)
            )
            self.assert_invalid_review(graph, anchor, extraction_ranges=[])

    def test_corrections_page_excludes_invalid_dates_and_labels_partial_coverage(self):
        message = self.message(
            "Meet next Tuesday.", datetime(2026, 6, 8, 12, tzinfo=UTC)
        )
        claim = extract(self.case, "text-message", message)
        note = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Calendar amendments",
            body="Correction: 2026-02-30. No connection to 2026-02-10.\n"
            + "Correction: 2026-06-17.\n" * 2001,
        )
        extract(self.case, "text", note)
        page = self.client.get(self.reference_url(claim, compare=1))
        self.assertEqual(page.context["page"].paginator.count, 1998)
        self.assertEqual(len(page.context["options"]), 10)
        self.assertNotContains(page, "2026-02-30")
        correction = page.context["options"][0]["finding"]
        url = self.reference_url(claim, correction=correction.pk)
        self.assertContains(self.client.get(url), "Partial coverage")

    def test_correction_marker_must_be_on_the_date_line(self):
        _, _, claim, split_line = self.pair("Correction:\n2026-06-17.")
        split_page = self.document(pdf_bytes("Correction:", "2026-06-17."), "split.pdf")
        for finding in (split_line, extract(self.case, "document", split_page)):
            with self.subTest(finding=finding.pk):
                item = finding.result.data["items"][finding.item_index]
                self.assertEqual(item["text"], "2026-06-17")
                self.assertNotIn("dated_correction", item["values"])
                url = self.reference_url(claim, correction=finding.pk)
                self.assertEqual(self.client.get(url).status_code, 404)

        wording = "Correction: 2026-06-17 at 13:30"
        same_line = self.document(pdf_bytes("Pickup", wording), "same-line.pdf")
        correction = extract(self.case, "document", same_line)
        self.submit(self.reference_url(claim, correction=correction.pk), "2")
        with DiskRecords.open(1024**2) as records:
            graph, _ = capture(self.case, records=records)
            label = "text.eventdatereview"
            review = next(iter(records[label]))
            citation = review["snapshot"]["correction"]
            self.assertEqual(citation["quote"], wording)
            citation["quote"] = wording.replace("13:30", "14:30")
            records.replace(label, review)
            with self.assertRaisesMessage(GraphError, "Invalid event date review"):
                validate(graph)

    def test_ambiguous_and_missing_local_minutes_keep_precision(self):
        for at, expected in (
            (
                datetime(2026, 10, 30, 12, tzinfo=UTC),
                [
                    "2026-11-01T05:30+00:00",
                    "2026-11-01T06:30+00:00",
                    "2026-11-08T06:30+00:00",
                ],
            ),
            (datetime(2026, 3, 6, 12, tzinfo=UTC), [None, "2026-03-15T06:30+00:00"]),
        ):
            clock = "01:30" if at.month == 10 else "02:30"
            message = self.message(f"Meet next Sunday at {clock}.", at)
            finding = extract(self.case, "text-message", message)
            url = self.reference_url(finding, timezone="America/Toronto")
            page = self.client.get(url)
            candidates = page.context["proposal"]["candidates"]
            self.assertEqual([c.get("utc") for c in candidates], expected)
            self.assertEqual(
                [c["precision"] for c in candidates],
                ["minute" if moment else "day" for moment in expected],
            )
            if at.month == 10:
                self.assertContains(page, "Repeated local time", count=2)
                self.assertEqual(
                    [c["local"] for c in candidates[:2]],
                    ["2026-11-01T01:30-04:00", "2026-11-01T01:30-05:00"],
                )
                self.submit(
                    self.reference_url(finding, timezone="UTC"),
                    "1",
                    page=page,
                    status=409,
                )
                self.submit(url, "1", page=page)
                self.assertContains(
                    self.client.get(self.reference_url(finding)),
                    "Accepted · 2026-11-01 01:30-05:00",
                )
            else:
                self.assertEqual(candidates[0]["date"], "2026-03-08")
                self.assertContains(page, "02:30 does not occur here")

    def pair(self, body="Correction: 2026-06-17."):
        message = self.message(
            "Meet next Tuesday.", datetime(2026, 6, 8, 12, tzinfo=UTC)
        )
        note = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Revised pickup",
            body=body,
        )
        claim = extract(self.case, "text-message", message)
        correction = extract(self.case, "text", note)
        return message, note, claim, correction

    def test_archive_revocation_foreign_case_and_changed_versions_withhold_decision(
        self,
    ):
        message, note, claim, correction = self.pair()
        url = self.reference_url(claim, correction=correction.pk)
        self.submit(url, "2")
        base = self.reference_url(claim)
        self.assertContains(self.client.get(base), "Accepted · 2026-06-17")
        editor = self.users["editor"]
        CaseMembership.objects.create(case=self.other_case, user=editor, role="editor")
        foreign = TextEvidence.objects.create(
            case=self.other_case,
            uploaded_by=editor,
            title="Private",
            body="Correction: 2026-06-18.",
        )
        foreign_ref = extract(self.other_case, "text", foreign)
        self.login("editor")
        self.assertEqual(
            self.client.get(
                self.reference_url(claim, correction=foreign_ref.pk)
            ).status_code,
            404,
        )
        set_evidence_archive(editor, self.case.pk, "text", note.pk, archived=True)
        page = self.client.get(base)
        self.assertNotContains(page, "2026-06-17")
        self.assertContains(page, "unavailable or changed")
        self.assertEqual(self.client.post(url, {}).status_code, 404)
        set_evidence_archive(editor, self.case.pk, "text", note.pk, archived=False)
        self.assertContains(self.client.get(base), "Accepted · 2026-06-17")
        TextEvidence.objects.filter(pk=note.pk).update(body="Correction: 2026-06-18.")
        self.assertNotContains(self.client.get(base), "2026-06-17")
        TextEvidence.objects.filter(pk=note.pk).update(body=note.body, sha256="f" * 64)
        self.assertNotContains(self.client.get(base), "2026-06-17")
        CaseMembership.objects.filter(case=self.case, user=editor).delete()
        self.assertEqual(self.client.get(base).status_code, 404)
        self.assertEqual(self.client.post(base, {}).status_code, 404)
        self.login("owner")
        self.assertEqual(self.client.get(base).status_code, 200)
        TextMessageEvidence.objects.filter(pk=message.pk).update(occurred_at=None)
        self.assertEqual(self.client.get(base).status_code, 404)

    def test_correction_links_return_to_distinct_decisions_on_the_same_history_page(
        self,
    ):
        _, _, claim, correction = self.pair()
        self.submit(self.reference_url(claim, correction=correction.pk), "2")
        decision = EventDateReview.objects.get()
        for _ in range(11):
            EventDateReview.objects.create(
                case=self.case,
                result=claim.result,
                item_index=claim.item_index,
                reference_result=correction.result,
                reference_index=correction.item_index,
                snapshot=decision.snapshot,
                selected=2,
                current=False,
                reviewed_by=self.case.owner,
            )
        url = self.reference_url(claim, correction="", type="text-message", reviews=2)
        page = self.client.get(url)
        self.assertEqual(len(page.context["earlier"]), 1)
        for row in (page.context["saved"], *page.context["earlier"]):
            target = f"review-{row['review'].pk}"
            self.assertContains(page, f'id="{target}"', count=1)
            finding = self.client.get(row["correction_url"])
            self.assertEqual(finding.context["citation_back_url"], f"{url}#{target}")

    def test_one_result_is_loaded_once_but_both_occurrences_are_checked(self):
        _, _, claim, _ = self.pair()
        self.submit(self.reference_url(claim), "0")
        review = EventDateReview.objects.get()
        with self.assertNumQueries(2):  # Result and its run.
            review.clean()
        review.reference_index = len(review.result.data["items"])
        with self.assertRaises(ValidationError):
            review.clean()

    def test_malformed_review_timezone_is_withheld_and_rejected_on_transfer(self):
        _, _, claim, _ = self.pair()
        url = self.reference_url(claim)
        self.submit(url, "0")
        graph, _ = capture(self.case)
        snapshot = graph["records"]["text.eventdatereview"][0]["snapshot"]
        snapshot["timezone"] = ["UTC"]
        with self.assertRaisesMessage(GraphError, "Invalid event date review"):
            validate(graph)
        EventDateReview.objects.update(snapshot=snapshot)
        self.assertContains(self.client.get(url), "unavailable or changed")

    def test_transfer_and_deleting_correction_never_revive_an_earlier_choice(self):
        _, note, claim, correction = self.pair()
        self.submit(self.reference_url(claim), "0")
        self.submit(self.reference_url(claim, correction=correction.pk), "2")
        graph, _ = capture(self.case)
        validate(graph)
        self.case.delete()
        with transaction.atomic():
            self.case = insert(graph, self.users["owner"], "Restored", {})
        self.assertContains(
            self.client.get(self.reference_url(claim)), "Accepted · 2026-06-17"
        )
        current = EventDateReview.objects.get(current=True)
        plan = plan_deletion(TextEvidence.objects.get(pk=note.pk), "text")
        self.assertFalse(plan.blocker)
        self.assertIn(str(current.pk), [row["id"] for row in plan.entries])
        actor = self.users["owner"]
        actor.is_superuser = True
        execute_deletion(plan, actor)
        self.assertFalse(EventDateReview.objects.get().current)
        self.assertNotContains(self.client.get(self.reference_url(claim)), "Accepted ·")

    def test_transfer_rejects_detached_or_retargeted_date_reviews(self):
        message, note, claim, correction = self.pair("Correction: 2026-06-17.\n" * 2)
        repeated = correction.result.findings.exclude(pk=correction.pk).get()
        other = extract(self.case, "text-message", self.message(note.body))
        self.submit(self.reference_url(claim, correction=correction.pk), "2")
        set_evidence_archive(
            self.case.owner, self.case.pk, "text", note.pk, archived=True
        )
        graph, _ = capture(self.case)
        review = graph["records"]["text.eventdatereview"][0]
        snapshot = review["snapshot"]
        with self.assertNumQueries(0):
            validate(graph)
        for target in (claim, other, repeated):
            self.assert_invalid_review(
                graph,
                review,
                reference_result_id=str(target.result_id),
                reference_index=target.item_index,
            )
        original, comparison = snapshot["claim"], snapshot["correction"]
        self.assert_invalid_review(graph, snapshot, correction=None)
        self.assert_invalid_review(graph, original, source_sha256=note.sha256)
        self.assert_invalid_review(graph, comparison, text_sha256=message.sha256)
        self.assert_invalid_review(
            graph, original["anchor"], source_id=comparison["anchor"]["source_id"]
        )
        self.assert_invalid_review(graph, comparison, quote="Correction: 2026-06-18")
        self.assert_invalid_review(graph, comparison, quote="Collection: 2026-06-17")
        self.assert_invalid_review(graph, original, date_text="next Friday")
        self.assert_invalid_review(graph, comparison["anchor"], start=1)

        # Retained history can explicitly declare an original unavailable.
        del graph["records"]["text.textevidence"]
        graph["summary"]["records"] -= 1
        graph["summary"]["archived_evidence"] -= 1
        graph["unavailable"].append({"model": "text.textevidence", "id": str(note.pk)})
        with self.assertNumQueries(0):
            validate(graph)

    def test_transfer_rejects_a_correction_clock_without_its_source(self):
        _, _, claim, _ = self.pair()
        correction = extract(
            self.case,
            "document",
            self.document(EMAIL.replace(b"next Tuesday", b"Correction: 2026-06-17")),
        )
        self.submit(self.reference_url(claim, correction=correction.pk), "2")
        self.submit(self.reference_url(claim, correction="", timezone="UTC"), "0")
        graph, _ = capture(self.case)
        reviews = graph["records"]["text.eventdatereview"]
        earlier = next(row["snapshot"] for row in reviews if not row["current"])
        current = next(row["snapshot"] for row in reviews if row["current"])
        clock = earlier["correction_clock"]
        self.assert_invalid_review(
            graph, clock["anchor"], source_id=current["claim"]["anchor"]["source_id"]
        )
        self.assert_invalid_review(graph, current, correction_clock=clock)
