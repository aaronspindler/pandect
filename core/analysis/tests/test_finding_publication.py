"""Only findings enter the catalogue, while run details remain intact."""

import json

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from audio.models import AudioEvidence
from core.analysis.catalogue import finding_queryset, project_result
from core.analysis.navigation import finding_url
from core.analysis.operations import get_operation
from core.analysis.projection import finding_values
from core.analysis.source_selection import snapshot_sources
from core.evidence.retention import set_evidence_archive
from core.models import (
    AnalysisFinding,
    AnalysisFindingSource,
    AnalysisResult,
    AnalysisRun,
)
from core.tests.testing import EvidenceViewTestMixin
from geo.models import LocationEvidence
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

    def test_legacy_empty_ocr_is_filtered_independent_of_metadata_order(self):
        result = self.publish(
            "ocr",
            "text",
            self.text(),
            [
                {
                    "label": "OCR coverage",
                    "values": {"Recognition status": "No text recognized"},
                },
                {
                    "label": "Image · candidate text",
                    "text": " ",
                    "values": {"Coverage": "Uncertain", "Input SHA-256": "a" * 64},
                },
                {
                    "label": "Page 1 · candidate text",
                    "text": "Delivery on Friday.",
                    "values": {"Coverage": "Candidate transcription"},
                },
            ],
            legacy=True,
        )
        eligible = finding_queryset(self.case, {}).filter(result=result)
        self.assertEqual(list(eligible.values_list("item_index", flat=True)), [2])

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
        self.assertFalse(new.findings.exists())
        legacy = self.publish("text_topics", "text", evidence, entries, legacy=True)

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
