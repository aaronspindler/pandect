"""Public capability coverage follows the product's supported inventories."""

from django.test import SimpleTestCase
from django.urls import reverse
from django.utils.html import escape

from core.analysis.execution import GEOGRAPHIC as GEOGRAPHIC_OPERATIONS
from core.analysis.execution import requires_inference
from core.analysis.operations import OPERATIONS
from core.analysis.reports import REPORT_NAMES
from core.evidence.form_registry import FORM_CLASSES
from core.evidence.types import CALL_KINDS, FILE_KINDS, KINDS
from core.parser_contract import (
    MAX_AUDIO_SECONDS,
    MAX_BYTES,
    MAX_TRANSCRIPTION_SECONDS,
    MAX_TRANSCRIPTION_SOURCE_BYTES,
)
from marketing.catalogue import (
    ANALYSES,
    EVIDENCE_FAMILIES,
    EVIDENCE_TYPES,
    GEOGRAPHIC,
    IMPORTS,
    INCLUDED,
    MODEL,
    OPTIONAL_AI,
    REPORTS,
    catalogue_context,
)


class CapabilityCatalogueTests(SimpleTestCase):
    def test_audio_limits_distinguish_metadata_from_transcription(self):
        response = self.client.get(reverse("marketing:evidence"), {"type": "audio"})
        self.assertContains(
            response,
            f"Metadata checks accept up to {MAX_AUDIO_SECONDS // 60} minutes and "
            f"{MAX_BYTES // 1024**2} MiB each for the original and decoded audio.",
        )
        self.assertContains(
            response,
            "English transcription accepts originals up to "
            f"{MAX_TRANSCRIPTION_SECONDS // 60} minutes and "
            f"{MAX_TRANSCRIPTION_SOURCE_BYTES // 1024**2} MiB.",
        )

    def test_every_addable_evidence_kind_has_one_complete_section(self):
        groups = catalogue_context()["evidence_groups"]
        kinds = [group["kind"] for group in groups]
        self.assertCountEqual(kinds, KINDS)
        self.assertCountEqual(kinds, FORM_CLASSES)
        self.assertEqual(len(kinds), len(set(kinds)))
        self.assertEqual(kinds, [item["kind"] for item in EVIDENCE_TYPES])
        for group in groups:
            with self.subTest(kind=group["kind"]):
                self.assertTrue(group["formats"])
                self.assertTrue(group["intake"])
                self.assertTrue(group["description"])

    def test_shared_reference_lists_every_capability_once_with_correct_inputs(self):
        sections = catalogue_context()["capability_sections"]
        self.assertEqual(
            [section["id"] for section in sections], ["analysis", "reports", "imports"]
        )
        for section, inventory in zip(
            sections, (ANALYSES, REPORTS, IMPORTS), strict=True
        ):
            self.assertEqual([row["id"] for row in section["rows"]], list(inventory))
            for row in section["rows"]:
                with self.subTest(category=section["id"], method=row["id"]):
                    self.assertCountEqual(
                        [evidence["kind"] for evidence in row["evidence_types"]],
                        OPERATIONS[row["id"]].kinds
                        if section["id"] == "analysis"
                        else inventory[row["id"]]["kinds"],
                    )
                    for evidence in row["evidence_types"]:
                        self.assertIn(
                            evidence,
                            [
                                {"kind": item["kind"], "label": item["label"]}
                                for item in EVIDENCE_TYPES
                            ],
                        )

    def test_public_catalogue_keeps_methods_and_requirements_without_database(self):
        response = self.client.get(reverse("marketing:evidence"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('href="#formats">See file types and limits', html)
        self.assertContains(response, 'id="case-chat-example"', count=1)
        self.assertContains(response, 'id="case-chat-source"', count=1)
        for section in catalogue_context()["capability_sections"]:
            for row in section["rows"]:
                with self.subTest(category=section["id"], method=row["id"]):
                    anchor = f"{section['id']}-{row['id']}"
                    self.assertEqual(html.count(f'id="{anchor}"'), 1)
                    start = html.index(f'<div class="catalogue-method" id="{anchor}">')
                    end = html.index("</details>", start)
                    method_html = html[start:end]
                    if row["id"] == "imessage_import":
                        self.assertIn("iMessage HTML export", method_html)
                        self.assertIn("photos and stickers", method_html)
                    label = escape(row["label"])
                    self.assertInHTML(
                        f'<summary aria-label="How it works for {label}">'
                        "How it works</summary>",
                        method_html,
                    )
                    self.assertIn(label, method_html)
                    self.assertIn(escape(row["description"]), method_html)
                    self.assertLess(
                        method_html.index(escape(row["example"])),
                        method_html.index("<details>"),
                    )
                    self.assertIn(escape(row["setup"]), method_html)
                    self.assertIn(escape(row["limit"]), method_html)
                    self.assertIn(escape(row["requirement"]), method_html)
                    for evidence in row["evidence_types"]:
                        self.assertInHTML(
                            f'<a href="#{evidence["kind"]}">{evidence["label"]}</a>',
                            method_html,
                        )

    def test_families_partition_every_evidence_kind(self):
        kinds = [kind for family in EVIDENCE_FAMILIES[1:] for kind in family["kinds"]]
        self.assertCountEqual(kinds, KINDS)
        self.assertEqual(len(kinds), len(set(kinds)))

    def test_family_links_filter_methods_and_preserve_applicable_inputs(self):
        for family in EVIDENCE_FAMILIES:
            with self.subTest(family=family["id"]):
                response = self.client.get(
                    reverse("marketing:evidence"), {"type": family["id"]}
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.context["selected_family"]["id"], family["id"]
                )
                profiles = response.context["evidence_groups"]
                self.assertCountEqual(
                    [item["kind"] for item in profiles], family["kinds"]
                )
                self.assertContains(
                    response,
                    f'aria-current="page">{escape(family["label"])}</a>',
                )
                sections = {
                    section["id"]: section["rows"]
                    for section in response.context["capability_sections"]
                }
                count = sum(len(rows) for rows in sections.values())
                unit = "tool" if count == 1 else "tools"
                self.assertContains(response, f"<strong>{count} {unit}</strong>")
                self.assertContains(response, 'href="#case-chat-example"', count=1)
                for selected, url_name, anchor in (
                    (
                        "communications",
                        "investigation_communications",
                        "conversation-comparison",
                    ),
                    ("locations", "investigation_vehicle_location", "trip-map"),
                ):
                    href = f'href="{reverse(f"marketing:{url_name}")}#{anchor}"'
                    self.assertContains(
                        response, href, count=int(family["id"] in ("", selected))
                    )
                for category, inventory in (
                    ("analysis", ANALYSES),
                    ("reports", REPORTS),
                    ("imports", IMPORTS),
                ):
                    expected = {
                        name
                        for name, row in inventory.items()
                        if set(
                            OPERATIONS[name].kinds
                            if category == "analysis"
                            else row["kinds"]
                        )
                        & set(family["kinds"])
                    }
                    rows = sections.get(category, [])
                    self.assertCountEqual([row["id"] for row in rows], expected)
                    self.assertEqual(category in sections, bool(expected))
                    for row in rows:
                        self.assertCountEqual(
                            [item["kind"] for item in row["evidence_types"]],
                            set(row["kinds"]) & set(family["kinds"]),
                        )
                        for item in row["evidence_types"]:
                            self.assertContains(
                                response, f'id="{item["kind"]}"', count=1
                            )
                    for excluded in set(inventory) - expected:
                        self.assertNotContains(response, f'id="{category}-{excluded}"')

    def test_messages_and_calls_lead_with_communication_methods(self):
        sections = catalogue_context("communications")["capability_sections"]
        self.assertEqual(
            [row["id"] for row in sections[0]["rows"][:4]],
            ["sessions", "comm_patterns", "conversation_link", "session_summaries"],
        )

    def test_unknown_family_falls_back_to_all_without_reflecting_input(self):
        value = '<script>alert("unknown")</script>'
        response = self.client.get(reverse("marketing:evidence"), {"type": value})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_family"]["id"], "")
        self.assertEqual(
            response.context["capability_sections"],
            catalogue_context()["capability_sections"],
        )
        self.assertContains(
            response, "This kind of record is unavailable. Showing all tools."
        )
        self.assertNotContains(response, value)
        self.assertNotContains(response, escape(value))

    def test_analysis_and_import_coverage_matches_registered_operations(self):
        registered_imports = {
            name: row for name, row in IMPORTS.items() if name in OPERATIONS
        }
        self.assertFalse(set(ANALYSES) & set(registered_imports))
        # Historical synthesis has no creation UI. Recording comparisons are
        # covered under the transcription capability.
        available = set(OPERATIONS) - {"question_synthesis", "transcription_comparison"}
        self.assertEqual(set(ANALYSES) | set(registered_imports), available)
        self.assertTrue(
            set(OPERATIONS["imessage_import"].kinds)
            <= set(registered_imports["imessage_import"]["kinds"])
        )

    def test_requirements_distinguish_builtin_optional_model_and_geography(self):
        disabled = {"include_summary": False, "semantic_links": False}
        enabled = {"include_summary": True, "semantic_links": True}
        for row in catalogue_context()["capability_sections"][0]["rows"]:
            name = row["id"]
            with self.subTest(operation=name):
                if name in GEOGRAPHIC_OPERATIONS:
                    expected = GEOGRAPHIC
                elif requires_inference(name, disabled):
                    expected = MODEL
                elif requires_inference(name, enabled):
                    expected = OPTIONAL_AI
                else:
                    expected = INCLUDED
                self.assertEqual(row["requirement"], expected)
                self.assertTrue(row["setup"])

    def test_pattern_reports_and_supported_imports_are_covered(self):
        self.assertEqual(set(REPORTS), set(REPORT_NAMES))
        self.assertCountEqual(REPORTS["calls"]["kinds"], CALL_KINDS)
        self.assertCountEqual(
            REPORTS["duplicates"]["kinds"], (*FILE_KINDS, *CALL_KINDS)
        )
        for name in ("vehicle-coverage", "vehicle-speed", "vehicle-trips"):
            self.assertEqual(REPORTS[name]["kinds"], ("vehicle-location",))
        self.assertCountEqual(
            IMPORTS["call_history"]["kinds"], ("document", *CALL_KINDS)
        )
        self.assertCountEqual(
            IMPORTS["instagram_messages"]["kinds"],
            ("document", "image", "text-message"),
        )
        self.assertEqual(IMPORTS["telegram_channel"]["kinds"], ("document",))
        self.assertEqual(IMPORTS["telegram_channel"]["requirement"], INCLUDED)
        self.assertIn("text-message", IMPORTS["imessage_import"]["kinds"])
        self.assertEqual(
            IMPORTS["screenshot_messages"]["kinds"], ("image", "text-message")
        )
        self.assertEqual(IMPORTS["screenshot_messages"]["requirement"], MODEL)
        self.assertEqual(IMPORTS["vehicle_locations"]["kinds"], ("vehicle-location",))
