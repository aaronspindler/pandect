"""Exact retained comparisons contribute only their directly supported links."""

import hashlib
from copy import deepcopy
from unittest.mock import patch
from uuid import UUID, uuid4

from allauth.account.models import EmailAddress
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.analysis.catalogue import project_result
from core.analysis.operations import get_operation
from core.analysis.result_validation import validate_output
from core.analysis.sightings import (
    build_sighting_group,
    candidate_links,
    prepare_proposal,
    review_sighting,
    start_sighting,
)
from core.analysis.source_resolution import resolve_snapshots
from core.analysis.source_selection import snapshot_sources
from core.analysis.sources import output, source_item
from core.analysis.worker import process_run
from core.models import AnalysisArtifact, AnalysisResult, AnalysisRun
from core.tests.testing import EvidenceTestMixin
from geo.analysis.deterministic.locations import spatial_groups
from geo.models import LocationEvidence
from image.models import ImageEvidence
from image.tests.testing import jpeg_bytes


class SightingCandidatesTests(EvidenceTestMixin, TestCase):
    def publish(self, operation, choices, produce, *, parameters=None):
        inputs = snapshot_sources(self.case, choices)
        sources = resolve_snapshots(inputs, self.case)
        data = validate_output(produce(sources), sources)
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.owner,
            inputs=inputs,
            operation=operation,
            method_version=get_operation(operation).version,
            parameters=parameters or {},
            status=data["outcome"],
        )
        result = AnalysisResult.objects.create(case=self.case, run=run, data=data)
        project_result(result)
        return result

    def plate_result(self, readings, *, content=b"synthetic original"):
        image = self.create_evidence(
            ImageEvidence,
            file=SimpleUploadedFile("source.jpg", content, content_type="image/jpeg"),
        )
        regions = (
            [0.1, 0.1, 0.4, 0.4],
            [0.5, 0.5, 0.8, 0.8],
        )

        def producer(sources):
            source = sources[0]
            return output(
                "Plate readings",
                items=[
                    source_item(
                        source,
                        "Possible plate",
                        text=reading,
                        anchors=[
                            source.anchor(
                                region=regions[region - 1],
                                coordinate_space="original_unoriented_pixels",
                            )
                        ],
                        values={
                            "Plate region number": region,
                            "Weak plate region": weak,
                        },
                    )
                    for region, reading, weak in readings
                ],
                outcome="partial",
            )

        result = self.publish(
            "plate_ocr", [{"kind": "image", "id": image.pk}], producer
        )
        return f"image:{image.pk}", result

    def test_ambiguous_plate_uses_exact_direct_keys_and_retains_other_readings(self):
        first, first_result = self.plate_result(
            [(1, "KB 89", False), (1, "K8 89", False)]
        )
        second, second_result = self.plate_result([(1, "kb89", False)])
        lookalike, _ = self.plate_result([(1, "K8 B9", False), (2, "KB89", True)])
        pairs = candidate_links(self.case, first)
        self.assertEqual(len(pairs), 1)
        pair = pairs[0]
        self.assertEqual(pair["basis"], "Shared identifier")
        self.assertEqual(pair["endpoints"][1]["selection"], second)
        self.assertEqual(pair["endpoints"][0]["alternatives"], ["K8 89"])
        self.assertIn("Matching checksums", pair["facts"]["Originals"])
        self.assertFalse(candidate_links(self.case, lookalike))
        choices, parameters = prepare_proposal(
            self.case, first, [pair["token"]], [], [lookalike]
        )
        self.assertEqual(len(choices), 3)
        self.assertEqual(
            parameters["finding_refs"],
            [
                {"result_id": str(first_result.pk), "item_index": 0},
                {"result_id": str(second_result.pk), "item_index": 0},
            ],
        )
        sources = resolve_snapshots(snapshot_sources(self.case, choices), self.case)
        result = validate_output(build_sighting_group(sources, parameters), sources)
        item = result["items"][0]
        self.assertEqual(item["values"]["links"], pairs)
        self.assertEqual(item["values"]["contrary"][0]["selection"], lookalike)
        self.assertEqual(len(item["anchors"]), 3)

    def reviewed_plate_pair(self):
        EmailAddress.objects.create(
            user=self.owner, email="owner@example.test", verified=True, primary=True
        )
        self.client.force_login(self.owner)
        left, right = jpeg_bytes(), jpeg_bytes(size=(960, 240))
        first, a = self.plate_result([(1, "KB89", False)], content=left)
        _, b = self.plate_result([(2, "KB89", False)], content=right)
        (pair,) = candidate_links(self.case, first)
        run = start_sighting(
            self.owner, self.case.pk, first, [pair["token"]], {}, submission_id=uuid4()
        )
        process_run(run.pk)
        reader = reverse(
            "core:evidence:detail",
            args=[self.case.pk, *first.split(":")],
            query={"comparison_page": 1},
        )
        self.assertFalse(self.client.get(reader).context["comparisons"])
        _, _, issue = review_sighting(
            self.owner, self.case.pk, run.pk, decision="accepted"
        )
        self.assertEqual(issue, "")
        self.assertFalse(self.client.get(reader).context["comparisons"])
        for result, content, width in ((a, left, 1000), (b, right, 960)):
            AnalysisArtifact.objects.create(
                case=self.case,
                result=result,
                source_id=result.run.inputs[0]["id"],
                file=SimpleUploadedFile(
                    "preview.jpg", content, content_type="image/jpeg"
                ),
                width=width,
                height=240,
                sha256=hashlib.sha256(content).hexdigest(),
            )
        (entry,) = self.client.get(reader).context["comparisons"]
        return reader, entry["url"], run, a, b

    def test_plate_pair_is_rechecked_after_loading_other_groups(self):
        _, url, run, a, b = self.reviewed_plate_pair()
        third, _ = self.plate_result(
            [(1, "KB89", False)], content=jpeg_bytes(size=(800, 240))
        )
        first = "image:" + a.run.inputs[0]["evidence_id"]
        link = next(
            p
            for p in candidate_links(self.case, first)
            if p["endpoints"][1]["selection"] == third
        )
        other = start_sighting(
            self.owner, self.case.pk, first, [link["token"]], {}, submission_id=uuid4()
        )
        process_run(other.pk)
        third_file = ImageEvidence.objects.get(pk=third.split(":")[1]).file.name
        second = ImageEvidence.objects.filter(pk=b.run.inputs[0]["evidence_id"])
        self.assertContains(
            self.client.get(url), "possible plate region marked", count=2
        )

        def change_during_read(original, **kwargs):
            if original.name == third_file:
                if change == "hide":
                    a.findings.update(hidden_from_catalogue=True)
                elif change == "reject":
                    _, _, issue = review_sighting(
                        self.owner,
                        self.case.pk,
                        run.pk,
                        decision="rejected",
                        revision=run.result.reviews.get().pk,
                    )
                    self.assertEqual(issue, "")
                else:
                    second.update(
                        is_archived=True,
                        archive_changed_by=self.owner,
                        archive_changed_at=timezone.now(),
                    )
            return True

        for change in ("hide", "reject", "archive"):
            with (
                self.subTest(change=change),
                patch(
                    "core.analysis.source_resolution.original_exists",
                    side_effect=change_during_read,
                ),
            ):
                page = self.client.get(url)
                self.assertNotContains(page, "possible plate region marked")
                if change == "reject":
                    self.assertEqual(page.context["outcome"], "Rejected")
                elif change == "archive":
                    self.assertContains(page, "Proposal unavailable")
            a.findings.update(hidden_from_catalogue=False)

    def test_gallery_keeps_reviewed_plate_regions_separate_from_photo_reuse(self):
        reader, url, run, a, b = self.reviewed_plate_pair()
        page = self.client.get(url)
        self.assertContains(page, "Back to saved comparisons")
        self.assertContains(
            page, "Source image with the possible plate region marked", count=2
        )
        self.assertContains(page, '<rect x="100.0"')
        self.assertContains(page, '<rect x="480.0"')
        self.assertNotContains(page, "Visual reuse review")
        for result in (a, b):
            self.assertContains(page, str(result.run_id))
        for problem in ("shifted", "missing", "different reading"):
            with self.subTest(problem=problem):
                altered = deepcopy(run.result.data)
                member = altered["items"][0]["values"]["links"][0]["endpoints"][0]
                if problem == "shifted":
                    member["anchor"]["region"] = [0.2, 0.1, 0.4, 0.4]
                elif problem == "missing":
                    del member["anchor"]
                else:
                    member["reading"] = "OTHER"
                AnalysisResult.objects.filter(run=run).update(data=altered)
                self.assertFalse(self.client.get(reader).context["comparisons"])
                self.assertNotContains(
                    self.client.get(url), "possible plate region marked"
                )
        AnalysisResult.objects.filter(run=run).update(data=run.result.data)

        def unverify(*args, **kwargs):
            EmailAddress.objects.filter(user=self.owner).update(verified=False)
            return True

        with patch(
            "core.analysis.source_resolution.original_exists", side_effect=unverify
        ) as probe:
            self.assertEqual(self.client.get(url).status_code, 403)
            self.assertTrue(probe.called)
        EmailAddress.objects.filter(user=self.owner).update(verified=True)
        a.findings.update(hidden_from_catalogue=True)
        self.assertFalse(self.client.get(reader).context["comparisons"])
        self.assertNotContains(self.client.get(url), "possible plate region marked")
        a.findings.update(hidden_from_catalogue=False)
        review = run.result.reviews.get()
        _, _, issue = review_sighting(
            self.owner, self.case.pk, run.pk, decision="rejected", revision=review.pk
        )
        self.assertEqual(issue, "")
        self.assertFalse(self.client.get(reader).context["comparisons"])
        self.assertNotContains(self.client.get(url), "possible plate region marked")

    def test_distinct_anchor_regions_require_separate_proposals(self):
        first, _ = self.plate_result([(1, "KB89", False), (2, "BC78", False)])
        self.plate_result([(1, "KB89", False)])
        self.plate_result([(1, "BC78", False)])
        links = [pair["token"] for pair in candidate_links(self.case, first)]
        self.assertEqual(len(links), 2)
        with self.assertRaisesMessage(ValidationError, "one exact anchor region"):
            prepare_proposal(self.case, first, links, [], [])

    def test_spatial_pairs_preserve_producer_anchor_and_exclude_dependency_members(
        self,
    ):
        places = [
            self.create_evidence(
                LocationEvidence,
                id=UUID(int=index),
                latitude=1,
                longitude=longitude,
                title=title,
            )
            for index, (longitude, title) in enumerate(
                [
                    ("0", "Anchor"),
                    ("0.0007", "First place"),
                    ("-0.0007", "Other place"),
                ],
                1,
            )
        ]
        options = [{"kind": "location", "id": place.pk} for place in places]
        result = self.publish(
            "spatial_groups", options, lambda sources: spatial_groups(sources, {})
        )
        anchor, first, other = (f"location:{place.pk}" for place in places)
        self.assertEqual(len(candidate_links(self.case, anchor)), 2)
        pairs = candidate_links(self.case, first)
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0]["endpoints"][1]["selection"], anchor)

        choices, parameters = prepare_proposal(
            self.case, first, [pairs[0]["token"]], [], []
        )
        self.assertEqual(len(choices), 3)
        self.assertEqual(
            parameters["finding_refs"], [{"result_id": str(result.pk), "item_index": 0}]
        )
        sources = resolve_snapshots(snapshot_sources(self.case, choices), self.case)
        item = build_sighting_group(sources, parameters)["items"][0]
        self.assertEqual(len(item["source_ids"]), 2)
        self.assertNotIn(other, item["values"]["member_identities"])
        self.assertEqual(item["values"]["links"][0]["basis"], "Place proximity")
