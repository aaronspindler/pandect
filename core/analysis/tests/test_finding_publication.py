"""Only findings enter the catalogue, while run details remain intact."""

import hashlib
import json

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from audio.models import AudioEvidence
from core.analysis.catalogue import finding_queryset, project_result
from core.analysis.catalogue_policy_v1 import materialize_catalogue_visibility
from core.analysis.navigation import finding_url
from core.analysis.operations import get_operation
from core.analysis.projection import finding_values
from core.analysis.source_selection import snapshot_sources
from core.analysis.tests.testing import preview_image_bytes
from core.evidence.retention import set_evidence_archive
from core.models import (
    AnalysisArtifact,
    AnalysisFinding,
    AnalysisFindingSource,
    AnalysisResult,
    AnalysisReview,
    AnalysisRun,
)
from core.tests.testing import EvidenceViewTestMixin
from geo.models import LocationEvidence
from image.models import ImageEvidence
from phone.models import TextMessageEvidence


class FindingPublicationTests(EvidenceViewTestMixin, TestCase):
    def publish(self, operation, kind, evidence, entries, *, legacy=False):
        inputs = snapshot_sources(self.case, [{"kind": kind, "id": evidence.pk}])
        source = inputs[0]
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.users["owner"],
            operation=operation,
            method_version=get_operation(operation).version,
            inputs=inputs,
            status="complete",
        )
        items = [
            {"source_ids": [source["id"]], "anchors": [], **entry} for entry in entries
        ]
        result = AnalysisResult.objects.create(
            case=self.case, run=run, data={"items": items}
        )
        if legacy:
            findings = AnalysisFinding.objects.bulk_create(
                [
                    AnalysisFinding(
                        case=self.case,
                        result=result,
                        item_index=index,
                        **finding_values(operation, item),
                    )
                    for index, item in enumerate(items)
                ]
            )
            AnalysisFindingSource.objects.bulk_create(
                [
                    AnalysisFindingSource(
                        case=self.case,
                        finding=finding,
                        source_id=source["id"],
                        kind=source["kind"],
                        evidence_id=source["evidence_id"],
                        source_sha256=source["sha256"],
                    )
                    for finding in findings
                ]
            )
            materialize_catalogue_visibility(result.findings.all())
        else:
            project_result(result)
        return result

    def test_publication_retains_supporting_output_without_creating_findings(self):
        note = self.text()
        message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Sample message",
            body="Please confirm delivery.",
            sender=self.person,
            recipient=self.person,
        )
        recording = AudioEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Sample recording",
            file=SimpleUploadedFile("recording.wav", b"synthetic recording"),
        )
        audio_source = snapshot_sources(
            self.case, [{"kind": "audio", "id": recording.pk}]
        )[0]["id"]
        cases = (
            (
                "comm_patterns",
                "text-message",
                message,
                [
                    {"label": "Selected message", "text": message.body},
                    {"label": "Observed session 1", "values": {"records": 1}},
                ],
                [],
            ),
            (
                "style_profiles",
                "text",
                note,
                [{"label": "Capitalization", "values": {"uppercase_letters": 1}}],
                [],
            ),
            (
                "style_change",
                "text",
                note,
                [
                    {
                        "label": "Mean message words",
                        "values": {"difference_b_minus_a": 2},
                    },
                    {"label": "Possible observed-style change interval"},
                    {"label": "Group A coverage"},
                    {"label": "Recurring wording comparison"},
                    {"label": "Earlier retained observation"},
                ],
                [4],
            ),
            (
                "transcription",
                "audio",
                recording,
                [
                    {
                        "label": "Interval without transcribed text",
                        "values": {"Coverage": "Unresolved"},
                    },
                    {
                        "label": "Transcript segment candidate",
                        "text": "Please confirm delivery.",
                        "values": {
                            "Model uncertainty": "No low-confidence flag supplied"
                        },
                    },
                    {"label": "Transcript segment candidate", "text": "  "},
                    {
                        "label": "Transcript segment candidate",
                        "text": "Delivery is on Thursday.",
                        "values": {"Model uncertainty": "Review uncertain speech"},
                        "anchors": [
                            {
                                "source_id": audio_source,
                                "start_seconds": 1,
                                "end_seconds": 2,
                            }
                        ],
                    },
                ],
                [3],
            ),
            (
                "content_events",
                "text",
                note,
                [
                    {
                        "label": "Context",
                        "text": "An unclear reference.",
                        "report_only": True,
                    },
                    {"label": "Commitment", "text": "Delivery is on Thursday."},
                ],
                [1],
            ),
            (
                "conversation_link",
                "text-message",
                message,
                [
                    {"label": "correction", "text": "The delivery time was corrected."},
                    {
                        "label": "explicit_reference",
                        "text": "Both messages name invoice A-194.",
                    },
                ],
                [1],
            ),
        )
        for operation, kind, evidence, entries, expected in cases:
            with self.subTest(operation=operation):
                result = self.publish(operation, kind, evidence, entries)
                self.assertEqual(
                    list(
                        result.findings.order_by("item_index").values_list(
                            "item_index", flat=True
                        )
                    ),
                    expected,
                )
                result.refresh_from_db()
                self.assertEqual(
                    [item["label"] for item in result.data["items"]],
                    [entry["label"] for entry in entries],
                )

    def test_comparison_correction_stays_available_at_its_saved_link(self):
        evidence = self.text()
        result = self.publish(
            "conversation_link",
            "text",
            evidence,
            [{"label": "correction", "text": "The delivery date was corrected."}],
            legacy=True,
        )
        self.login("viewer")
        catalogue_url = reverse("core:analysis:browse", args=[self.case.pk])
        self.assertEqual(
            self.client.get(catalogue_url, {"history": "all"}).context["rows"], []
        )
        response = self.client.get(finding_url(self.case.pk, result.run_id, 0))
        self.assertEqual(
            response.context["items"][0]["text"], "The delivery date was corrected."
        )
        self.assertEqual(result.findings.count(), 1)

    def test_location_diagnostics_leave_findings_but_keep_exact_saved_links(self):
        location = LocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Synthetic address-only observation",
            address="10 Example Street",
        )
        entries = [
            {"label": "Source-row ordering discrepancy", "text": "Newest first."},
            {
                "label": "Observation quality",
                "text": "No usable coordinates; spatial checks unavailable",
            },
            {
                "label": "Observation quality",
                "text": (
                    "Receipt precedes event time; field semantics or clocks need review"
                ),
            },
        ]
        self.login("viewer")
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                result = self.publish(
                    "location_quality", "location", location, entries, legacy=legacy
                )
                self.assertEqual(result.findings.count(), 3 if legacy else 1)
                for history in ("", "all"):
                    eligible = finding_queryset(self.case, {"history": history})
                    self.assertEqual(
                        list(
                            eligible.filter(result=result).values_list(
                                "item_index", flat=True
                            )
                        ),
                        [2],
                    )
                run_url = reverse(
                    "core:analysis:detail", args=[self.case.pk, result.run_id]
                )
                run_view = self.client.get(run_url)
                self.assertContains(
                    run_view, 'id="analysis-findings-heading" tabindex="-1">Results'
                )
                self.assertContains(run_view, "3 result entries")
                exact = self.client.get(finding_url(self.case.pk, result.run_id, 1))
                self.assertContains(exact, entries[1]["text"])

    def test_geocoding_remains_reviewable_in_processing_and_important(self):
        location = LocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Synthetic geocoding observation",
            address="10 Example Street",
            latitude=43,
            longitude=-79,
        )
        entries = [
            {
                "label": "Geocode candidate 1",
                "text": "Derived address estimate.",
                "values": {
                    "address": "10 Example Street",
                    "latitude": 43.1,
                    "longitude": -79.1,
                    "Lookup direction": "search",
                    "Lookup query": "10 Example Street",
                },
            },
            {
                "label": "Geocode candidate 1",
                "text": "Derived reverse lookup.",
                "values": {
                    "address": "11 Example Street",
                    "latitude": 43,
                    "longitude": -79,
                    "Lookup direction": "reverse",
                    "Lookup query": "43, -79",
                },
            },
        ]
        browse = reverse("core:analysis:browse", args=[self.case.pk])
        processing = reverse("core:analysis:processing", args=[self.case.pk])
        important = reverse("core:important:list", args=[self.case.pk])
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                result = self.publish(
                    "geocode_locations", "location", location, entries, legacy=legacy
                )
                run_args = [self.case.pk, result.run_id]
                run_url = reverse("core:analysis:detail", args=run_args)
                forward = finding_url(*run_args, 0)
                reverse_lookup = finding_url(*run_args, 1)
                self.login("editor")
                self.assertContains(
                    self.client.get(processing), f'href="{run_url}?outcome=completed"'
                )
                self.assertContains(self.client.get(run_url), "2 result entries")
                self.assertContains(self.client.get(forward), "Use this estimate")
                estimate = reverse("core:analysis:select_estimate", args=[*run_args, 0])
                self.assertRedirects(
                    self.client.post(estimate, {"action": "use"}), forward
                )
                self.assertContains(
                    self.client.get(forward), "Stop using this estimate"
                )
                mark = reverse("core:important:mark_finding", args=[*run_args, 0])
                self.assertRedirects(
                    self.client.post(mark, {"action": "mark"}), forward
                )
                self.assertRedirects(
                    self.client.post(estimate, {"action": "stop"}), forward
                )
                self.assertQuerySetEqual(
                    result.reviews.order_by("created_at").values_list(
                        "decision", flat=True
                    ),
                    [
                        AnalysisReview.Decision.ACCEPTED,
                        AnalysisReview.Decision.UNRESOLVED,
                    ],
                )
                self.login("viewer")
                for filters in ({}, {"history": "all", "weak": "1"}):
                    self.assertEqual(
                        self.client.get(browse, filters).context["rows"], []
                    )
                self.assertContains(self.client.get(reverse_lookup), entries[1]["text"])
                reader = self.client.get(self.url("detail", location, kind="location"))
                self.assertEqual(list(reader.context["findings_page"]), [])
                rows = self.client.get(important).context["rows"]
                mark_row = next(
                    row for row in rows if row["item"].finding_result_id == result.pk
                )
                reopened = self.client.get(mark_row["source_url"])
                self.assertContains(reopened, entries[0]["text"])
                self.assertContains(reopened, "Back to Important")
                download = self.client.get(
                    reverse("core:analysis:download", args=run_args)
                )
                self.assertEqual(json.loads(download.content)["result"], result.data)

    def test_routine_map_context_stays_in_saved_results_with_reference(self):
        location = LocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Synthetic map context observation",
            latitude=43,
            longitude=-79,
        )
        entries = [
            {"label": "Map context excluded", "text": "Query area exceeded the limit."},
            {"label": "Map context unavailable", "text": "The lookup failed."},
            {"label": "Map reference coverage", "text": "Some geometry was missing."},
        ]
        for label, relation in (
            ("Road: Example Street", "Nearby feature"),
            (
                "Neighbourhood/boundary: Example Park",
                "Nearby map label; no boundary supplied",
            ),
            (
                "Building: Example Pavilion\nSpatial relation: Nearby feature",
                "Inside retrieved polygon",
            ),
            ("Venue: Example Grounds", "Near boundary; containment uncertain"),
        ):
            entries.append(
                {
                    "label": label,
                    "text": "Candidate geographic context for this observation.",
                    "values": {
                        "Spatial relation": relation,
                        "Reference snapshot": "context-1",
                    },
                }
            )
        self.login("viewer")
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                result = self.publish(
                    "geographic_context", "location", location, entries, legacy=legacy
                )
                self.assertEqual(result.findings.count(), len(entries) if legacy else 2)
                for history in ("", "all"):
                    catalogue = finding_queryset(
                        self.case, {"history": history}
                    ).filter(result=result)
                    self.assertEqual(
                        list(catalogue.values_list("item_index", flat=True)), [5, 6]
                    )

                snapshot = b'{"elements": []}'
                reference = AnalysisArtifact.objects.create(
                    case=self.case,
                    result=result,
                    source_id=result.run.inputs[0]["id"],
                    kind=AnalysisArtifact.Kind.GEOGRAPHIC_REFERENCE,
                    file=SimpleUploadedFile("reference.json", snapshot),
                    sha256=hashlib.sha256(snapshot).hexdigest(),
                    metadata={"reference_key": "context-1"},
                )
                run_args = [self.case.pk, result.run_id]
                run_url = reverse("core:analysis:detail", args=run_args)
                run_view = self.client.get(run_url)
                for entry in entries:
                    self.assertContains(run_view, entry["label"])
                artifact_url = reverse(
                    "core:analysis:artifact", args=[*run_args, reference.pk]
                )
                exact = self.client.get(finding_url(*run_args, 3))
                self.assertContains(exact, entries[3]["label"])
                self.assertContains(exact, artifact_url)
                self.assertEqual(self.client.get(artifact_url).content, snapshot)
                download = self.client.get(
                    reverse("core:analysis:download", args=run_args)
                )
                self.assertEqual(json.loads(download.content)["result"], result.data)

    def test_only_unresolved_claims_with_a_passage_enter_findings(self):
        entries = [
            {"label": "Source claim", "text": "The delivery is on Tuesday."},
            {
                "label": "Unresolved",
                "values": {
                    "Text basis": "Retained text",
                    "Interpretation": "AI suggestion",
                    "Reason": "No relevant passage was identified in this source.",
                },
            },
            {"label": "Unresolved", "text": "\nDelivery may have been on Tuesday."},
        ]
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                result = self.publish(
                    "claim_comparison", "text", self.text(), entries, legacy=legacy
                )
                eligible = finding_queryset(self.case, {}).filter(result=result)
                self.assertEqual(
                    list(eligible.values_list("item_index", flat=True)), [2]
                )

    def test_archived_run_input_without_projection_excludes_result(self):
        amount = self.text()
        identifier = self.text()
        inputs = snapshot_sources(
            self.case,
            [{"kind": "text", "id": note.pk} for note in (amount, identifier)],
        )
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.users["owner"],
            operation="entities",
            method_version=get_operation("entities").version,
            inputs=inputs,
            status="complete",
        )
        result = AnalysisResult.objects.create(
            case=self.case,
            run=run,
            data={
                "items": [
                    {
                        "label": label,
                        "text": value,
                        "source_ids": [source["id"]],
                    }
                    for (label, value), source in zip(
                        (
                            ("Amount candidate", "$12"),
                            ("Identifier candidate", "CASE-100"),
                        ),
                        inputs,
                        strict=True,
                    )
                ],
            },
        )
        project_result(result)
        self.assertFalse(
            AnalysisFindingSource.objects.filter(evidence_id=amount.pk).exists()
        )
        findings = finding_queryset(self.case, {}).filter(result=result)
        for archived, count in ((False, 1), (True, 0), (False, 1)):
            set_evidence_archive(
                self.users["owner"], self.case.pk, "text", amount.pk, archived=archived
            )
            self.assertEqual(findings.count(), count)

    def test_routine_image_results_remain_accessible_outside_findings(self):
        original = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic image",
            file=SimpleUploadedFile("image.png", preview_image_bytes()),
        )
        cases = (
            (
                "image_metadata",
                [
                    {
                        "label": "Decoded image and metadata claims",
                        "values": {"Decoded width": 80, "Decoded height": 60},
                    },
                    {
                        "label": "Raw metadata · EXIF",
                        "text": '{"Artist": "Synthetic photographer"}',
                    },
                ],
                0,
                "Decoded width",
            ),
            (
                "ocr",
                [
                    {
                        "label": "OCR coverage",
                        "values": {"Recognition status": "No text recognized"},
                    },
                    {
                        "label": "Text candidate",
                        "text": "Delivery on Friday.",
                        "values": {"Coverage": "Uncertain or unreadable"},
                    },
                ],
                1,
                "Delivery on Friday.",
            ),
        )
        browse = reverse("core:analysis:browse", args=[self.case.pk])
        processing = reverse("core:analysis:processing", args=[self.case.pk])
        important = reverse("core:important:list", args=[self.case.pk])
        for operation, entries, index, expected in cases:
            for legacy in (False, True):
                with self.subTest(operation=operation, legacy=legacy):
                    result = self.publish(
                        operation, "image", original, entries, legacy=legacy
                    )
                    args = [self.case.pk, result.run_id]
                    run_url = reverse("core:analysis:detail", args=args)
                    exact_url = finding_url(*args, index)
                    self.login("editor")
                    mark = reverse("core:important:mark_finding", args=[*args, index])
                    self.assertRedirects(
                        self.client.post(mark, {"action": "mark"}), exact_url
                    )
                    self.login("viewer")
                    for filters in ({}, {"history": "all", "weak": "1"}):
                        self.assertEqual(
                            self.client.get(browse, filters).context["rows"], []
                        )
                    reader = self.client.get(self.url("detail", original, kind="image"))
                    self.assertEqual(reader.context["findings_page"].paginator.count, 0)
                    self.assertTrue(reader.context["analysis_outcomes_open"])
                    self.assertContains(reader, f'href="{run_url}?return_evidence=')
                    self.assertContains(
                        self.client.get(processing),
                        f'href="{run_url}?outcome=completed"',
                    )
                    self.assertContains(self.client.get(exact_url), expected)
                    row = next(
                        row
                        for row in self.client.get(important).context["rows"]
                        if row["item"].finding_result_id == result.pk
                    )
                    reopened = self.client.get(row["source_url"])
                    self.assertContains(reopened, expected)
                    self.assertContains(reopened, "Back to Important")
                    download = self.client.get(
                        reverse("core:analysis:download", args=args)
                    )
                    self.assertEqual(
                        json.loads(download.content)["result"], result.data
                    )

    def test_legacy_singleton_counts_leave_real_observations_in_findings(self):
        location = LocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Synthetic location",
            address="10 Example Street",
        )
        for operation, label, measure, observation in (
            ("spatial_groups", "Spatial group 1", "Observations", "Spatial group 2"),
            (
                "candidate_visits",
                "Place 1 visit frequency",
                "Candidate visits",
                "Candidate visit to place 1",
            ),
            (
                "movement_routines",
                "Place 1 → place 2",
                "Candidate journeys",
                "Candidate journey",
            ),
        ):
            with self.subTest(operation=operation):
                result = self.publish(
                    operation,
                    "location",
                    location,
                    [
                        {"label": label, "values": {measure: 1}},
                        {"label": label, "values": {measure: 10}},
                        {"label": observation, "values": {measure: 2}},
                    ],
                    legacy=True,
                )
                eligible = finding_queryset(self.case, {"history": "all"}).filter(
                    result=result
                )
                self.assertEqual(
                    list(eligible.values_list("item_index", flat=True)), [1, 2]
                )

    def test_topic_reports_stay_out_of_catalogue_and_keep_exact_links(self):
        evidence = self.text()
        entries = [
            {
                "label": "harbour",
                "text": "Frequent observed word; a candidate content label.",
                "values": {"occurrences": 2},
            },
            {
                "label": "Topic",
                "text": "A summary of recurring mentions of the harbour.",
                "values": {"status": "suggestion"},
            },
        ]
        new = self.publish("text_topics", "text", evidence, entries)
        self.assertEqual(new.findings.get().catalogue_visibility, "report_detail")
        legacy = self.publish("text_topics", "text", evidence, entries, legacy=True)
        searchable = finding_queryset(
            self.case, {"history": "all"}, include_search_details=True
        )
        self.assertCountEqual(
            searchable.values_list("result_id", "item_index"),
            [(new.pk, 1), (legacy.pk, 1)],
        )

        self.login("viewer")
        browse_url = reverse("core:analysis:browse", args=[self.case.pk])
        catalogue = self.client.get(browse_url)
        self.assertEqual(catalogue.context["rows"], [])
        keyword_search = self.client.get(browse_url, {"q": "harbour", "history": "all"})
        self.assertEqual(keyword_search.context["rows"], [])
        self.assertEqual(legacy.findings.count(), 2)

        for result in (new, legacy):
            for index in range(2):
                exact = self.client.get(finding_url(self.case.pk, result.run_id, index))
                self.assertEqual(
                    [item["index"] for item in exact.context["items"]], [index]
                )
                self.assertContains(exact, "harbour")
            download = self.client.get(
                reverse("core:analysis:download", args=[self.case.pk, result.run_id])
            )
            self.assertEqual(json.loads(download.content)["result"], result.data)
