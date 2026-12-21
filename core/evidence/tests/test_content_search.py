"""Local collection discovery preserves exact call anchors and escaped excerpts."""

from django.core.files.base import ContentFile
from django.test import TestCase

from core.analysis.catalogue import project_result
from core.analysis.source_selection import snapshot_sources
from core.case_search.tests.fixtures import indexed
from core.models import AnalysisResult, AnalysisReview, AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from phone.models import CallEvidenceAttachment, PhoneCallEvidence, TextMessageEvidence
from text.models import TextEvidence


class RetainedContentSearchTests(EvidenceViewTestMixin, TestCase):
    def test_collection_marks_the_original_unicode_span_and_both_cut_edges(self):
        source = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Quay log",
            body="a" * 120 + "Straße" + "b" * 230,
        )
        self.login("viewer")
        page = self.client.get(self.url("list"), {"q": "STRASSE"})
        self.assertContains(
            page, "…" + "a" * 80 + "<mark>Straße</mark>" + "b" * 154 + "…"
        )
        self.assertContains(page, "Original evidence")
        self.assertNotContains(page, "Text · Quay log")
        (row,) = page.context["rows"]
        self.assertEqual(row["id"], source.pk)
        self.assertTrue(
            row["content_match"]["url"].endswith("?passage=120-126#cited-passage")
        )

    def test_finding_excerpt_keeps_ai_origin_and_one_finding_label(self):
        source = self.text()
        inputs = snapshot_sources(self.case, [{"kind": "text", "id": source.pk}])
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.case.owner,
            operation="content_events",
            method_version="1",
            status="complete",
            inputs=inputs,
        )
        item = {
            "label": "correction",
            "text": "Check the release form.",
            "source_ids": [inputs[0]["id"]],
            "anchors": [{"source_id": inputs[0]["id"], "start": 0, "end": 8}],
            "values": {"status": "supported"},
        }
        result = AnalysisResult.objects.create(
            case=self.case, run=run, data={"items": [item]}
        )
        project_result(result)
        self.login("viewer")
        page = self.client.get(self.url("list"), {"q": "release"})
        self.assertContains(page, "Unreviewed AI hypothesis", count=1)
        self.assertContains(page, "correction", count=1)
        self.assertContains(page, "Check the <mark>release</mark> form.")
        self.assertNotContains(page, "Detail · status")
        self.assertContains(
            self.client.get(self.url("list"), {"q": "supported"}),
            "Detail · status: <mark>supported</mark>",
        )
        AnalysisReview.objects.create(
            case=self.case,
            result=result,
            reviewed_by=self.case.owner,
            decision="rejected",
            item_index=0,
        )
        reviewed = self.client.get(self.url("list"), {"q": "release"})
        self.assertContains(reviewed, "AI suggestion · Rejected", count=1)
        self.assertNotContains(reviewed, "Unreviewed AI hypothesis")
        title = self.client.get(self.url("list"), {"q": "correction"})
        self.assertContains(title, "AI suggestion · Rejected", count=1)
        self.assertContains(title, "Finding: <mark>correction</mark>")
        self.assertNotContains(title, "Detail · status")
        self.assertNotContains(title, "Check the release form.")

    def test_short_message_body_match_highlights_the_heading_once(self):
        TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Shift log",
            sender=self.person,
            recipient=self.person,
            body="Pickup at nine",
        )
        self.login("viewer")
        page = self.client.get(self.url("list"), {"q": "pickup"})
        self.assertContains(page, "<mark>Pickup</mark> at nine", count=1)
        self.assertContains(page, "Original evidence · Text message · Shift log")

    def test_file_detail_omits_only_a_filename_identical_to_the_title(self):
        name = "Dispatch-" * 12 + "signed.pdf"
        record = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title=name,
            file=ContentFile(b"test", name=name),
        )
        self.login("viewer")
        listing = self.client.get(self.url("list"))
        self.assertContains(listing, name, count=1)
        self.assertContains(listing, "Original file")
        DocumentEvidence.objects.filter(pk=record.pk).update(title="Dispatch")
        self.assertContains(self.client.get(self.url("list")), name, count=1)

    def test_call_and_text_matches_are_current_inspectable_passages_for_all_roles(self):
        original = self.text()
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Dock call",
            sender=self.person,
            recipient=self.person,
        )
        addition = CallEvidenceAttachment.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            phone_call=call,
            transcript="Recorded café <script>unsafe</script>",
        )
        sources = [
            ("original", "text", original.pk),
            ("attachment", "phone-call", addition.pk),
        ]
        with indexed(self.case, sources):
            for role in ("owner", "editor", "viewer"):
                self.login(role)
                response = self.client.get(self.url("list"), {"q": "café"})
                rows = {r["id"]: r for r in response.context["rows"]}
                self.assertEqual(set(rows), {call.pk, original.pk})
                self.assertTrue(
                    rows[call.pk]["content_match"]["url"].endswith(
                        f"#attachment-{addition.pk}"
                    )
                )
                self.assertContains(response, "&lt;script&gt;unsafe&lt;/script&gt;")
                self.assertContains(
                    response, "Recorded <mark>café</mark> &lt;script&gt;"
                )
                self.assertIn("no-store", response["Cache-Control"])

    def test_disabled_case_keeps_structural_and_local_content_filters(self):
        self.case.external_ai_enabled = False
        self.case.save(update_fields=["external_ai_enabled"])
        item = self.text()
        self.login("viewer")
        response = self.client.get(
            self.url("list"), {"q": "Unmatched keyword", "type": "text"}
        )
        self.assertFalse(response.context["rows"])
        self.assertContains(response, 'id="evidence-query"')
        self.assertContains(response, 'id="case-search-query"')
        self.assertContains(response, 'href="?type=text"')
        self.assertFalse(response.context["search_notice"])
        response = self.client.get(self.url("list"), {"q": "AFÉ", "type": "text"})
        self.assertEqual([row["id"] for row in response.context["rows"]], [item.pk])
