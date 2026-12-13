"""Case-authorized plate processing, private crops, and publication integrity."""

import base64
import hashlib
import json
from unittest.mock import Mock, patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.http import Http404
from django.test import TestCase, override_settings
from django.urls import reverse

from cases.models import CaseMembership
from core.analysis.artifacts import decode_artifact
from core.analysis.catalogue import finding_queryset, project_result
from core.analysis.errors import AnalysisError
from core.analysis.forms import analysis_form
from core.analysis.projection import finding_values
from core.analysis.ranking import review_context
from core.analysis.services import start_run
from core.analysis.sightings import candidate_links, prepare_proposal, start_sighting
from core.analysis.source_resolution import resolve_inputs
from core.analysis.sources import output
from core.analysis.tests.test_gateway import response
from core.analysis.tests.test_openai_gateway import OPENAI, openai_reply
from core.analysis.tests.testing import (
    external_grant_kwargs,
    mock_worker_operation,
    preview_image_bytes,
)
from core.analysis.worker import process_run
from core.case_search.tests.fixtures import indexed
from core.models import (
    AnalysisArtifact,
    AnalysisResult,
    AnalysisReview,
    AnalysisRun,
    ExtractedPassage,
    GatewayRequest,
)
from core.parsers import run_parser
from core.tests.testing import EvidenceViewTestMixin
from image.models import ImageEvidence
from image.tests.testing import plate_fixture, plate_reply, plate_scene
from text.analysis.synthesis import finding_text
from text.models import TextEvidence
from vehicle.models import Vehicle


