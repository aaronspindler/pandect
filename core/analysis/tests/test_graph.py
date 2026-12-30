"""The graph is a read-only view of currently verifiable finding references."""

import re
from base64 import b64decode
from hashlib import sha256
from html import unescape
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from cases.models import CaseMembership
from core.analysis.address_estimates import set_address_estimate
from core.analysis.catalogue import project_result
from core.analysis.graph import FINDINGS_PER_PAGE, SOURCES_PER_FINDING
from core.analysis.navigation import finding_url
from core.analysis.services import start_run
from core.analysis.sightings import candidate_links, start_sighting
from core.analysis.source_resolution import resolve_snapshots
from core.analysis.source_selection import snapshot_source_references
from core.analysis.sources import source_item
from core.analysis.tests.testing import graph_photo, wav_bytes
from core.analysis.worker import process_run
from core.evidence.citation_navigation import citation_link
from core.models import AnalysisFindingSource, AnalysisResult, AnalysisRun
from core.parsers import MAX_BYTES
from core.tests.testing import EvidenceViewTestMixin
from geo.models import LocationEvidence
from geo.tests.testing import csv_content, parse_csv, publish_locations
from image.models import ImageEvidence
from phone.models import CallEvidenceAttachment, PhoneCallEvidence, TextMessageEvidence
from text.models import TextEvidence


class InvestigationGraphTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.graph = reverse("core:analysis:graph", args=[self.case.pk])
        self.login("viewer")
        self.photo, self.inputs, self.items = graph_photo(self.case)

    def publish(self, *, operation="plate_ocr", inputs=None, items=None, case=None):
        case = case or self.case
        run = AnalysisRun.objects.create(
            case=case,
            requested_by=case.owner,
            operation=operation,
            method_version="1",
            inputs=self.inputs if inputs is None else inputs,
            status="complete",
        )
        result = AnalysisResult.objects.create(
            case=case, run=run, data={"items": self.items if items is None else items}
        )
        project_result(result)
        return result

    def groups(self, **query):
        response = self.client.get(self.graph, query)
        self.assertEqual(response.status_code, 200)
        return list(response.context["groups"])

    def test_read_only_by_role_and_exact_citation_returns(self):
        self.assertContains(self.client.get(self.graph), "No current findings")
        self.publish()
        for role in ("owner", "editor", "viewer"):
            self.login(role)
            with (
                self.subTest(role=role),
                patch("core.analysis.gateway.GatewayClient.request") as gateway,
                CaptureQueriesContext(connection) as queries,
            ):
                with (
                    patch.object(FileSystemStorage, "exists") as exists,
                    patch.object(FileSystemStorage, "open") as opened,
                ):
                    (group,) = self.groups()
                exists.assert_not_called()
                opened.assert_not_called()
                self.assertEqual(group["title"], self.photo.title)
                self.assertEqual(len(group["edges"]), 2)
                for edge, item in zip(group["edges"], self.items, strict=True):
                    selected = self.client.get(edge["url"])
                    reader = selected.context["reader"]
                    self.assertEqual(reader["anchors"], item["anchors"])
                    self.assertEqual(reader["text"], item["text"])
                    self.assertEqual(reader["checksum"], self.photo.sha256)
                    self.assertContains(selected, "Cited region on the original image")
                    self.assertContains(selected, 'aria-current="true"', count=1)
                    self.assertTrue(next(iter(selected.context["groups"]))["neighbor"])
                    self.assertEqual(
                        reader["source_url"], self.url("detail", self.photo, "image")
                    )
                    original = self.client.get(
                        citation_link(
                            reader["source_url"],
                            selected.context["origin"],
                            self.case.pk,
                            "Back to graph",
                        )
                    )
                    self.assertContains(original, "Back to graph")
                    self.assertTrue(
                        original.context["citation_back_url"].endswith("#" + edge["id"])
                    )
                gateway.assert_not_called()
                self.assertFalse(
                    any(
                        q["sql"].startswith(("UPDATE ", "INSERT ", "DELETE "))
                        for q in queries
                    )
                )

    def test_shared_originals_across_finding_pages_keep_exact_citation_and_copies(self):
        second, other, items = graph_photo(self.case)
        inputs = self.inputs + other
        result = self.publish(
            inputs=inputs,
            items=[self.items[0]]
            + [items[0]] * (FINDINGS_PER_PAGE - 1)
            + [self.items[1]],
        )
        rows = list(result.findings.order_by("item_index"))
        chosen = [rows[0].pk, rows[1].pk, rows[-1].pk]
        page = self.client.get(
            self.graph, {"view": "shared", "chosen": chosen[:2], "page": 2}
        )
        self.assertContains(page, "12345")
        self.assertContains(page, 'type="hidden" name="chosen"', count=2)
        query = {"view": "shared", "compare": "1", "chosen": chosen}
        with patch.object(FileSystemStorage, "open") as opened:
            response = self.client.get(self.graph, query)
        opened.assert_not_called()
        self.assertContains(response, "1 shared original")
        self.assertContains(response, "2 distinct originals")
        self.assertContains(response, "Matching checksum", count=2)
        self.assertContains(response, "independent")
        shared, copy = response.context["groups"]
        self.assertEqual([shared["pk"], copy["pk"]], [self.photo.pk, second.pk])
        self.assertEqual([shared["count"], copy["count"]], [2, 1])
        for edge, item in zip(shared["edges"], self.items, strict=True):
            opened = self.client.get(edge["url"])
            reader = opened.context["reader"]
            self.assertEqual(reader["anchors"], item["anchors"])
            self.assertEqual(reader["text"], item["text"])
            self.assertIn(str(self.photo.pk), reader["source_url"])
            back = opened.context["citation_back_url"]
            self.assertIn("#" + edge["id"], back)
            self.assertContains(self.client.get(back), "1 shared original")
        edge = copy["edges"][0]
        self.assertIn(
            str(second.pk), self.client.get(edge["url"]).context["reader"]["source_url"]
        )
        result.findings.filter(pk=rows[-1].pk).update(hidden_from_catalogue=True)
        self.assertEqual(self.client.get(shared["edges"][-1]["url"]).status_code, 404)
        self.assertEqual(self.client.get(self.graph, query).status_code, 404)

    def test_shared_originals_count_all_sources_and_keep_late_records_open(self):
        texts = [self.text() for _ in range(9)]
        inputs = snapshot_source_references(
            self.case, [{"kind": "text", "id": text.pk} for text in texts]
        )
        labels = ["First", "Second", "Other"]
        result = self.publish(
            operation="entities",
            inputs=inputs,
            items=[
                {"label": label, "source_ids": [s["id"] for s in inputs]}
                for label in labels
            ],
        )
        first, second, _ = result.findings.order_by("item_index")
        query = {
            "view": "shared",
            "compare": "1",
            "chosen": [first.pk, first.pk, second.pk],
        }
        response = self.client.get(self.graph, query)
        self.assertContains(response, "9 shared originals")
        self.assertNotContains(response, ">Other<")
        self.assertEqual(len(response.context["groups"]), FINDINGS_PER_PAGE)
        page = self.client.get(self.graph, query | {"page": 2})
        self.assertContains(page, "9 shared originals")
        self.assertEqual(len(page.context["groups"]), 3)
        records = {
            group["pk"]: group
            for reply in (response, page)
            for group in reply.context["groups"]
        }
        self.assertEqual(set(records), {t.pk for t in texts})
        for edge in records[texts[-1].pk]["edges"]:
            reader = self.client.get(edge["url"]).context["reader"]
            self.assertEqual(reader["edge"]["number"], 9)
            self.assertEqual(reader["source_url"], self.url("detail", texts[-1]))
        second.sources.all().update(source_sha256="0" * 64)
        blocked = self.client.get(self.graph, query)
        self.assertContains(blocked, "unavailable")
        self.assertNotContains(blocked, "9 shared originals")
        picker = self.client.get(self.graph, query | {"compare": ""})
        self.assertContains(picker, "A selected finding or its source is unavailable")
        self.assertNotContains(picker, "Compare findings")
        other = self.client.get(self.graph, {"view": "shared", "chosen": first.pk})
        self.assertContains(other, "1 unavailable on this page")
        self.assertContains(other, "Compare findings")

    def test_shared_originals_verify_the_whole_selection_and_current_access(self):
        result = self.publish()
        chosen = list(result.findings.values_list("pk", flat=True))
        query = {"view": "shared", "chosen": chosen, "compare": "1"}
        for invalid in ["broken", uuid4()]:
            self.assertEqual(
                self.client.get(
                    self.graph, query | {"chosen": [*chosen, invalid]}
                ).status_code,
                404,
            )
        too_many = self.client.get(
            self.graph, query | {"chosen": [uuid4() for _ in range(25)]}
        )
        self.assertContains(too_many, "up to 24", status_code=400)
        self.assertContains(
            self.client.get(self.graph, query | {"chosen": chosen[:1]}), "at least two"
        )
        edge = self.client.get(self.graph, query).context["groups"][0]["edges"][0]
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        self.assertEqual(self.client.get(self.graph, query).status_code, 404)
        self.assertEqual(self.client.get(edge["url"]).status_code, 404)

    def test_shared_originals_group_a_verified_extraction_with_its_original(self):
        photo = self.publish()
        inputs = snapshot_source_references(
            self.case,
            [{"kind": "image", "id": self.photo.pk, "result_id": photo.pk}],
        )
        (source,) = resolve_snapshots(inputs, self.case)
        anchor = source.anchor(start=0, end=5)
        quote = source_item(
            source, "Identifier candidate", text="LOCAL", anchors=[anchor]
        )
        derived = self.publish(operation="entities", inputs=inputs, items=[quote])
        chosen = [photo.findings.get(item_index=1).pk, derived.findings.get().pk]
        params = {"view": "shared", "compare": "1", "chosen": chosen}
        graph = self.client.get(self.graph, params)
        self.assertContains(graph, "1 shared original")
        self.assertNotContains(graph, "Matching checksum")
        [group] = graph.context["groups"]
        extracted, original = group["edges"]
        opened = self.client.get(extracted["url"])
        self.assertContains(opened, "Open cited version")
        self.assertEqual(
            opened.context["reader"]["anchors"][-1], self.items[0]["anchors"][0]
        )
        self.assertEqual(
            self.client.get(original["url"]).context["reader"]["anchors"],
            self.items[1]["anchors"],
        )
        quote["anchors"] = [source.anchor(start=6, end=11)]
        AnalysisResult.objects.filter(pk=derived.pk).update(data={"items": [quote]})
        self.assertContains(self.client.get(self.graph, params), "unavailable")
        self.assertEqual(self.client.get(extracted["url"]).status_code, 404)

    def test_shared_originals_enforce_edge_budget_before_resolution(self):
        result = self.publish()
        chosen = list(result.findings.values_list("pk", flat=True))
        with (
            patch("core.analysis.graph.MAX_GRAPH_ITEMS", 1),
            patch("core.analysis.graph._checked_citations") as resolve,
        ):
            response = self.client.get(
                self.graph, {"view": "shared", "chosen": chosen, "compare": "1"}
            )
        self.assertContains(response, "Case totals unavailable", status_code=503)
        resolve.assert_not_called()

    def test_preview_matches_the_saved_image_coordinate_space(self):
        exif = Image.Exif()
        exif[274] = 6  # Rotate 90 degrees clockwise for display.
        buffer = BytesIO()
        with Image.new("RGB", (160, 80), "white") as image:
            image.paste("black", (16, 8, 48, 24))
            image.save(buffer, "JPEG", exif=exif)
        photo = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Rotated photo",
            file=ContentFile(buffer.getvalue(), name="rotated.jpg"),
        )
        inputs = snapshot_source_references(
            self.case, [{"kind": "image", "id": photo.pk}]
        )
        (source,) = resolve_snapshots(inputs, self.case)
        regions = [
            ("original_unoriented_pixels", [0.1, 0.1, 0.3, 0.3]),
            ("oriented_image", [0.7, 0.1, 0.9, 0.3]),
        ]
        items = [
            source_item(
                source,
                space,
                text="LOCAL",
                anchors=[source.anchor(region=region, coordinate_space=space)],
            )
            for space, region in regions
        ]
        self.publish(inputs=inputs, items=items)
        (group,) = self.groups()
        for edge, item in zip(group["edges"], items, strict=True):
            with self.subTest(space=item["label"]):
                reader = self.client.get(edge["url"]).context["reader"]
                self.assertEqual(reader["anchors"], item["anchors"])
                mark = reader["marked_preview"]
                jpeg = b64decode(mark["url"].split(",")[1])
                with Image.open(BytesIO(jpeg)) as preview:
                    self.assertFalse(preview.getexif())
                    x = round((mark["x"] + mark["width"] / 2) * preview.width / 100)
                    y = round((mark["y"] + mark["height"] / 2) * preview.height / 100)
                    self.assertLess(max(preview.getpixel((x, y))), 16)

    def test_unclear_image_regions_leave_the_preview_unmarked(self):
        first, second = self.items
        first["anchors"][0]["coordinate_space"] = "unknown"
        second["anchors"].append(first["anchors"][0])
        self.publish()
        (group,) = self.groups()
        for edge in group["edges"]:
            response = self.client.get(edge["url"])
            self.assertContains(response, "data:image/jpeg")
            self.assertNotContains(response, "Cited region on the original image")

    def test_low_ocr_warning_follows_the_selected_plate_reading(self):
        self.publish()
        graph = self.client.get(self.graph)
        warning = "Low OCR score"
        self.assertContains(graph, warning, count=1)
        low, high = next(iter(graph.context["groups"]))["edges"]
        self.assertContains(self.client.get(low["url"]), warning, count=2)
        self.assertContains(self.client.get(high["url"]), warning, count=1)

    def test_group_return_survives_next_retry_and_previous_source(self):
        inputs = snapshot_source_references(
            self.case, [{"kind": "text", "id": self.text().pk} for _ in range(2)]
        )
        self.publish(
            operation="entities",
            inputs=inputs,
            items=[{"label": "Meeting", "source_ids": [s["id"] for s in inputs]}],
        )
        first, second = self.groups()
        origin = (
            f"{self.graph}?view=list&section=conversations&group=pair:"
            f"{self.person.pk}:{self.person.pk}&day=2026-01-01&page=2#record-{uuid4()}"
        )
        start = citation_link(
            first["edges"][0]["url"], origin, self.case.pk, "Back to group"
        )
        reader = self.client.get(start).context["reader"]
        with patch("core.analysis.graph.source_excerpt", side_effect=OSError):
            unavailable = self.client.get(reader["next"])
        self.assertContains(unavailable, "Retry source")
        retry = self.client.get(unavailable.context["reader"]["retry_url"])
        self.assertEqual(
            retry.context["reader"]["edge"]["id"], second["edges"][0]["id"]
        )
        previous = self.client.get(retry.context["reader"]["previous"])
        for response in (unavailable, retry, previous):
            self.assertEqual(response.context.get("citation_back_url"), origin)
            self.assertContains(response, "Back to group")
            self.assertEqual(response.context["origin"].count("source_return="), 1)
            self.assertNotContains(response, "Back to shared originals")

    def test_unreadable_or_changed_bytes_preserve_retriable_citation(self):
        self.publish()
        path = self.media_root / self.photo.file.name
        original = path.read_bytes()
        path.unlink()
        (group,) = self.groups()
        edge = group["edges"][1]
        for missing in (True, False):
            if not missing:
                path.write_bytes(b"x" * len(original))
            response = self.client.get(edge["url"])
            self.assertContains(response, "Source unavailable")
            self.assertContains(response, "Retry source")
            self.assertContains(response, "12345")
            self.assertNotContains(response, "data:image/")
            self.assertNotContains(response, self.photo.file.name)
            self.assertNotContains(response, "Open original")
        path.write_bytes(original)
        retry = self.client.get(response.context["reader"]["retry_url"])
        self.assertContains(retry, "Cited region on the original image")
        self.assertNotContains(retry, "Source unavailable")
        self.assertEqual(AnalysisFindingSource.objects.count(), 2)

    def test_mismatched_saved_checksum_is_never_an_openable_citation(self):
        result = self.publish()
        (group,) = self.groups()
        first, second = group["edges"]
        result.findings.get(item_index=0).sources.update(source_sha256="0" * 64)
        (group,) = self.groups()
        self.assertEqual([e["id"] for e in group["edges"]], [second["id"]])
        self.assertEqual(self.client.get(first["url"]).status_code, 404)
        ImageEvidence.objects.filter(pk=self.photo.pk).update(sha256="1" * 64)
        self.assertEqual(self.groups(), [])
        self.assertEqual(self.client.get(second["url"]).status_code, 404)
        self.assertNotContains(self.client.get(self.graph), self.photo.title)

    def test_multiple_passages_page_and_return_to_the_exact_call_transcript(self):
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Call",
            sender=self.person,
            recipient=self.person,
        )
        transcript = CallEvidenceAttachment.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            phone_call=call,
            transcript="A B C D E F G",
        )
        inputs = snapshot_source_references(
            self.case,
            [{"kind": "phone-call", "id": call.pk, "attachment_id": transcript.pk}],
        )
        (source,) = resolve_snapshots(inputs, self.case)
        item = source_item(
            source,
            "factual_claim",
            text="Reported letters",
            anchors=[source.anchor(start=i, end=i + 1) for i in range(0, 13, 2)],
        )
        result = self.publish(
            operation="content_events", inputs=inputs, items=[item, item]
        )
        shared = self.client.get(
            self.graph,
            {
                "view": "shared",
                "compare": "1",
                "chosen": list(result.findings.values_list("pk", flat=True)),
            },
        )
        (group,) = shared.context["groups"]
        self.assertEqual(group["count"], 2)
        (first, _) = group["edges"]
        opened = self.client.get(first["url"])
        self.assertContains(opened, "Cited passages")
        self.assertNotContains(opened, "Characters 13–13")
        self.assertContains(opened, "passage_page=2")
        page2 = self.client.get(first["url"].split("#")[0] + "&passage_page=2")
        [(label, target)] = page2.context["reader"]["passages"]
        self.assertEqual(label, "Characters 13–13")
        self.assertIn(str(transcript.pk), target)
        signed = citation_link(
            target, page2.context["origin"], self.case.pk, "Back to graph"
        )
        original = self.client.get(signed)
        self.assertContains(original, 'id="cited-passage"')
        self.assertEqual(original.context["passage"], "12-13")
        back = self.client.get(original.context["citation_back_url"])
        self.assertContains(back, "Characters 13–13")
        self.assertContains(back, "Back to shared originals")

        # A live refresh can move the finding. Its next passage must use
        # the new findings page even on the subsequent ordinary GET.
        selected = self.groups()[0]["edges"][0]["url"]
        self.publish(items=[self.items[0]] * FINDINGS_PER_PAGE)
        moved = self.client.get(selected, headers={"X-Pandect-Live": "graph"})
        self.assertEqual(moved.context["page"].number, 2)
        pager = re.search(
            r'href="(\?[^"]*passage_page=2[^"]*#cited-passages)"',
            moved.content.decode(),
        )
        self.assertIsNotNone(pager)
        passage = self.client.get(self.graph + unescape(pager[1]))
        self.assertContains(passage, "Characters 13–13")
        self.assertEqual(passage.context["page"].number, 2)
        self.assertEqual(self.client.get(selected).status_code, 404)

    def test_attachment_checks_the_record_and_its_recording(self):
        owner = self.users["owner"]
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=owner,
            title="Call",
            sender=self.person,
            recipient=self.person,
        )
        recording = CallEvidenceAttachment.objects.create(
            case=self.case,
            uploaded_by=owner,
            phone_call=call,
            file=ContentFile(wav_bytes(), name="call.wav"),
        )
        inputs = snapshot_source_references(
            self.case,
            [{"kind": "phone-call", "id": call.pk, "attachment_id": recording.pk}],
        )
        self.publish(
            operation="transcription",
            inputs=inputs,
            items=[
                {
                    "label": "Uncertain speech",
                    "text": "Call again",
                    "source_ids": [inputs[0]["id"]],
                    "anchors": [
                        {
                            "source_id": inputs[0]["id"],
                            "start_seconds": 0,
                            "end_seconds": 1,
                        }
                    ],
                }
            ],
        )
        self.assertEqual(self.groups(), [])
        (group,) = self.groups(leads=1)
        edge = group["edges"][0]
        reader = self.client.get(edge["url"])
        self.assertContains(reader, "AI suggestion")
        self.assertContains(reader, recording.audio_sha256)
        self.assertContains(reader, recording.sha256)
        self.assertIn(str(recording.pk), reader.context["reader"]["source_url"])
        self.assertNotContains(reader, "Source unavailable")
        changed = wav_bytes(value=400)
        (self.media_root / recording.file.name).write_bytes(changed)
        self.assertContains(self.client.get(edge["url"]), "Source unavailable")
        # The new bytes and file digest agree, but the retained manifest does not.
        CallEvidenceAttachment.objects.filter(pk=recording.pk).update(
            audio_sha256=sha256(changed).hexdigest()
        )
        stale = self.client.get(edge["url"])
        self.assertContains(stale, "Source unavailable")
        self.assertNotContains(stale, "Open original")

    def test_malformed_extraction_hides_only_its_finding(self):
        prior = self.publish()
        inputs = snapshot_source_references(
            self.case,
            [{"kind": "image", "id": self.photo.pk, "result_id": prior.pk}],
        )
        (source,) = resolve_snapshots(inputs, self.case)
        anchor = source.anchor(start=0, end=5)
        item = {
            "label": "Identifier candidate",
            "text": "LOCAL",
            "source_ids": [source.id],
            "anchors": [anchor],
        }
        second = source.anchor(start=6, end=11)
        other = item | {"text": "12345", "anchors": [second]}
        result = self.publish(operation="entities", inputs=inputs, items=[item, other])
        (group,) = self.groups()
        derived, *neighbors = group["edges"]
        self.assertEqual(len(neighbors), 3)
        reader = self.client.get(neighbors[0]["url"]).context["reader"]
        self.assertEqual(
            reader["source_url"], finding_url(self.case.pk, prior.run_id, 1)
        )
        self.assertEqual(reader["anchors"][-1], self.items[1]["anchors"][0])
        selected = self.client.get(derived["url"])
        self.assertContains(selected, "Open cited version")
        self.assertContains(selected, "Cited region on the original image")
        (part,) = anchor["extraction_ranges"]
        bad_ranges = (
            [{}],
            [part | {"finding_index": -1}],
            [part | {"finding_index": 1}],
            [part | {"original_anchors": self.items[1]["anchors"]}],
            [part | {"original_anchors": None}],
            [part | {"original_anchors": [None]}],
            [part | {"original_anchors": [{}]}],
            [part | {"original_anchors": [{"source_id": source.id, "page": [1]}]}],
        )
        invalid = [anchor | {"extraction_ranges": ranges} for ranges in bad_ranges]
        # The entire second anchor is valid, but it does not cite "LOCAL".
        for citation in [*invalid, second]:
            with self.subTest(citation=citation):
                item["anchors"] = [citation]
                AnalysisResult.objects.filter(pk=result.pk).update(
                    data={"items": [item, other]}
                )
                (remaining,) = self.groups()
                self.assertEqual(
                    [e["id"] for e in remaining["edges"]], [e["id"] for e in neighbors]
                )
                self.assertEqual(self.client.get(derived["url"]).status_code, 404)

    def test_derived_quotes_and_multi_passage_suggestions_verify_each_location(self):
        prior = self.publish(operation="ocr")
        inputs = snapshot_source_references(
            self.case,
            [{"kind": "image", "id": self.photo.pk, "result_id": prior.pk}],
        )
        (source,) = resolve_snapshots(inputs, self.case)
        first = source.anchor(start=0, end=5)
        second = source.anchor(start=6, end=11)
        quote = source_item(
            source, "Potentially supporting", text="LOCAL", anchors=[first]
        )
        suggestion = source_item(
            source,
            "factual_claim",
            text="The image lists a local number.",
            anchors=[first, second],
        )
        comparison = self.publish(
            operation="claim_comparison", inputs=inputs, items=[quote]
        )
        events = self.publish(
            operation="content_events", inputs=inputs, items=[suggestion]
        )
        with (
            patch.object(FileSystemStorage, "exists") as exists,
            patch.object(FileSystemStorage, "open") as opened,
        ):
            (group,) = self.groups()
        exists.assert_not_called()
        opened.assert_not_called()
        event, claim = group["edges"]
        self.assertContains(
            self.client.get(claim["url"]), "Cited region on the original image"
        )
        self.assertNotContains(
            self.client.get(event["url"]), "Cited region on the original image"
        )
        shared = self.client.get(
            self.graph,
            {
                "view": "shared",
                "compare": "1",
                "chosen": [comparison.findings.get().pk, events.findings.get().pk],
            },
        )
        (group,) = shared.context["groups"]
        self.assertEqual(group["count"], 2)
        opened = self.client.get(group["edges"][0]["url"])
        self.assertContains(opened, "Back to shared originals")
        links = opened.context["reader"]["passages"]
        self.assertEqual(
            [link for label, link in links],
            [finding_url(self.case.pk, prior.run_id, index) for index in (0, 1)],
        )
        for label, url in links:
            self.assertContains(opened, label)
            signed = citation_link(
                url, opened.context["origin"], self.case.pk, "Back to graph"
            )
            back = self.client.get(signed).context["citation_back_url"]
            self.assertContains(self.client.get(back), "Back to shared originals")
        # A valid citation to the wrong quotation must not replace the original.
        quote["anchors"] = [second]
        AnalysisResult.objects.filter(pk=comparison.pk).update(data={"items": [quote]})
        self.assertEqual(self.client.get(claim["url"]).status_code, 404)
        self.assertEqual(self.client.get(event["url"]).status_code, 200)
        # The suggestion is a paraphrase, but even its second citation must match.
        second["extraction_ranges"][0]["original_anchors"] = self.items[0]["anchors"]
        AnalysisResult.objects.filter(pk=events.pk).update(data={"items": [suggestion]})
        self.assertEqual(self.groups(), [])
        self.assertEqual(self.client.get(event["url"]).status_code, 404)

    def test_shared_message_leads_check_each_range_and_the_focus_quotation(self):
        messages = [
            TextMessageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.case.owner,
                sender=self.person,
                recipient=self.person,
                title="Plan",
                body=body,
            )
            for body in ("At six.", "At noon.")
        ]
        inputs = snapshot_source_references(
            self.case, [{"kind": "text-message", "id": row.pk} for row in messages]
        )
        first, second = resolve_snapshots(inputs, self.case)
        focus = first.anchor(start=3, end=6)
        context = second.anchor(start=3, end=7)
        item = {
            "label": "Possible coordination",
            "source_ids": [first.id, second.id],
            "anchors": [focus, context],
            "text": "six",
            "values": {"category": "coordination", "status": "AI suggestion"},
        }
        single = item | {"source_ids": [first.id], "anchors": [focus]}
        result = self.publish(
            operation="message_leads", inputs=inputs, items=[item, single]
        )
        self.assertEqual(self.groups(), [])
        query = {
            "leads": "1",
            "view": "shared",
            "compare": "1",
            "chosen": list(result.findings.values_list("pk", flat=True)),
        }
        shared = self.client.get(self.graph, query)
        self.assertContains(shared, "1 shared original")
        cited, support = shared.context["groups"]
        for group, quote in ((cited, "six"), (support, "noon")):
            reader = self.client.get(group["edges"][0]["url"]).context["reader"]
            self.assertEqual(reader["excerpt"], quote)
            self.assertContains(
                self.client.get(reader["source_url"]), 'id="cited-passage"'
            )
        for changed in (
            item | {"text": "ten"},
            item | {"anchors": [focus, context | {"end": 100}]},
            item | {"anchors": [focus]},
            item | {"anchors": [context, focus]},
        ):
            AnalysisResult.objects.filter(pk=result.pk).update(
                data={"items": [changed, single]}
            )
            self.assertContains(self.client.get(self.graph, query), "unavailable")
            self.assertEqual(
                self.client.get(support["edges"][0]["url"]).status_code, 404
            )

    def test_original_quotes_must_match_the_selected_words(self):
        inputs = snapshot_source_references(
            self.case, [{"kind": "text", "id": self.text().pk}]
        )
        (source,) = resolve_snapshots(inputs, self.case)
        for operation, label in (
            ("entities", "Identifier candidate"),
            ("claim_comparison", "Potentially supporting"),
        ):
            item = source_item(
                source, label, text="Original", anchors=[source.anchor(start=0, end=8)]
            )
            self.publish(
                operation=operation,
                inputs=inputs,
                items=[
                    item,
                    item | {"anchors": [source.anchor(start=9, end=13)]},
                    source_item(source, label),
                ],
            )
        (group,) = self.groups()
        self.assertEqual(len(group["edges"]), 4)
        for edge in group["edges"]:
            reader = self.client.get(edge["url"]).context["reader"]
            self.assertEqual(reader["excerpt"], edge["row"]["text"])

    def test_factual_claims_require_exact_coverage_of_original_and_mixed_sources(self):
        prior = self.publish(operation="ocr")
        note = self.text()
        inputs = snapshot_source_references(
            self.case,
            [
                {"kind": "text", "id": note.pk},
                {"kind": "image", "id": self.photo.pk, "result_id": prior.pk},
            ],
        )
        original, extraction = resolve_snapshots(inputs, self.case)
        passage = original.anchor(start=0, end=8)
        region = extraction.anchor(start=0, end=5)
        direct = source_item(
            original,
            "factual_claim",
            text="A note identifies a place.",
            anchors=[passage],
        )
        mixed = direct | {
            "source_ids": [original.id, extraction.id],
            "anchors": [passage, region],
            "text": "Both sources identify a place.",
        }
        result = self.publish(
            operation="content_events", inputs=inputs, items=[direct, mixed]
        )
        group, _ = self.groups()
        valid, changed = group["edges"]
        self.assertContains(self.client.get(changed["url"]), mixed["text"])
        for anchors in ([region], [passage | {"end": 999}, region]):
            AnalysisResult.objects.filter(pk=result.pk).update(
                data={"items": [direct, mixed | {"anchors": anchors}]}
            )
            self.assertEqual(self.client.get(changed["url"]).status_code, 404)
            self.assertContains(self.client.get(valid["url"]), direct["text"])
        direct["anchors"] = [passage | {"start": False}]
        AnalysisResult.objects.filter(pk=result.pk).update(
            data={"items": [direct, mixed]}
        )
        self.assertEqual(self.client.get(valid["url"]).status_code, 404)
        self.assertContains(self.client.get(changed["url"]), mixed["text"])

    def test_factual_claim_checks_retained_passages_without_a_temporal_claim(self):
        prior = self.publish(operation="ocr")
        inputs = snapshot_source_references(
            self.case,
            [{"kind": "image", "id": self.photo.pk, "result_id": prior.pk}],
        )
        (source,) = resolve_snapshots(inputs, self.case)
        claim = source_item(
            source,
            "factual_claim",
            text="The sign mentions the area.",
            anchors=[source.anchor(start=0, end=5)],
        )
        self.publish(
            operation="content_events",
            inputs=inputs,
            items=[claim, claim | {"text": "The sign refers to a local service."}],
        )
        # Historical extractions may have no separately retained passage.
        (group,) = self.groups()
        url = group["edges"][0]["url"]
        self.assertContains(self.client.get(url), claim["text"])
        prior.passages.create(
            case=self.case,
            kind="image",
            evidence_id=self.photo.pk,
            evidence_sha256=self.photo.sha256,
            text=self.items[0]["text"],
            anchors=self.items[0]["anchors"],
        )
        with CaptureQueriesContext(connection) as queries:
            self.assertContains(self.client.get(url), claim["text"])
        self.assertEqual(sum('"core_extractedpassage"' in q["sql"] for q in queries), 1)
        # Replaying the same range and region cannot detect equal-length drift.
        self.items[0]["text"] = "OTHER"
        AnalysisResult.objects.filter(pk=prior.pk).update(data={"items": self.items})
        self.assertEqual(self.groups(), [])
        self.assertEqual(self.client.get(url).status_code, 404)
        AnalysisResult.objects.filter(pk=prior.pk).update(data={"items": [None]})
        self.assertEqual(self.groups(), [])

    def test_sighting_checks_import_rows_with_and_without_a_reviewed_estimate(self):
        owner = self.case.owner
        row = parse_csv(csv_content(), "UTC")[0].raw
        batch = publish_locations(
            self.vehicle, owner, "observations.csv", row, row | {"Asset": "Other van"}
        )
        observation, support = batch.observations.order_by("source_row")
        nearby = LocationEvidence.objects.create(
            case=self.case, uploaded_by=owner, title="Nearby", address="Market hall"
        )
        choices = [
            {"kind": "vehicle-location", "id": str(observation.pk)},
            {"kind": "location", "id": str(nearby.pk)},
        ]
        inputs = snapshot_source_references(self.case, choices)
        estimate = self.publish(
            operation="geocode_locations",
            inputs=inputs,
            items=[
                {
                    "label": "Candidate address estimate",
                    "source_ids": [entry["id"]],
                    "values": {"latitude": "43.65", "longitude": "-79.38"},
                }
                for entry in inputs
            ],
        )
        for index, choice in enumerate(choices):
            set_address_estimate(owner, self.case.pk, estimate.run_id, index, use=True)
            choice.update(result_id=str(estimate.pk), geocode_candidate=index)
        comparison, _ = start_run(owner, self.case.pk, "spatial_groups", choices)
        process_run(comparison.pk)
        anchor = f"vehicle-location:{observation.pk}"
        link = next(
            link
            for link in candidate_links(self.case, anchor)
            if link["token"].startswith("spatial:")
        )
        sighting = start_sighting(
            owner,
            self.case.pk,
            anchor,
            [link["token"]],
            {f"vehicle-location:{support.pk}": "supporting"},
            submission_id=uuid4(),
        )
        process_run(sighting.pk)
        result = AnalysisResult.objects.get(run=sighting)
        edges = {g["title"]: g["edges"] for g in self.groups()}
        edge, comparison_edge = edges[observation.title]
        self.assertEqual(edge["row"]["label"], "Sighting group")
        reader = self.client.get(edge["url"]).context["reader"]
        self.assertEqual(
            reader["source_url"], finding_url(self.case.pk, estimate.run_id, 0)
        )
        self.assertEqual(reader["anchors"][0]["source_row"], observation.source_row)
        places = self.client.get(
            self.graph, {"view": "groups", "section": "places", "group": "location"}
        )
        self.assertContains(places, "Address estimate used in cited finding")
        [place] = places.context["records"]
        self.assertEqual(
            self.client.get(place["citation"]).context["reader"]["source_url"],
            finding_url(self.case.pk, estimate.run_id, 1),
        )
        for title, target in (
            (nearby.title, finding_url(self.case.pk, estimate.run_id, 1)),
            (support.title, self.url("detail", support, "vehicle-location")),
        ):
            selected = self.client.get(edges[title][0]["url"])
            self.assertEqual(selected.context["reader"]["source_url"], target)
        anchors = result.data["items"][0]["anchors"]
        for index in (0, 2):
            anchor = anchors[index]
            row = anchor["source_row"]
            missing = {
                key: value for key, value in anchor.items() if key != "source_row"
            }
            for changed in (
                missing,
                anchor | {"source_row": row + 1},
                anchor | {"source_row": float(row)},
            ):
                with self.subTest(index=index, changed=changed):
                    anchors[index] = changed
                    AnalysisResult.objects.filter(pk=result.pk).update(data=result.data)
                    self.assertEqual(self.client.get(edge["url"]).status_code, 404)
            anchors[index] = anchor
        self.assertEqual(self.client.get(comparison_edge["url"]).status_code, 200)

    def test_oversize_files_and_invalid_uncited_storage_keys(self):
        note = self.text()
        inputs = snapshot_source_references(
            self.case,
            [{"kind": "text", "id": note.pk}, {"kind": "image", "id": self.photo.pk}],
        )
        self.publish(
            operation="entities",
            inputs=inputs,
            items=[{"label": "Identifier candidate", "source_ids": [inputs[0]["id"]]}],
        )
        self.publish()
        photos = ImageEvidence.objects.filter(pk=self.photo.pk)
        photos.update(byte_size=MAX_BYTES + 1)
        with patch.object(FileSystemStorage, "open") as opened:
            edge = self.groups()[0]["edges"][0]
            reader = self.client.get(edge["url"])
            self.assertContains(reader, "preview limit")
            self.assertNotContains(reader, "data:image/")
            opened.assert_not_called()
        foreign_key = self.photo.file.name.replace(
            str(self.case.pk), str(self.other_case.pk)
        )
        photos.update(file=foreign_key)
        self.assertEqual(self.groups(), [])

    def test_current_visible_results_only(self):
        self.publish(operation="narrative_relationships")
        self.publish(operation="image_metadata")
        self.publish(items=self.items[:1])
        self.publish(items=[])
        self.assertEqual(self.groups(), [])
        result = self.publish()
        result.findings.filter(item_index=0).update(hidden_from_catalogue=True)
        (group,) = self.groups()
        self.assertEqual(len(group["edges"]), 1)
        ImageEvidence.objects.filter(pk=self.photo.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.users["owner"],
        )
        self.assertEqual(self.groups(), [])

    def test_membership_and_every_link_are_bound_to_one_case(self):
        self.login("outsider")
        self.assertEqual(self.client.get(self.graph).status_code, 404)
        self.login("viewer")
        CaseMembership.objects.create(case=self.other_case, user=self.users["viewer"])
        foreign = TextEvidence.objects.create(
            case=self.other_case,
            uploaded_by=self.users["outsider"],
            title="Foreign original",
            body="Private elsewhere",
        )
        other_inputs = snapshot_source_references(
            self.other_case, [{"kind": "text", "id": foreign.pk}]
        )
        other = self.publish(
            case=self.other_case,
            operation="entities",
            inputs=other_inputs,
            items=[{"label": "Foreign finding", "source_ids": [other_inputs[0]["id"]]}],
        )
        local = self.publish()
        self.assertEqual(
            self.client.get(
                self.graph,
                {
                    "view": "shared",
                    "compare": "1",
                    "chosen": [
                        local.findings.get(item_index=0).pk,
                        other.findings.get().pk,
                    ],
                },
            ).status_code,
            404,
        )
        (group,) = self.groups()
        url = group["edges"][0]["url"]
        photo = self.url("detail", self.photo, "image")
        preview = self.url("preview", self.photo, "image")
        for target in (
            url.replace(str(self.case.pk), str(self.other_case.pk)),
            url.replace(
                str(local.findings.get(item_index=0).pk), str(other.findings.get().pk)
            ),
            url.replace(self.inputs[0]["id"], other_inputs[0]["id"]),
            photo.replace(str(self.case.pk), str(self.other_case.pk)),
            preview.replace(str(self.case.pk), str(self.other_case.pk)),
        ):
            self.assertEqual(self.client.get(target).status_code, 404)
        self.assertNotContains(self.client.get(self.graph), "Foreign")
        AnalysisRun.objects.filter(pk=local.run_id).update(
            inputs=self.inputs + other_inputs
        )
        self.assertEqual(self.groups(), [])
        AnalysisRun.objects.filter(pk=local.run_id).update(inputs=self.inputs)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        for target in (self.graph, url, photo, preview):
            self.assertEqual(self.client.get(target).status_code, 404)

    def test_pages_bound_output_but_all_required_inputs_must_still_match(self):
        originals = TextEvidence.objects.bulk_create(
            [
                TextEvidence(
                    case=self.case,
                    uploaded_by=self.users["owner"],
                    title=f"Original {index}",
                    body="Known text",
                    sha256=sha256(b"Known text").hexdigest(),
                )
                for index in range(500)
            ]
        )
        inputs = snapshot_source_references(
            self.case, [{"kind": "text", "id": item.pk} for item in originals]
        )
        items = [
            {
                "label": f"Observation {index}",
                "source_ids": [s["id"] for s in inputs[:-1]],
            }
            for index in range(FINDINGS_PER_PAGE + 1)
        ]
        result = self.publish(operation="entities", inputs=inputs, items=items)
        with CaptureQueriesContext(connection) as queries:
            first = self.groups()
        self.assertLess(len(queries), 50)
        self.assertEqual(len(first), SOURCES_PER_FINDING)
        self.assertEqual(len(first[0]["edges"]), FINDINGS_PER_PAGE)
        second = self.groups(page=2)
        self.assertEqual(len(second[0]["edges"]), 1)
        selected = self.client.get(second[-1]["edges"][0]["url"])
        following = self.client.get(selected.context["reader"]["next"])
        self.assertEqual(
            following.context["reader"]["source_title"],
            originals[SOURCES_PER_FINDING].title,
        )
        self.assertContains(following, "Source 4 of 499")
        self.assertContains(following, 'href="?page=1"')
        self.assertContains(selected, f'href="?page=2#{second[-1]["edges"][0]["id"]}"')
        self.assertContains(following, f'href="?page=2#{second[0]["edges"][0]["id"]}"')
        # The last input is required by the run but is not cited by these findings.
        inputs[-1]["sha256"] = "0" * 64
        AnalysisRun.objects.filter(pk=result.run_id).update(inputs=inputs)
        self.assertEqual(self.groups(), [])
        self.assertEqual(self.groups(page=2), [])

    def test_canonical_and_projected_citations_must_agree(self):
        result = self.publish()
        self.items[0]["source_ids"].append(str(uuid4()))
        AnalysisResult.objects.filter(pk=result.pk).update(data={"items": self.items})
        (group,) = self.groups()
        self.assertEqual([edge["row"]["text"] for edge in group["edges"]], ["12345"])
