"""Search-only AI suggestions keep their own source identity and existing reports."""

import json
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase
from django.urls import reverse

from cases.transfer_graph import capture
from cases.transfer_publication import insert
from core.analysis.catalogue import finding_queryset, project_result
from core.analysis.navigation import finding_url
from core.analysis.source_selection import snapshot_sources
from core.case_search import exact, hosted
from core.case_search.tests.fixtures import indexed
from core.evidence.retention import set_evidence_archive
from core.evidence_chat import corpus
from core.evidence_chat.analysis_reports import read_analysis_material
from core.models import AnalysisFinding, AnalysisResult, AnalysisReview, AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from phone.models import TextMessageEvidence
from text.analysis.synthesis import finding_text


class ReportSuggestionTests(EvidenceViewTestMixin, TestCase):
    def report(
        self, operation="text_topics", *, message=None, entries=None, publish=True
    ):
        evidence = message or self.text()
        kind = "text-message" if message else "text"
        inputs = snapshot_sources(self.case, [{"kind": kind, "id": evidence.pk}])
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.users["owner"],
            operation=operation,
            method_version="2",
            inputs=inputs,
            status="complete",
        )
        items = [
            {
                "label": "Topic",
                "text": "A possible connection to sunflowers.",
                "values": {
                    "status": "unresolved",
                    "chunk_source_ids": [inputs[0]["id"]],
                    "private": "unpublished metadata",
                },
                "source_ids": [inputs[0]["id"]],
                "anchors": [],
                **entry,
            }
            for entry in entries or [{}]
        ]
        result = AnalysisResult.objects.create(
            case=self.case,
            run=run,
            data={"items": items, "metrics": {"characters": 8432}},
        )
        if publish:
            project_result(result)
        return result

    def find(self, word, scope="finding"):
        return exact.search(
            self.case, self.users["editor"], word, filters={"record_type": scope}
        )

    def test_picker_keeps_per_finding_origin_through_paging_and_review(self):
        self.login("editor")
        choose = reverse("core:chat:choose", args=[self.case.pk])
        result = self.report("content_events", entries=[{}, {"values": {}}])
        first, second = result.findings.order_by("item_index")
        tokens = [f"finding:{finding.pk}" for finding in (first, second)]
        with patch("core.evidence_chat.picker.PAGE_SIZE", 1):
            picker = self.client.get(choose)
            self.assertContains(picker, "AI suggestion · Topic")
            self.assertContains(picker, "From Interview notes")
            self.assertContains(picker, f"Version {str(first.pk)[:8]}")
            page = self.client.post(choose, {"choice": tokens[0], "findings": 2})
        review = self.client.post(choose, {"action": "summary", "choice": tokens})
        for response in (page, review):
            self.assertContains(response, "AI suggestion · Topic")
            self.assertContains(response, "Derived finding · Topic")
            self.assertContains(response, "From Interview notes", count=2)
            self.assertContains(response, f"Version {str(first.pk)[:8]}")
            self.assertContains(response, f"Version {str(second.pk)[:8]}")
            self.assertNotContains(response, "unpublished metadata")
        self.assertEqual(review.context["selection"].snapshot["choices"], tokens)

    def test_message_summaries_verify_once_per_source_in_both_modes(self):
        message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            sender=self.person,
            recipient=self.person,
            title="Message",
            body="A day in the garden.",
        )
        result = self.report("session_summaries", message=message)
        finding = result.findings.get()
        self.assertEqual(finding.sources.get().evidence_id, message.pk)
        self.assertFalse(finding_queryset(self.case, {"history": "all"}).exists())
        matches = self.find("sunflowers")
        self.assertEqual((matches.records, matches.occurrences), (1, 1))
        found, offset, quote = matches.hits[0]
        self.assertEqual(found.url, finding_url(self.case.pk, result.run_id, 0))
        self.assertEqual(found.text[offset : offset + len(quote)], "sunflowers")
        self.assertEqual(
            corpus.original_keys(found.locator), {f"text-message:{message.pk}"}
        )
        self.assertEqual(exact.origin_label(found.locator), "Unreviewed AI hypothesis")
        self.assertNotIn(result.run.inputs[0]["id"], found.text)
        self.assertNotIn("unpublished metadata", found.text)
        self.assertIsNone(corpus.read_window(self.other_case, found.locator))
        with indexed(self.case, [("finding", "", finding.pk)]):
            related = hosted.search(
                self.case, self.users["editor"], "sunflowers", chat_scope=True
            )
            self.assertEqual(len(related), 1)
            self.assertEqual(related[0][0]["version"], found.locator["version"])
            self.assertEqual(
                exact.origin_label(related[0][0]), "Unreviewed AI hypothesis"
            )
        set_evidence_archive(
            self.users["owner"], self.case.pk, "text-message", message.pk, archived=True
        )
        self.assertIsNone(corpus.read_window(self.case, found.locator))
        self.assertEqual(self.find("sunflowers").records, 0)

    def test_mixed_reports_include_only_authored_detail_values(self):
        for operation, values in (
            ("message_leads", {"status": "AI suggestion", "category": "conflict"}),
            ("conversation_link", {"status": "uncertain", "target": "appointment"}),
            ("content_events", {"status": "possible", "scope": "invitation"}),
            ("question_synthesis", {"section": "contrary"}),
            ("narrative_relationships", {"status": "candidate", "predicate": "signed"}),
            (
                "claim_comparison",
                {"Interpretation": "AI suggestion", "Reason": "deferred"},
            ),
        ):
            with self.subTest(operation=operation):
                result = self.report(
                    operation, entries=[{"report_only": True, "values": values}]
                )
                self.assertEqual(
                    result.findings.get().catalogue_visibility, "report_detail"
                )
                word = list(values.values())[-1]
                match = self.find(word)
                self.assertEqual((match.records, match.occurrences), (1, 1))
                found, _, _ = match.hits[0]
                self.assertEqual(found.locator["result_id"], str(result.pk))
                self.assertEqual(
                    exact.origin_label(found.locator), "Unreviewed AI hypothesis"
                )
        self.assertFalse(finding_queryset(self.case, {"history": "all"}).exists())

    def legacy_finding(self, result, current):
        # Reconstruct a previous-release locator independently of the current formatter.
        text = finding_text(result.data["items"][0])
        legacy = dict(current.locator)
        legacy.pop("origin")
        legacy.pop("review")
        legacy["length"] = len(text)
        legacy["version"] = corpus.digest(
            json.dumps(
                [[str(result.pk), 0], "", text, legacy["label"]], ensure_ascii=False
            )
        )
        return legacy, text

    def test_finding_values_are_separate_literals_with_a_saved_json_fallback(self):
        word = 'Gate "A" \\ North'
        result = self.report(
            "entities",
            entries=[
                {
                    "label": "Identifier candidate",
                    "text": "Retained finding",
                    "values": {
                        "raw": word,
                        "legs": ["first part", "second part"],
                        "nested": {"detail": "South gate", "source_id": "private-id"},
                    },
                }
            ],
        )
        for query in ('"raw":', '", "', 'first part", "second part', "private-id"):
            with self.subTest(query=query):
                self.assertEqual(self.find(query).occurrences, 0)
        self.assertEqual(self.find("South gate").occurrences, 1)
        found, start, quote = self.find(word).hits[0]
        self.assertEqual(quote, word)
        self.assertEqual(
            corpus.cite(self.case, found.locator, start, quote)["quote"], word
        )
        self.assertNotIn("private-id", found.text)
        with indexed(self.case, [("finding", "", result.findings.get().pk)]):
            self.assertEqual(
                len(hosted.search(self.case, self.users["editor"], word)), 1
            )

        legacy, old_text = self.legacy_finding(result, found)
        self.assertIsNone(corpus.read_window(self.case, legacy))
        saved = corpus.read_saved_window(self.case, legacy, 0, 1600)
        self.assertEqual(saved["text"], old_text)
        self.assertIsNone(corpus.read_saved_window(self.other_case, legacy, 0, 1600))

    def test_only_pinned_saved_citations_can_reopen_old_finding_wording(self):
        result = self.report()
        current = self.find("sunflowers").hits[0][0]
        legacy, text = self.legacy_finding(result, current)
        identifier = result.run.inputs[0]["id"]
        self.assertIn(identifier, text)
        self.assertNotIn(identifier, current.text)
        self.assertEqual(self.find(identifier).records, 0)
        with indexed(self.case, [("finding", "", result.findings.get().pk)]):
            self.assertEqual(
                hosted.search(
                    self.case, self.users["editor"], identifier, chat_scope=True
                ),
                [],
            )
        self.assertIsNone(corpus.read_window(self.case, legacy))
        read = corpus.read_saved_window
        self.assertEqual(read(self.case, legacy, 0, 1600)["text"], text)
        self.assertIsNone(read(self.other_case, legacy, 0, 1600))
        self.assertIsNone(read(self.case, {**legacy, "version": "stale"}, 0, 1600))
        set_evidence_archive(
            self.users["owner"],
            self.case.pk,
            "text",
            result.run.inputs[0]["evidence_id"],
            archived=True,
        )
        self.assertIsNone(read(self.case, legacy, 0, 1600))

    def test_uncited_hypothesis_is_distinct_from_failed_source_verification(self):
        result = self.report(
            entries=[{"source_ids": []}, {"source_ids": [str(uuid4())]}]
        )
        self.assertEqual(result.findings.get().item_index, 0)
        found = self.find("sunflowers").hits[0][0]
        self.assertEqual(corpus.original_keys(found.locator), set())
        AnalysisReview.objects.create(
            case=self.case,
            result=result,
            reviewed_by=self.users["owner"],
            decision="rejected",
            item_index=0,
        )
        self.assertIsNone(corpus.read_window(self.case, found.locator))
        reviewed = self.find("sunflowers").hits[0][0]
        self.assertEqual(
            exact.origin_label(reviewed.locator), "AI suggestion · Rejected"
        )

    def test_backfill_resumes_without_changing_saved_citations_or_projections(self):
        current = self.report()
        retained = current.findings.get()
        old = self.report(publish=False, entries=[{}] * 501)
        saved = read_analysis_material(self.case, current.pk, 0, 1600)
        migration = import_module("core.migrations.0069_report_suggestion_search")
        historical = (
            MigrationExecutor(connection)
            .loader.project_state([("core", "0068_exact_search_trigrams")])
            .apps
        )
        for _ in range(2):
            migration.backfill(historical, SimpleNamespace(connection=connection))
        self.assertEqual(current.findings.get().pk, retained.pk)
        self.assertEqual(old.findings.count(), 501)
        self.assertEqual(old.findings.get(item_index=500).sources.count(), 1)
        self.assertEqual(
            corpus.read_saved_window(self.case, saved.locator, 0, 1600)["text"],
            saved.text,
        )
        values = [saved.text[a:b] for a, b in saved.literal_ranges]
        self.assertIn("8432", values)
        self.assertNotIn("Coverage", " ".join(values))
        self.assertEqual(self.find("Open Processing", scope="report").records, 0)

    def test_offline_import_restores_visibility_and_legacy_missing_details(self):
        existing = self.report("message_leads", entries=[{"report_only": True}])
        retained = existing.findings.get()
        legacy = self.report(publish=False)
        graph, _ = capture(self.case)
        self.case.delete()
        with transaction.atomic():
            restored = insert(graph, self.users["outsider"], "Restored case", {})
        findings = AnalysisFinding.objects.filter(case=restored)
        self.assertEqual(findings.count(), 2)
        self.assertTrue(findings.filter(pk=retained.pk).exists())
        self.assertTrue(findings.filter(result_id=legacy.pk).exists())
        self.assertFalse(
            findings.exclude(catalogue_visibility="report_detail").exists()
        )
        self.assertFalse(finding_queryset(restored, {"history": "all"}).exists())