@override_settings(PANDECT_AI_GATEWAY=OPENAI)
class PlateIntegrationTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.original = plate_scene()
        self.image = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic plate scene",
            file=ContentFile(self.original, name="synthetic-plate.jpeg"),
        )

    def start(self, role="owner", image=None):
        return start_run(
            self.users[role],
            self.case.pk,
            "plate_ocr",
            [{"kind": "image", "id": str((image or self.image).pk)}],
            **external_grant_kwargs(self.case, "plate_ocr"),
        )[0]

    def mixed_run(self, *, only_weak=False):
        original = plate_scene(distractors=True)
        image = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic scored scene",
            file=ContentFile(original, name="scored-plate.jpeg"),
        )
        parsed = run_parser("plate_ocr", original)
        if only_weak:
            parsed["candidates"] = parsed["candidates"][:1]
            parsed["candidates"][0]["plate_score"] = 0
        run = self.start(image=image)
        readings = [
            plate_reply("<b>NOISE987</b>" if region["plate_score"] < 50 else "TEST 482")
            for region in parsed["candidates"]
            for attempt in region["attempts"]
        ]
        with (
            patch("image.analysis.plates.run_parser", return_value=parsed),
            patch(
                "core.analysis.gateway.GatewayClient.image_json", side_effect=readings
            ),
        ):
            process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, "partial", run.error_code)
        return image, run

    def test_evidence_includes_repeats_and_labels_low_ocr_scores(self):
        run = self.start()
        source = run.inputs[0]["id"]
        AnalysisRun.objects.filter(pk=run.pk).update(status="complete")
        items = [
            {
                "label": "Plate candidate",
                "text": "SAMPLE7",
                "source_ids": [source],
                "anchors": [{"source_id": source, "region": [0, 0, 5, 3]}],
                "values": {"Minimum word confidence (0–100)": confidence},
            }
            for confidence in (10, 97)
        ]
        project_result(
            AnalysisResult.objects.create(
                case=self.case,
                run=run,
                data=output("Retained readings", items=items),
            )
        )
        self.login("viewer")
        response = self.client.get(self.url("detail", self.image, kind="image"))
        rows = response.context["findings_page"]
        self.assertEqual({row["index"] for row in rows}, {0, 1})
        self.assertEqual({row["index"] for row in rows if row["low_ocr_score"]}, {0})
        self.assertContains(response, "Low OCR score")

    def test_weak_regions_are_hidden_without_renumbering_findings_or_leaking_text(self):
        image, run = self.mixed_run()
        self.assertEqual(ExtractedPassage.objects.filter(result=run.result).count(), 1)
        self.login("viewer")
        url = reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        response = self.client.get(url)
        self.assertEqual([item["index"] for item in response.context["items"]], [4])
        self.assertEqual(response.context["items"][0]["index"], 4)
        self.assertEqual(response.context["weak_region_count"], 4)
        self.assertContains(response, "Show weak regions")
        self.assertNotContains(response, "NOISE987")
        self.assertContains(response, "Plate-likeness score")
        shown = self.client.get(url, {"weak": "1"})
        self.assertEqual(len(shown.context["items"]), 5)
        self.assertTrue(all("weak=1" in item["url"] for item in shown.context["items"]))
        reader = self.client.get(self.url("detail", image, kind="image"))
        self.assertEqual([row["index"] for row in reader.context["findings_page"]], [4])
        self.assertNotContains(reader, "NOISE987")
        self.assertContains(shown, "&lt;b&gt;NOISE987&lt;/b&gt;")
        self.assertNotContains(shown, "<b>NOISE987</b>")
        self.assertTrue(shown.context["show_weak_regions"])
        explicit = self.client.get(url, {"finding": "2"})
        self.assertEqual(explicit.context["items"][0]["index"], 1)
        self.assertTrue(explicit.context["show_weak_regions"])
        strong = self.client.get(url, {"finding": "5"})
        self.assertEqual(strong.context["items"][0]["index"], 4)
        self.assertFalse(strong.context["show_weak_regions"])
        self.login("editor")
        derived, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "entities",
            [
                {
                    "kind": "image",
                    "id": str(image.pk),
                    "result_id": str(run.result.pk),
                }
            ],
        )
        self.assertNotIn("NOISE987", resolve_inputs(derived, self.case)[0].text)
        with indexed(self.case, [("passage", "", run.result.passages.get().pk)]):
            search = self.client.get(self.url("list"), {"q": "NOISE987"})
            self.assertFalse(search.context["search_notice"])
            self.assertNotContains(search, "Synthetic scored scene")
        self.login("outsider")
        self.assertEqual(self.client.get(url, {"weak": "1"}).status_code, 404)

    def test_all_weak_regions_have_recoverable_empty_state_and_zero_score(self):
        _, run = self.mixed_run(only_weak=True)
        self.login("viewer")
        url = reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        response = self.client.get(url)
        self.assertEqual(response.context["items"], [])
        self.assertContains(response, "No regions met the plate filter")
        self.assertFalse(ExtractedPassage.objects.filter(result=run.result).exists())
        shown = self.client.get(url, {"weak": "1"})
        self.assertContains(shown, "0/100 (heuristic)")
        self.assertContains(shown, "Below the default plate filter")

    def test_historical_unscored_results_remain_visible(self):
        run = self.start()
        AnalysisRun.objects.filter(pk=run.pk).update(
            status="partial", method_version="1"
        )
        AnalysisResult.objects.create(
            case=self.case,
            run=run,
            data=output(
                "Legacy plate result",
                items=[
                    {
                        "label": "Historical reading",
                        "text": "LEGACY123",
                        "values": {},
                        "source_ids": [run.inputs[0]["id"]],
                        "anchors": [],
                    }
                ],
                outcome="partial",
            ),
        )
        self.login("viewer")
        response = self.client.get(
            reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        )
        self.assertContains(response, "LEGACY123")
        self.assertContains(response, "Earlier plate checks could index partial")
        self.assertNotContains(response, "Show weak regions")

    @override_settings(PANDECT_AI_GATEWAY=OPENAI | {"max_request_bytes": 1024 * 1024})
    def test_mocked_vision_response_stays_with_exact_crop_outside_search(self):
        original = plate_fixture("ambiguous")
        image = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            title="Ambiguous scene",
            file=ContentFile(original, name="unclear.png"),
        )
        run = self.start("editor", image)
        reply = plate_reply(
            "TEST 4?2",
            partial=True,
            alternatives=("TEST 4B2", "TEST 482"),
            clue="NORTH",
        )
        with patch("core.analysis.gateway.build_opener") as transport:
            transport.return_value.open.return_value = response(openai_reply(reply))
            process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, "partial", run.error_code)
        self.assertEqual(run.method_version, "4")
        request = transport.return_value.open.call_args.args[0]
        payload = json.loads(request.data)
        self.assertFalse(payload["store"])
        prompt, crop = payload["input"][0]["content"]
        self.assertIn("single central registration line", prompt["text"])
        submitted = base64.b64decode(crop["image_url"].split(",", 1)[1])
        self.assertNotEqual(submitted, original)
        receipt = GatewayRequest.objects.get(run=run, case=self.case)
        self.assertEqual(receipt.status, "complete")
        result = run.result
        (item,) = result.data["items"]
        self.assertFalse(item["text"])
        self.assertEqual(
            item["values"]["Input SHA-256"], hashlib.sha256(original).hexdigest()
        )
        self.assertEqual(
            item["values"]["Recognition JPEG SHA-256"],
            hashlib.sha256(submitted).hexdigest(),
        )
        self.assertEqual(
            result.artifacts.get(metadata={"finding_index": 0}).sha256,
            hashlib.sha256(submitted).hexdigest(),
        )
        self.assertFalse(result.passages.exists())
        self.assertFalse(result.findings.exists())
        self.assertFalse(candidate_links(self.case, f"image:{image.pk}"))
        self.case.external_ai_enabled = False
        self.case.save(update_fields=["external_ai_enabled"])
        self.login("viewer")
        url = (
            reverse("core:analysis:detail", args=[self.case.pk, run.pk]) + "?finding=1"
        )
        page = self.client.get(url)
        for literal in (
            "TEST 4?2",
            "TEST 4B2",
            "TEST 482",
            "NORTH",
            "review only",
            "driver presence",
        ):
            self.assertContains(page, literal)
        self.assertContains(page, "Source image with the possible plate region marked")
        self.assertNotContains(page, "Derived comparison key")
        self.assertNotContains(
            self.client.get(self.url("detail", image, kind="image")), "TEST 4B2"
        )
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        self.assertEqual(self.client.get(url).status_code, 404)

    def mark_reading_incomplete(self, result, index=0):
        # Reproduce a published v3 snapshot with its old match key and passage.
        item = result.data["items"][index]
        item["values"]["Incomplete recognition"] = True
        AnalysisRun.objects.filter(pk=result.run_id).update(method_version="3")
        AnalysisResult.objects.filter(pk=result.pk).update(data=result.data)
        result.findings.filter(item_index=index).update(
            search_text=finding_values("plate_ocr", item)["search_text"]
        )

    def test_earlier_partial_key_cannot_create_or_confirm_a_plate_match(self):
        peer = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Another photograph",
            file=ContentFile(plate_scene(angle=0), name="other.jpg"),
        )
        earlier = self.start()
        current = self.start(image=peer)
        with patch(
            "core.analysis.gateway.GatewayClient.image_json", return_value=plate_reply()
        ):
            for run in (earlier, current):
                process_run(run.pk)
                run.refresh_from_db()
                self.assertEqual(run.status, "partial", run.error_code)
        anchor = f"image:{self.image.pk}"
        (pair,) = candidate_links(self.case, anchor)
        proposal = start_sighting(
            self.users["owner"],
            self.case.pk,
            anchor,
            [pair["token"]],
            {},
            submission_id=uuid4(),
        )
        process_run(proposal.pk)
        self.login("owner")
        detail = reverse(
            "core:analysis:sighting_detail", args=[self.case.pk, proposal.pk]
        )
        self.assertContains(self.client.get(detail), "Accept for review")
        result = earlier.result
        self.mark_reading_incomplete(result)
        self.assertEqual(result.findings.get().match_key, "TEST482")
        self.assertEqual(result.passages.get().text, "TEST 482")
        self.assertFalse(candidate_links(self.case, anchor))
        with self.assertRaises(AnalysisError):
            prepare_proposal(self.case, anchor, [pair["token"]], [], [])
        self.assertFalse(review_context(finding_queryset(self.case, {}), self.case)[0])
        listing = self.client.get(
            reverse("core:analysis:connections", args=[self.case.pk])
        )
        self.assertEqual(listing.context["groups"], [])
        self.assertContains(
            self.client.get(self.url("detail", self.image, kind="image")),
            "Earlier plate checks",
        )
        page = self.client.get(detail)
        self.assertContains(page, "An earlier plate reading is uncertain")
        self.assertNotContains(page, "Accept for review")
        review = reverse(
            "core:analysis:sighting_review", args=[self.case.pk, proposal.pk]
        )
        self.assertEqual(
            self.client.post(
                review, {"decision": "accepted", "revision": ""}
            ).status_code,
            409,
        )
        self.assertFalse(proposal.result.reviews.exists())

    def test_identifier_extraction_respects_each_retained_plate_reading(self):
        plate = self.start()
        source = plate.inputs[0]["id"]
        items = [
            {
                "label": f"Possible plate · region {index + 1} · reading 1",
                "text": value,
                "source_ids": [source],
                "anchors": [
                    {
                        "source_id": source,
                        "region": [0, index * 0.5, 0.5, index * 0.5 + 0.3],
                        "coordinate_space": "original_unoriented_pixels",
                    }
                ],
                "values": {"Weak plate region": False, "Incomplete recognition": False},
            }
            # A legitimate identifier may occupy only part of a plate line.
            for index, value in enumerate(("CA VAN-76", "REF-42"))
        ]
        data = output("Retained readings", items=items, outcome="partial")
        with mock_worker_operation(plate, Mock(return_value=data)):
            process_run(plate.pk)
        note = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Log",
            body="Saw REF-42 and VAN-76.",
        )
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "entities",
            [
                {"kind": "text", "id": str(note.pk)},
                {
                    "kind": "image",
                    "id": str(self.image.pk),
                    "result_id": str(plate.result.pk),
                },
            ],
        )
        process_run(run.pk)
        self.assertEqual(run.result.findings.count(), 4)
        for value in ("REF-42", "VAN-76"):
            Vehicle.objects.create(case=self.case, license_plate=value)
        self.login("owner")
        listing = reverse("core:analysis:connections", args=[self.case.pk])
        groups = self.client.get(listing).context["groups"]
        earlier = next(group for group in groups if group["value"] == "REF-42")

        def review(group, row, decision="accepted"):
            action = reverse(
                "core:analysis:identifier_review",
                args=[self.case.pk, row["id"]],
                query={"identifier": "identifier", "key": group["match_digest"]},
            )
            return self.client.post(
                action,
                {"decision": decision, "revision": row["links"][0]["revision"]},
            )

        _, image = self.client.get(earlier["url"]).context["rows"]
        self.assertEqual(image["sources"][0]["id"], self.image.pk)
        self.assertEqual(review(earlier, image, "rejected").status_code, 302)
        rows = self.client.get(earlier["url"]).context["rows"]
        self.mark_reading_incomplete(plate.result, index=1)
        self.assertEqual(self.client.get(earlier["url"]).status_code, 404)
        for row in rows:
            # Neither a stale image review nor a text review relying on it can save.
            self.assertEqual(review(earlier, row).status_code, 404)
        history = AnalysisReview.objects.get().result
        detail = reverse("core:analysis:detail", args=[self.case.pk, history.run_id])
        self.assertContains(self.client.get(detail), "Rejected")
        matches, _ = review_context(finding_queryset(self.case, {}), self.case)
        valid = run.result.findings.filter(match_key="VAN-76")
        self.assertCountEqual(matches, valid.values_list("id", flat=True))
        (group,) = self.client.get(listing).context["groups"]
        self.assertEqual(group["value"], "VAN-76")
        _, image = self.client.get(group["url"]).context["rows"]
        self.assertEqual(image["sources"][0]["id"], self.image.pk)
        self.assertEqual(review(group, image).status_code, 302)
        self.assertEqual(AnalysisReview.objects.count(), 2)
        self.assertEqual(plate.result.passages.get(item_index=1).text, "REF-42")
        self.assertEqual(run.result.findings.count(), 4)
        # Only the last occurrence is damaged. An intact note cannot rely on
        # that old image projection, and both neighbouring citations still count.
        text, _ = rows
        self.assertEqual(text["sources"][0]["id"], note.pk)
        *prefix, last = run.result.data["items"]
        self.assertEqual(last["text"], "REF-42")
        self.assertEqual(prefix[-1]["text"], "VAN-76")
        (anchor,) = last["anchors"]
        missing = dict(anchor)
        del missing["extraction_ranges"]
        empty = anchor | {"extraction_ranges": []}
        unpinned = anchor | {"derived_result_id": None}
        (part,) = anchor["extraction_ranges"]
        unknown = anchor | {"extraction_ranges": [part | {"finding_index": 99}]}
        invalid = anchor | {"extraction_ranges": [part | {"start": "unknown"}]}
        for damage, tail in (
            ("missing item", []),
            ("empty item", [{}]),
            ("no anchors", [last | {"anchors": []}]),
            ("no reading ID", [last | {"anchors": [unpinned]}]),
            ("no ranges", [last | {"anchors": [missing]}]),
            ("empty ranges", [last | {"anchors": [empty]}]),
            ("swapped source", [last | {"source_ids": prefix[0]["source_ids"]}]),
            ("copied note", [prefix[0]]),
            ("unknown reading", [last | {"anchors": [unknown]}]),
            ("invalid range", [last | {"anchors": [invalid]}]),
            ("different reading", [last | {"anchors": prefix[-1]["anchors"]}]),
            ("copied neighbour", [prefix[-1]]),
        ):
            with self.subTest(damage=damage):
                AnalysisResult.objects.filter(pk=run.result.pk).update(
                    data=run.result.data | {"items": prefix + tail}
                )
                groups = self.client.get(listing).context["groups"]
                self.assertEqual(
                    [(g["value"], g["original_count"]) for g in groups], [("VAN-76", 2)]
                )
                matches, _ = review_context(finding_queryset(self.case, {}), self.case)
                self.assertCountEqual(matches, valid.values_list("id", flat=True))
                self.assertEqual(review(earlier, text).status_code, 404)
        self.assertEqual(AnalysisReview.objects.count(), 2)
        # A damaged extraction cannot supply a comparison from its old projection.
        for invalid in (None, {}, "unavailable"):
            AnalysisResult.objects.filter(pk=run.result.pk).update(
                data={"items": invalid}
            )
            self.assertEqual(self.client.get(listing).context["groups"], [])

    def test_local_form_only_selects_one_original_and_never_requests_cloud_approval(
        self,
    ):
        form = analysis_form(
            {
                "operation": "plate_ocr",
                "submission_id": uuid4(),
                "sources": [f"image:{self.image.pk}"],
                "external_processing": True,
            },
            case=self.case,
            operation="plate_ocr",
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertNotIn("external_processing", form.cleaned_data)
        self.assertNotIn("backend", form.fields)
        self.assertEqual(form.parameters(), {})
        for role in ("viewer", "outsider"):
            with (
                self.subTest(role=role),
                self.assertRaises((PermissionDenied, Http404)),
            ):
                self.start(role)
        run = self.start("editor")
        self.assertTrue(run.external_processing)

    def test_real_processing_keeps_exact_crops_search_and_current_private_access(self):
        run = self.start()
        with patch(
            "core.analysis.gateway.GatewayClient.image_json",
            return_value=plate_reply(clue="NORTH"),
        ) as gateway:
            process_run(run.pk)
        gateway.assert_called_once()
        run.refresh_from_db()
        self.assertEqual(run.status, "partial", run.error_code)
        self.assertFalse(GatewayRequest.objects.filter(run=run).exists())
        finding = run.result.findings.get()
        self.assertEqual(finding.match_key, "TEST482")
        self.assertNotIn("NORTH", finding.search_text)
        item = run.result.data["items"][0]
        self.assertEqual(item["values"]["Derived comparison key"], "TEST482")
        self.assertEqual(item["jurisdiction_clue"], "NORTH")
        self.assertNotIn("NORTH", finding_text(item))
        passages = list(
            ExtractedPassage.objects.filter(result=run.result).values_list(
                "text", flat=True
            )
        )
        self.assertCountEqual(
            passages,
            [item["text"] for item in run.result.data["items"] if item["text"]],
        )
        self.assertTrue(
            any("test 482" in text.casefold() for text in passages), passages
        )
        crops = list(run.result.artifacts.exclude(metadata={}))
        self.assertEqual(len(crops), 1)
        for crop in crops:
            finding = run.result.data["items"][crop.metadata["finding_index"]]
            self.assertEqual(crop.sha256, finding["values"]["Recognition JPEG SHA-256"])
        crop = crops[0]
        from django.urls import reverse

        url = reverse("core:analysis:artifact", args=[self.case.pk, run.pk, crop.pk])
        detail_url = (
            reverse("core:analysis:detail", args=[self.case.pk, run.pk]) + "?finding=1"
        )
        for role, expected in (
            ("owner", 200),
            ("editor", 200),
            ("viewer", 200),
            ("outsider", 404),
        ):
            self.login(role)
            response = self.client.get(url)
            self.assertEqual(response.status_code, expected)
            self.assertIn("private", response["Cache-Control"])
            if expected == 200:
                self.assertContains(
                    self.client.get(detail_url), "Processed plate-region crop"
                )
        self.login("viewer")
        self.enterContext(
            indexed(
                self.case,
                [("passage", "", passage.pk) for passage in run.result.passages.all()],
            )
        )
        self.assertContains(
            self.client.get(self.url("list"), {"q": "TEST 482"}),
            "Synthetic plate scene",
        )
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        self.assertEqual(self.client.get(url).status_code, 404)
        with self.image.file.open("rb") as original:
            self.assertEqual(original.read(), self.original)

    def test_queued_old_version_and_invalid_second_reading_do_not_publish(self):
        old = self.start()
        AnalysisRun.objects.filter(pk=old.pk).update(method_version="3")
        image = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Mixed scene",
            file=ContentFile(plate_scene(distractors=True), name="mixed.jpeg"),
        )
        current = self.start(image=image)
        with patch(
            "core.analysis.gateway.GatewayClient.image_json",
            side_effect=[plate_reply(), plate_reply() | {"alternatives": 8}],
        ) as client:
            self.assertEqual(process_run(old.pk), "processing_version_unavailable")
            client.assert_not_called()
            self.assertEqual(process_run(current.pk), "gateway_invalid_response")
            self.assertEqual(client.call_count, 2)
        self.assertFalse(AnalysisResult.objects.filter(run__in=[old, current]).exists())

    def test_revoked_editor_cannot_publish_a_queued_plate_run(self):
        run = self.start("editor")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        with patch("image.analysis.plates.run_parser") as parser:
            process_run(run.pk)
        parser.assert_not_called()
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())

    def test_crop_cannot_point_at_a_missing_finding_and_publication_rolls_back(self):
        run = self.start()
        source_id = run.inputs[0]["id"]
        prepared = run_parser("image_preview", preview_image_bytes())
        artifact = {
            "source_id": source_id,
            "content_type": "image/jpeg",
            "data_base64": prepared["image"],
            "width": prepared["prepared_width"],
            "height": prepared["prepared_height"],
            "metadata": {"finding_index": 1},
        }
        data = output(
            "Synthetic plate candidate",
            items=[
                {
                    "label": "Candidate",
                    "text": "TEST 482",
                    "source_ids": [source_id],
                    "anchors": [],
                }
            ],
            outcome="partial",
        ) | {"artifacts": [artifact]}
        with mock_worker_operation(run, Mock(return_value=data)):
            process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.error_code, "invalid_artifact")
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())
        self.assertFalse(AnalysisArtifact.objects.filter(result__run=run).exists())
        for value in (True, -1, 10000, "0"):
            artifact["metadata"] = {"finding_index": value}
            with (
                self.subTest(value=value),
                self.assertRaisesMessage(AnalysisError, "invalid_artifact"),
            ):
                decode_artifact(artifact, {source_id})
