"""Exact extraction versions, source ranges, review indices and native links."""

import re
from html import unescape
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import UUID, uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.html import escape

from core.analysis.catalogue import project_result
from core.analysis.services import start_run
from core.analysis.source_resolution import resolve_inputs
from core.analysis.source_selection import snapshot_sources
from core.analysis.sources import output, source_id
from core.analysis.tests.test_gateway import CONFIG, TRANSCRIPTION_CONFIG
from core.analysis.tests.testing import external_grant_kwargs, wav_bytes
from core.analysis.tests.testing import preview_image_bytes as image_bytes
from core.analysis.worker import process_run
from core.models import AnalysisResult, AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from document.tests.test_analysis import pdf_bytes
from image.models import ImageEvidence
from people.models import Person
from phone.models import (
    CallEvidenceAttachment,
    CommunicationContext,
    PhoneCallEvidence,
    TextMessageEvidence,
)
from text.models import TextEvidence


class AnalysisNavigationTests(EvidenceViewTestMixin, TestCase):
    def test_opened_source_waits_for_an_explicit_sample_assignment(self):
        self.login("editor")
        selected, first, second = [f"text:{self.text().pk}" for _ in range(3)]
        chooser = reverse(
            "core:analysis:create",
            args=[self.case.pk],
            query={"operation": "style_change", "source": selected},
        )
        self.assertContains(self.client.get(chooser), "Choose a writing sample")
        payload = {
            "operation": "style_change",
            "submission_id": uuid4(),
            "sample_topic": "Unfinished analysis",
            f"assign:{selected}": "unassigned",
            f"assign:{first}": "group_a",
            f"assign:{second}": "group_b",
        }
        browsed = self.client.post(chooser, payload | {"browse_sources": "clear"})
        self.assertContains(browsed, "Choose a writing sample")
        draft = browsed.context["form"]
        self.assertFalse(draft.is_bound)
        self.assertFalse(draft.errors)
        self.assertEqual(draft["sample_topic"].value(), payload["sample_topic"])
        self.assertEqual(draft["submission_id"].value(), str(payload["submission_id"]))
        self.assertEqual(draft["group_a"].value(), [first])
        self.assertEqual(draft["group_b"].value(), [second])
        self.assertContains(
            self.client.post(chooser, payload), "Assign every selected source"
        )
        self.assertFalse(AnalysisRun.objects.filter(operation="style_change").exists())

    def test_stale_cursor_and_archived_selection_require_explicit_removal(self):
        note = self.text()
        lost = self.text()
        self.login("editor")
        self.client.post(self.url("archive", lost), {"action": "archive"})
        chooser = reverse("core:analysis:create", args=[self.case.pk])
        payload = {
            "operation": "entities",
            "browse_sources": "next",
            "sources": [f"text:{note.pk}", f"text:{lost.pk}"],
            "source_after": f"text:{uuid4()}",
            "submission_id": uuid4(),
        }
        response = self.client.post(
            chooser, payload, headers={"X-Pandect-Analysis-Browse": "1"}
        )
        self.assertContains(response, "The source list changed.")
        self.assertContains(response, "Remove unavailable source")
        self.assertTrue(response.context["has_blocked_selection"])
        self.assertEqual(
            response.context["form"].unavailable_sources, [f"text:{lost.pk}"]
        )
        submitted = self.client.post(chooser, payload | {"browse_sources": ""})
        self.assertIn("sources", submitted.context["form"].errors)
        self.assertFalse(AnalysisRun.objects.filter(operation="entities").exists())
        removed = self.client.post(
            chooser, payload | {"remove_source": f"text:{lost.pk}"}
        )
        self.assertFalse(removed.context["has_blocked_selection"])
        self.assertEqual(
            removed.context["form"]["sources"].value(), [f"text:{note.pk}"]
        )

    def test_offline_evidence_search_distinguishes_no_matches_from_unavailable(self):
        self.login("editor")
        chooser = reverse("core:analysis:create", args=[self.case.pk])
        response = self.client.get(
            chooser, {"operation": "entities", "q": "search offline"}
        )
        self.assertFalse(response.context["search_notice"])
        self.assertContains(response, "No eligible sources found for")
        self.assertContains(response, "Browse all sources")

    def test_claim_selection_recovers_when_the_saved_page_vanishes(self):
        source = self.text()
        self.login("editor")
        chooser = reverse("core:analysis:create", args=[self.case.pk])
        cursor = f"text:{uuid4()}"
        response = self.client.post(
            chooser,
            {
                "operation": "claim_comparison",
                "browse_sources": "review",
                "q": source.title,
                "sources": [f"text:{source.pk}"],
                "sources_page": "2",
                "sources_cursor": cursor,
            },
        )
        self.assertEqual(response.context["query"], source.title)
        form = response.context["form"]
        self.assertEqual(form.source_page.number, 1)
        self.assertEqual(form["sources"].value(), [f"text:{source.pk}"])
        self.assertContains(
            response, "The source list changed. Showing the first page."
        )

    def test_reader_analysis_returns_to_its_collection_after_source_search_and_errors(
        self,
    ):
        note = self.text()
        self.login("editor")
        filters = {"q": "Interview & café", "type": "text", "state": "all", "page": "2"}
        reader = reverse(
            "core:evidence:detail", args=[self.case.pk, "text", note.pk], query=filters
        )
        chooser = reverse("core:analysis:create", args=[self.case.pk])
        origin = {"return_collection": urlencode(filters)}
        chooser_url = chooser + f"?source=text:{note.pk}&{urlencode(origin)}"
        response = self.client.get(reader)
        self.assertContains(
            response,
            f'data-collection-context="return_collection" href="{escape(chooser_url)}"',
        )
        direct_url = reverse(
            "core:analysis:external_evidence",
            args=[self.case.pk, "text", note.pk],
            query={"operation": "text_topics"} | origin,
        )
        self.assertContains(response, f'href="{escape(direct_url)}"')
        self.assertEqual(self.client.get(direct_url).context["evidence_url"], reader)

        response = self.client.get(chooser_url)
        method_query = {"operation": "entities", "source": f"text:{note.pk}"} | origin
        self.assertContains(response, f'href="?{escape(urlencode(method_query))}"')
        method_url = chooser + "?" + urlencode(method_query)
        response = self.client.get(method_url)
        self.assertEqual(response.context["evidence_url"], reader)
        self.assertContains(response, f'href="{escape(reader)}">Cancel</a>')
        self.assertContains(
            response,
            f'href="{escape(response.context["chooser_url"])}">Change analysis</a>',
        )
        self.assertEqual(
            self.client.get(response.context["chooser_url"]).context["evidence_url"],
            reader,
        )

        payload = {"operation": "entities", "submission_id": str(uuid4())}
        response = self.client.post(
            method_url,
            payload
            | {
                "browse_sources": "search",
                "sources": [f"text:{note.pk}"],
                "q": "Picker text",
            },
        )
        self.assertEqual(response.context["query"], "Picker text")
        self.assertEqual(response.context["evidence_url"], reader)
        response = self.client.post(method_url, payload)
        self.assertIn("sources", response.context["form"].errors)
        self.assertContains(response, f'href="{escape(reader)}">Cancel</a>')

        result = self.client.post(
            method_url, payload | {"sources": [f"text:{note.pk}"]}, follow=True
        )
        run = AnalysisRun.objects.get(case=self.case, operation="entities")
        self.assertEqual(
            result.redirect_chain[0][0].split("?")[0], self.detail_url(run)
        )
        self.assertEqual(
            result.context["back_to_analysis"], reader + "#evidence-reader"
        )
        self.assertContains(
            result, f'href="{escape(reader)}#evidence-reader">Back to evidence</a>'
        )
        self.assertContains(self.client.get(reader), 'id="evidence-reader"')

    def test_missing_recording_recovery_retains_reader_filters(self):
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Call without recording",
            sender=self.person,
            recipient=self.person,
        )
        self.login("editor")
        filters = {"q": "Call without recording", "type": "phone-call", "state": "all"}
        picker = self.client.get(
            reverse("core:analysis:create", args=[self.case.pk]),
            {
                "source": f"phone-call:{call.pk}",
                "operation": "audio_metadata",
                "return_collection": urlencode(filters),
            },
        )
        add_recording = self.url("add_attachment", call, kind="phone-call")
        recording_url = add_recording + "?" + urlencode(filters)
        self.assertContains(
            picker, f'href="{escape(recording_url)}">Add a recording</a>'
        )
        reader_url = (
            self.url("detail", call, kind="phone-call") + "?" + urlencode(filters)
        )
        self.assertContains(
            self.client.get(recording_url), f'href="{escape(reader_url)}">Cancel</a>'
        )

    def test_reader_analysis_ignores_navigation_outside_the_collection_allowlist(self):
        note = self.text()
        self.login("editor")
        chooser = reverse("core:analysis:create", args=[self.case.pk])
        response = self.client.get(
            chooser,
            {
                "source": f"text:{note.pk}",
                "return_collection": urlencode(
                    {
                        "q": "Interview",
                        "next": "https://example.test/",
                        "evidence": uuid4(),
                    }
                ),
            },
        )
        self.assertEqual(
            response.context["evidence_url"], self.url("detail", note) + "?q=Interview"
        )
        self.assertNotContains(response, "example.test%2F")

    @override_settings(PANDECT_AI_GATEWAY=CONFIG)
    def test_reader_started_batch_keeps_return_through_filters_and_check_detail(self):
        note = self.text()
        external_grant_kwargs(self.case, "text_topics")
        self.case.external_ai_enabled = True
        self.case.save(update_fields=["external_ai_enabled"])
        self.login("editor")
        filters = {"q": "Interview", "type": "text", "state": "all"}
        back = self.url("detail", note) + "?" + urlencode(filters) + "#evidence-reader"
        picker = reverse(
            "core:analysis:external_evidence",
            args=[self.case.pk, "text", note.pk],
            query={"operation": "text_topics", "return_collection": urlencode(filters)},
        )
        result = self.client.post(
            picker,
            {
                "operation": "text_topics",
                "submission_id": str(uuid4()),
                "sources": [f"text:{note.pk}"],
                "route_token": self.client.get(picker).context["form"].route_token,
                "include_summary": "on",
            },
            follow=True,
        )
        batch = result.context["batch"]
        self.assertEqual(batch.runs.count(), 2)
        origin = result.wsgi_request.GET["return_evidence"]
        self.assertContains(result, f'href="{escape(back)}">Back to evidence</a>')
        self.assertContains(result, f'name="return_evidence" value="{escape(origin)}"')
        processing = reverse("core:analysis:processing", args=[self.case.pk])
        params = {"batch": batch.pk, "return_evidence": origin}
        filtered = self.client.get(processing, params | {"status": "queued"})
        self.assertContains(filtered, f'href="{escape(back)}">Back to evidence</a>')
        clear = processing + "?" + urlencode(params) + "#processing-history"
        self.assertContains(filtered, f'href="{escape(clear)}">Clear filters</a>')

        run = batch.runs.order_by("pk").first()
        filtered_query = urlencode({"status": "queued"} | params)
        check_url = self.detail_url(run) + "?" + filtered_query
        self.assertContains(filtered, f'href="{escape(check_url)}"')
        check = self.client.get(check_url)
        return_to_batch = processing + "?" + filtered_query + "#processing-history"
        self.assertContains(
            check, f'href="{escape(return_to_batch)}">Back to batch checks</a>'
        )
        self.assertContains(
            self.client.get(return_to_batch),
            f'href="{escape(back)}">Back to evidence</a>',
        )
        reader = self.client.get(back)
        self.assertEqual(reader.context["item"], note)
        self.assertEqual(reader.context["query"], filters["q"])

    def detail_url(self, run):
        return reverse(
            "core:analysis:detail", kwargs={"case_id": self.case.pk, "run_id": run.pk}
        )

    def start(
        self, operation, item, kind, *, extra=None, external=False, parameters=None
    ):
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            operation,
            [{"kind": kind, "id": str(item.pk), **(extra or {})}],
            parameters=parameters,
            **(external_grant_kwargs(self.case, operation) if external else {}),
        )
        return run

    def process(self, run):
        process_run(str(run.pk))
        run.refresh_from_db()
        self.assertEqual(run.status, "complete", run.error_code)
        return run.result

    def test_two_pdf_pages_remain_linked_to_the_exact_selected_extraction_version(self):
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Two retained pages",
            file=SimpleUploadedFile(
                "two-pages.pdf", pdf_bytes("first@example.test", "second@example.test")
            ),
        )
        first = self.start("native_text", document, "document")
        first_result = self.process(first)
        newest = self.start("native_text", document, "document")
        self.process(newest)
        choice = {
            "kind": "document",
            "id": str(document.pk),
            "result_id": str(first_result.pk),
        }
        derived = self.start(
            "entities", document, "document", extra={"result_id": str(first_result.pk)}
        )
        resolved = resolve_inputs(derived, self.case)[0]
        self.assertEqual(resolved.id, source_id(choice))
        self.assertEqual(UUID(resolved.id).version, 5)
        self.assertEqual(
            resolved.url, self.detail_url(first) + "?page=1&finding=1#finding-1"
        )
        self.assertNotIn(str(newest.pk), resolved.url)
        self.assertEqual(
            resolved.original_url, self.url("detail", document, kind="document")
        )
        start = resolved.text.index("second@example.test")
        anchor = resolved.anchor(start=start, end=start + len("second@example.test"))
        self.assertEqual(anchor["derived_result_id"], str(first_result.pk))
        self.assertEqual(
            anchor["extraction_ranges"],
            [
                {
                    "finding_index": 1,
                    "start": 0,
                    "end": len("second@example.test"),
                    "original_anchors": first_result.data["items"][1]["anchors"],
                }
            ],
        )
        self.assertEqual(
            anchor["extraction_ranges"][0]["original_anchors"][0]["page"], 2
        )
        across_pages = resolved.anchor(start=0, end=len(resolved.text))[
            "extraction_ranges"
        ]
        self.assertEqual([part["finding_index"] for part in across_pages], [0, 1])
        self.assertEqual(
            [part["original_anchors"][0]["page"] for part in across_pages], [1, 2]
        )
        self.process(derived)
        self.login("viewer")
        response = self.client.get(self.detail_url(derived), {"finding": 2})
        second_email = response.context["items"][0]
        self.assertEqual(second_email["text"], "second@example.test")
        source = second_email["sources"][0]
        self.assertEqual(
            source["url"], self.detail_url(first) + "?page=1&finding=2#finding-2"
        )
        self.assertTrue(any(value.get("page") == 2 for value in source["anchors"]))
        self.assertContains(response, "Exact selected extraction version")
        self.assertContains(response, "Page 2")
        original = self.client.get(resolved.original_url)
        self.assertEqual(original.status_code, 200)
        selected_version = self.client.get(source["url"])
        self.assertContains(selected_version, 'id="finding-2"', count=1)
        self.assertEqual(selected_version.context["items"][0]["number"], 2)
        self.assertContains(selected_version, "Page 2")

    def test_ocr_regions_survive_entity_extraction_and_point_to_the_correct_finding(
        self,
    ):
        image = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Two printed regions",
            file=SimpleUploadedFile("regions.png", image_bytes()),
        )
        # Saved version-six OCR contains word confidence and sub-image anchors.
        extraction = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.users["owner"],
            operation="ocr",
            method_version="6",
            status="partial",
            inputs=snapshot_sources(self.case, [{"kind": "image", "id": image.pk}]),
        )
        (source,) = resolve_inputs(extraction, self.case)
        from core.analysis.sources import output, source_item

        result = AnalysisResult.objects.create(
            run=extraction,
            case=self.case,
            data=output(
                "Historical lines",
                items=[
                    source_item(
                        source,
                        "Text candidate",
                        text=text,
                        anchors=[
                            source.anchor(
                                region=bbox,
                                coordinate_space="original_unoriented_pixels",
                            )
                        ],
                        values={"Minimum word confidence (0–100)": score},
                    )
                    for text, bbox, score in [
                        ("first@example.test", [0.1, 0.1, 0.7, 0.3], 95),
                        ("second@example.test", [0.1, 0.5, 0.8, 0.8], 78),
                    ]
                ],
            ),
        )
        from core.models import ExtractedPassage

        for index, item in enumerate(result.data["items"]):
            ExtractedPassage.objects.create(
                case=self.case,
                result=result,
                kind="image",
                evidence_id=image.pk,
                evidence_sha256=image.sha256,
                text=item["text"],
                item_index=index,
                anchors=item["anchors"],
            )
        derived = self.start(
            "entities", image, "image", extra={"result_id": str(result.pk)}
        )
        resolved = resolve_inputs(derived, self.case)[0]
        offset = resolved.text.index("second@example.test")
        selected = resolved.anchor(
            start=offset, end=offset + len("second@example.test")
        )["extraction_ranges"]
        self.assertEqual(selected[0]["finding_index"], 1)
        self.assertEqual(
            selected[0]["original_anchors"][0]["region"], [0.1, 0.5, 0.8, 0.8]
        )
        self.process(derived)
        self.login("viewer")
        response = self.client.get(self.detail_url(derived), {"finding": 2})
        second = response.context["items"][0]
        self.assertEqual(second["text"], "second@example.test")
        self.assertEqual(
            second["sources"][0]["url"],
            self.detail_url(extraction) + "?page=1&finding=2#finding-2",
        )
        self.assertContains(response, "Image region coordinates")
        self.assertContains(response, "[0.1, 0.5, 0.8, 0.8]")
        self.assertEqual(resolved.original_url, self.url("detail", image, kind="image"))
        ocr_view = self.client.get(second["sources"][0]["url"])
        self.assertTrue(ocr_view.context["items"][0]["low_ocr_score"])
        self.assertContains(ocr_view, "Low OCR score", count=1)
        overview = self.client.get(self.detail_url(extraction))
        self.assertEqual(
            [item["low_ocr_score"] for item in overview.context["items"]], [False, True]
        )
        self.assertContains(overview, "Low OCR score", count=1)

    @override_settings(PANDECT_AI_GATEWAY=TRANSCRIPTION_CONFIG)
    def test_call_transcript_version_preserves_recording_intervals_and_addition(self):
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Retained call",
            sender=self.person,
            recipient=self.person,
        )
        addition = CallEvidenceAttachment.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            phone_call=call,
            transcript="Separately supplied transcript",
            file=SimpleUploadedFile("call.wav", wav_bytes()),
        )
        extraction = self.start(
            "transcription",
            call,
            "phone-call",
            extra={"attachment_id": str(addition.pk)},
            parameters={"backend": "gateway"},
            external=True,
        )
        reply = {
            "text": "first@example.test second@example.test",
            "segments": [
                {"start": 0, "end": 0.5, "text": "first@example.test"},
                {"start": 0.5, "end": 1, "text": "second@example.test"},
            ],
            "transcription_info": {"language": "en"},
        }
        with patch("core.analysis.gateway.GatewayClient.request", return_value=reply):
            result = self.process(extraction)
        derived = self.start(
            "entities",
            call,
            "phone-call",
            extra={"attachment_id": str(addition.pk), "result_id": str(result.pk)},
        )
        resolved = resolve_inputs(derived, self.case)[0]
        self.assertEqual(
            resolved.original_url,
            self.url("detail", call, kind="phone-call")
            + f"?audio_attachment={addition.pk}#attachment-{addition.pk}",
        )
        self.assertNotIn("Separately supplied", resolved.text)
        offset = resolved.text.index("second@example.test")
        anchors = resolved.anchor(
            start=offset, end=offset + len("second@example.test")
        )["extraction_ranges"][0]["original_anchors"]
        self.assertEqual(
            anchors,
            [
                {
                    "source_id": extraction.inputs[0]["id"],
                    "start_seconds": 0.5,
                    "end_seconds": 1,
                }
            ],
        )
        self.process(derived)
        self.login("viewer")
        response = self.client.get(self.detail_url(derived), {"finding": 2})
        second = response.context["items"][0]
        self.assertEqual(second["text"], "second@example.test")
        self.assertEqual(
            second["sources"][0]["url"],
            self.detail_url(extraction) + "?page=1&finding=2#finding-2",
        )
        self.assertContains(response, "0.5–1.0 seconds")
        original_link = re.search(r'href="([^"]+)">Open original</a>', response.text)
        self.assertIsNotNone(original_link)
        original_url = unescape(original_link[1])
        self.assertTrue(original_url.endswith(f"#attachment-{addition.pk}"))
        self.assertIn(f"audio_transcript={result.pk}", original_url)
        self.assertIn("audio_cue=1", original_url)
        original = self.client.get(original_url)
        self.assertContains(original, "#t=0.5,1.0")
        self.assertContains(original, "Back to finding")
        account = self.client.get(reverse("account_email"), {"return_to": original_url})
        back_url = account.context["account_return"]
        self.assertNotIn("source_return", back_url)
        self.assertIn(f"audio_transcript={result.pk}", back_url)
        self.assertIn("audio_cue=1", back_url)
        self.assertContains(self.client.get(back_url), "#t=0.5,1.0")
        addition.refresh_from_db()
        self.assertEqual(addition.transcript, "Separately supplied transcript")

    def findings_fixture(self, count=60):
        note = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Review selection",
            body="A retained description of candidate topics and place matches.",
        )
        run = self.start(
            "text_topics", note, "text", parameters={"include_summary": False}
        )
        source = run.inputs[0]["id"]
        data = output(
            "Synthetic candidates for individual review",
            items=[
                {
                    "label": f"Candidate {index + 1}",
                    "text": f"Topic/place candidate {index + 1}",
                    "source_ids": [source],
                    "anchors": [
                        {"source_id": source, "start": 0, "end": len(note.body)}
                    ],
                    "values": {"Basis": "Synthetic candidate selection"},
                }
                for index in range(count)
            ],
        )
        AnalysisRun.objects.filter(pk=run.pk).update(status="complete", progress=100)
        run.refresh_from_db()
        result = AnalysisResult.objects.create(case=self.case, run=run, data=data)
        return run, result

    def test_selected_source_link_opens_its_first_finding_on_a_later_result_page(self):
        documents = [
            DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                title=title,
                file=SimpleUploadedFile("pages.pdf", content),
            )
            for title, content in (
                ("Fifty earlier pages", pdf_bytes(*(["Earlier native page"] * 50))),
                ("Selected later source", pdf_bytes("later@example.test")),
            )
        ]
        prior, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(document.pk)} for document in documents],
        )
        result = self.process(prior)
        selected = self.start(
            "entities",
            documents[1],
            "document",
            extra={"result_id": str(result.pk)},
        )
        resolved = resolve_inputs(selected, self.case)[0]
        expected = self.detail_url(prior) + "?page=2&finding=51#finding-51"
        self.assertEqual(resolved.url, expected)
        self.assertEqual(resolved.segments[0]["finding_index"], 50)
        self.process(selected)
        self.login("viewer")
        extraction = self.client.get(resolved.url)
        self.assertContains(extraction, 'id="finding-51"')
        self.assertContains(extraction, "later@example.test")
        downstream = self.client.get(self.detail_url(selected))
        self.assertEqual(downstream.context["items"][0]["sources"][0]["url"], expected)

    def test_distinct_lead_precedes_repeats_on_evidence_and_in_paginated_run(self):
        note = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Delivery contact",
            body="Write to dispatch@example.test.",
        )
        run = self.start("entities", note, "text")
        AnalysisRun.objects.filter(pk=run.pk).update(status="complete")
        source = run.inputs[0]["id"]
        incidental = {
            "label": "Repeated passage",
            "text": "Delivery contact",
            "source_ids": [source],
        }
        email = {
            "label": "Email",
            "text": "dispatch@example.test",
            "source_ids": [source],
            "anchors": [{"source_id": source, "start": 9, "end": 30}],
        }
        result = AnalysisResult.objects.create(
            case=self.case,
            run=run,
            data=output("Delivery contacts", items=[incidental] * 52 + [email]),
        )
        project_result(result)
        receipt = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Separate receipt",
            body="Receipt from dispatch@example.test.",
        )
        self.process(self.start("entities", receipt, "text"))
        self.login("viewer")
        response = self.client.get(self.detail_url(run))
        first = response.context["items"][0]
        self.assertEqual(first["index"], 52)
        self.assertTrue(first["review_reason"])
        self.assertContains(response, first["review_reason"])
        self.assertContains(response, 'id="finding-53"')
        next_page = self.client.get(self.detail_url(run), {"page": 2})
        self.assertEqual(len(next_page.context["items"]), 3)
        self.assertNotContains(next_page, 'id="finding-53"')
        exact = self.client.get(first["url"])
        self.assertEqual(exact.context["items"][0]["index"], 52)
        self.assertContains(exact, 'href="?page=1#finding-link-53"')
        reader = self.url("detail", note)
        collection = {"q": "Delivery", "type": "text", "state": "all"}
        rows = []
        for number, expected_size in ((1, 25), (2, 25), (3, 3)):
            evidence = self.client.get(reader, collection | {"findings_page": number})
            page = evidence.context["findings_page"]
            self.assertContains(evidence, "Findings (53)")
            self.assertEqual(len(page), expected_size)
            rows.extend(page)
        self.assertEqual(rows[0]["index"], 52)
        self.assertEqual(rows[0]["review_reason"], first["review_reason"])
        self.assertEqual({row["index"] for row in rows}, set(range(53)))
        detail = self.client.get(rows[-1]["url"])
        back = detail.context["back_to_analysis"]
        self.assertEqual(
            back,
            f"{reader}?q=Delivery&type=text&state=all&findings_page=3#evidence-finding-{rows[-1]['id']}",
        )
        self.assertContains(
            self.client.get(back), f'id="evidence-finding-{rows[-1]["id"]}"'
        )

    def test_findings_pagination_keeps_global_indices(self):
        run, result = self.findings_fixture()
        self.login("editor")
        first = self.client.get(self.detail_url(run))
        second = self.client.get(self.detail_url(run), {"page": 2})
        self.assertEqual(len(first.context["items"]), 50)
        self.assertEqual(len(second.context["items"]), 10)
        self.assertEqual(
            (second.context["items"][0]["number"], second.context["items"][0]["index"]),
            (51, 50),
        )
        self.assertContains(second, 'id="finding-51"')
        self.assertNotContains(second, 'id="finding-1"')
        self.assertNotContains(second, 'name="item_index"')
        result.refresh_from_db()
        self.assertEqual(result.data["items"][50]["label"], "Candidate 51")

    def test_analysis_history_filters_and_page_survive_opening_finding(self):
        run, _ = self.findings_fixture()
        AnalysisRun.objects.bulk_create(
            [
                AnalysisRun(
                    case=self.case,
                    requested_by=self.users["owner"],
                    operation=run.operation,
                    method_version=run.method_version,
                    inputs=run.inputs,
                    status=status,
                )
                for status in ["complete"] * 25 + ["failed"]
            ]
        )
        self.login("editor")
        index = reverse("core:analysis:processing", args=[self.case.pk])
        filters = {"kind": "text", "status": "complete", "page": 2}
        history = self.client.get(index, filters)
        self.assertEqual(history.context["page_obj"].paginator.count, 26)
        self.assertEqual([entry.pk for entry in history.context["page_obj"]], [run.pk])
        suffix = "?kind=text&status=complete&history_page=2"
        self.assertContains(
            history, (self.detail_url(run) + suffix).replace("&", "&amp;")
        )
        focused = self.client.get(self.detail_url(run) + suffix + "&page=2&finding=52")
        self.assertEqual(focused.context["items"][0]["index"], 51)
        self.assertContains(
            focused,
            f'href="{index}?kind=text&amp;status=complete&amp;page=2#processing-history"',
        )

    def test_finding_selection_uses_its_own_page(self):
        run, _ = self.findings_fixture()
        self.login("editor")
        response = self.client.get(self.detail_url(run), {"page": 1, "finding": 52})
        self.assertEqual(response.context["finding_page"].number, 2)
        self.assertEqual(response.context["items"][0]["index"], 51)
        self.assertContains(response, 'id="finding-52"', count=1)
        self.assertContains(response, 'href="?page=2#finding-link-52"', count=1)
        for invalid in ("0", "61", "unavailable", "9" * 4500):
            with self.subTest(finding=invalid[:16]):
                fallback = self.client.get(
                    self.detail_url(run), {"page": 2, "finding": invalid}
                )
                self.assertEqual(fallback.context["items"][0]["number"], 51)
                self.assertContains(fallback, 'id="finding-link-52"', count=1)

    def export(self, *, case=None):
        case = case or self.case
        return DocumentEvidence.objects.create(
            case=case,
            uploaded_by=case.owner,
            title="Synthetic export",
            file=SimpleUploadedFile(
                "messages.html",
                b"Synthetic retained export rows and native identifiers.",
            ),
        )

    def native_message(
        self, document, row, *, native_id="", thread="", reply="", person=None
    ):
        person = person or self.person
        message = TextMessageEvidence.objects.create(
            case=document.case,
            uploaded_by=document.uploaded_by,
            title=f"Native source row {row}",
            sender=person,
            recipient=person,
            body=f"Synthetic retained message row {row}.",
        )
        context = CommunicationContext.objects.create(
            case=document.case,
            message=message,
            source_document=document,
            source_sha256=document.sha256,
            source_row=row,
            source_start=row,
            source_end=row + 1,
            parser_version="synthetic.v1",
            timezone="UTC",
            raw_sender="Synthetic source account",
            native_message_id=native_id,
            native_thread_id=thread,
            reply_to_id=reply,
        )
        return message, context

    def test_native_reply_and_thread_candidates_are_scoped_to_case_and_export(self):
        document = self.export()
        target, first = self.native_message(
            document, 1, native_id="m1", thread="thread"
        )
        reply, middle = self.native_message(
            document, 2, native_id="m2", thread="thread", reply="m1"
        )
        duplicate, last = self.native_message(
            document, 3, native_id="m1", thread="thread"
        )
        unrelated, _ = self.native_message(
            self.export(), 1, native_id="m1", thread="thread"
        )
        private_person = Person.objects.create(
            case=self.other_case, first_name="Private"
        )
        private, _ = self.native_message(
            self.export(case=self.other_case),
            1,
            native_id="m1",
            thread="thread",
            person=private_person,
        )
        self.login("viewer")
        response = self.client.get(self.url("detail", reply, kind="text-message"))
        self.assertEqual(
            {x.pk for x in response.context["native_reply_candidates"]},
            {first.pk, last.pk},
        )
        self.assertEqual(
            [x.pk for x in response.context["native_thread_messages"]],
            [first.pk, middle.pk, last.pk],
        )
        fragment = (
            response.content.decode()
            .split('id="imported-source-context"', 1)[1]
            .split("</section>", 1)[0]
        )
        self.assertIn("Imported source context", fragment)
        self.assertIn(self.url("detail", target, kind="text-message"), fragment)
        self.assertIn(self.url("detail", duplicate, kind="text-message"), fragment)
        self.assertNotIn(str(unrelated.pk), fragment)
        self.assertNotIn(str(private.pk), fragment)
        self.assertContains(response, "Multiple matches remain candidates.")
        self.assertEqual(
            CommunicationContext.objects.filter(
                source_document=document, native_message_id="m1"
            ).count(),
            2,
        )

    def test_missing_native_relationships_remain_explicitly_unresolved(self):
        document = self.export()
        missing, _ = self.native_message(document, 1, native_id="m2", reply="missing")
        blank, _ = self.native_message(document, 2)
        self.login("viewer")
        response = self.client.get(self.url("detail", missing, kind="text-message"))
        self.assertEqual(list(response.context["native_reply_candidates"]), [])
        self.assertContains(
            response, "Unresolved: no matching native ID in this retained export."
        )
        blank_response = self.client.get(self.url("detail", blank, kind="text-message"))
        self.assertEqual(list(blank_response.context["native_reply_candidates"]), [])
        self.assertEqual(list(blank_response.context["native_thread_messages"]), [])
        self.assertContains(blank_response, "Native message ID</dt><dd>Not supplied")
        self.assertContains(blank_response, "Native thread ID</dt><dd>Not supplied")
