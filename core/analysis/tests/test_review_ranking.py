"""Review order uses distinct, currently inspectable evidence before pagination."""

from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.apps import apps
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.analysis.catalogue import finding_queryset, identifier_queryset
from core.analysis.ranking import rank_findings
from core.analysis.review_signals import REVIEW_SIGNALS
from core.analysis.services import start_run
from core.analysis.source_selection import snapshot_sources
from core.analysis.tests import test_catalogue
from core.analysis.worker import process_run
from core.models import AnalysisFinding, AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from people.models import Person
from phone.models import TextMessageEvidence
from text.models import TextEvidence


class ReviewRankingTests(EvidenceViewTestMixin, TestCase):
    publish = test_catalogue.CatalogueTests.publish

    def setUp(self):
        super().setUp()
        self.note = self.original("First original")
        self.key = "R-14451"

    def original(self, body):
        return TextEvidence.objects.create(
            case=self.case, uploaded_by=self.users["owner"], title="Source", body=body
        )

    def publish_items(self, original, labels, **kwargs):
        sources = snapshot_sources(self.case, [{"kind": "text", "id": original.pk}])
        return self.publish(
            sources=sources,
            items=[
                {"source_ids": [sources[0]["id"]], "label": label, "text": text}
                for label, text in labels
            ],
            **kwargs,
        )

    def ranked(self):
        scope = finding_queryset(self.case, {"evidence": self.note.pk, "kind": "text"})
        return list(
            rank_findings(scope, self.case).values_list(
                "item_index", "review_reason", "repeat_position"
            )
        )

    def test_worker_indexes_real_phones_without_ranking_coordinates_as_phones(self):
        for number in (1, 2):
            note = self.original(
                f"Note {number}. GPS: 43.653225, -79.383186. "
                f"2026-12-10 416-555-010{number}"
            )
            run, _ = start_run(
                self.users["editor"],
                self.case.pk,
                "entities",
                [{"kind": "text", "id": str(note.pk)}],
            )
            process_run(run.pk)
            run.refresh_from_db()
            self.assertEqual(run.status, "complete")
            self.assertEqual(run.method_version, "6")
        findings = finding_queryset(self.case, {})
        self.assertCountEqual(
            findings.filter(match_kind="phone").values_list("match_key", flat=True),
            ["4165550101", "4165550102"],
        )
        self.assertEqual(findings.filter(label="Coordinate candidate").count(), 2)
        self.assertFalse(
            rank_findings(findings, self.case)
            .filter(review_reason=REVIEW_SIGNALS["matched_identifier"])
            .exists()
        )
        self.login("viewer")
        response = self.client.get(
            reverse("core:analysis:connections", args=[self.case.pk])
        )
        self.assertEqual(response.context["groups"], [])

    def test_repeated_cve_creates_only_an_identifier_group(self):
        for body in ("CVE-2099-00000", "CVE-2099-00000, +1 202 555 0100"):
            note = self.original(body)
            run, _ = start_run(
                self.users["editor"],
                self.case.pk,
                "entities",
                [{"kind": "text", "id": note.pk}],
            )
            process_run(run.pk)
        self.login("viewer")
        response = self.client.get(
            reverse("core:analysis:connections", args=[self.case.pk])
        )
        self.assertEqual(
            [(g["match_kind"], g["value"]) for g in response.context["groups"]],
            [("identifier", "CVE-2099-00000")],
        )

    def test_old_phone_inside_cve_stays_in_history_but_cannot_make_a_match(self):
        notes = [
            self.original("CVE-2099-00000, 2099-00000"),
            self.original("Tel 2099-00000"),
            self.original("cve-2099-00000"),
            self.original("CVE-2099-1234 5550101"),
        ]
        sources = snapshot_sources(
            self.case, [{"kind": "text", "id": note.pk} for note in notes]
        )

        def occurrence(index, label, start, end):
            key = sources[index]["id"]
            return {
                "source_ids": [key],
                "label": label,
                "text": notes[index].body[start:end],
                "anchors": [{"source_id": key, "start": start, "end": end}],
            }

        saved = self.publish(
            sources=sources,
            items=[
                occurrence(0, "Identifier candidate", 0, 14),
                occurrence(0, "Phone candidate", 4, 14),
                occurrence(0, "Phone candidate", 16, 26),
                occurrence(1, "Phone candidate", 4, 14),
                occurrence(2, "Identifier candidate", 0, 14),
                occurrence(2, "Phone candidate", 4, 14),
                occurrence(3, "Identifier candidate", 0, 13),
                occurrence(3, "Phone candidate", 4, 21),
            ],
        )
        AnalysisRun.objects.filter(pk=saved.run_id).update(method_version="5")
        for filters in ({}, {"history": "all"}):
            eligible = identifier_queryset(self.case, filters).filter(
                match_kind="phone"
            )
            self.assertCountEqual(eligible.values_list("item_index", flat=True), [2, 3])
        self.assertEqual(saved.findings.filter(match_kind="phone").count(), 5)

    def test_earlier_candidates_remain_visible_without_promoting_a_false_match(self):
        self.login("viewer")
        peer = self.original("GPS: 43.653225, -79.383186")
        items = [
            ("Phone candidate", "43.653225"),
            ("URL", "https://example.test/wiki/Alpha_(film"),
            ("Domain candidate", "example.org"),
            ("Email", "shared@example.test"),
        ]
        older = self.publish_items(self.note, items)
        AnalysisRun.objects.filter(pk=older.run_id).update(method_version="3")
        self.publish_items(peer, items)
        reasons = {index: reason for index, reason, _ in self.ranked()}
        self.assertEqual(
            [
                index
                for index, reason in reasons.items()
                if reason == REVIEW_SIGNALS["matched_identifier"]
            ],
            [3],
        )
        url = reverse("core:analysis:connections", args=[self.case.pk])
        groups = self.client.get(url).context["groups"]
        self.assertEqual(
            {group["match_kind"] for group in groups if group["earlier_rules"]},
            {"phone", "url", "domain"},
        )
        phone = next(group for group in groups if group["match_kind"] == "phone")
        for page in (
            self.client.get(phone["url"]),
            self.client.get(
                reverse("core:analysis:browse", args=[self.case.pk]), {"sort": "value"}
            ),
            self.client.get(self.url("detail", self.note)),
        ):
            self.assertContains(
                page, "Earlier rules could mistake coordinates", count=1
            )
        self.assertEqual(older.findings.count(), 4)

    def test_value_sort_mixes_all_sources_before_paging_and_preserves_citations(self):
        messages = [
            TextMessageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                title=f"Message to {name}",
                body=body,
                sender=self.person,
                recipient=Person.objects.create(case=self.case, first_name=name),
            )
            for name, body in (
                ("Jordan", "I was home at six on Monday."),
                ("Sam", "I was at the office at six on Monday."),
                ("Lee", "Call me instead."),
            )
        ]
        sources = snapshot_sources(
            self.case,
            [{"kind": "text-message", "id": message.pk} for message in messages],
        )
        for label, category, selection, originals in (
            ("Possibly conflicting accounts", "conflict", sources[:2], messages[:2]),
            ("Request to switch channels", "hint", sources[2:], messages[2:]),
        ):
            self.publish(
                sources=selection,
                operation="message_leads",
                items=[
                    {
                        "label": label,
                        "text": originals[0].body,
                        "source_ids": [source["id"] for source in selection],
                        "anchors": [
                            {
                                "source_id": source["id"],
                                "start": 0,
                                "end": len(message.body),
                            }
                            for source, message in zip(
                                selection, originals, strict=True
                            )
                        ],
                        "values": {"category": category, "status": "AI suggestion"},
                    }
                ],
            )
        self.publish_items(self.note, [("Identifier candidate", self.key)])
        self.publish_items(
            self.original("Independent original"), [("Identifier candidate", self.key)]
        )
        self.publish_items(
            self.original("Latest original"), [("Detail", str(n)) for n in range(30)]
        )
        self.login("viewer")
        browse = reverse("core:analysis:browse", args=[self.case.pk])
        self.assertEqual(self.client.get(browse).context["rows"][0]["label"], "Detail")
        sorted_response = self.client.get(browse, {"sort": "value"})
        sorted_page = sorted_response.context
        self.assertEqual(sorted_page["page_obj"].paginator.count, 34)
        self.assertContains(sorted_response, 'href="?sort=value&amp;page=2"')
        rows = sorted_page["rows"]
        self.assertEqual(
            [row["label"] for row in rows[:4]],
            [
                "Possibly conflicting accounts",
                "Identifier candidate",
                "Identifier candidate",
                "Request to switch channels",
            ],
        )
        detail = self.client.get(rows[0]["cited_evidence_url"])
        self.assertEqual(detail.context["back_to_analysis"], browse + "?sort=value")
        citations = detail.context["items"][0]["display_sources"]
        self.assertEqual(
            [c["excerpt"] for c in citations], [m.body for m in messages[:2]]
        )
        for source, message in zip(citations, messages[:2], strict=True):
            self.assertContains(detail, f"{message.sender} to {message.recipient}")
            self.assertContains(detail, message.body, count=1)
            query = parse_qs(urlsplit(source["context_link"][0]).query)
            self.assertEqual(query["message"], [str(message.pk)])

    def test_distinct_matches_move_before_cutoff_and_repeats_follow_other_observations(
        self,
    ):
        labels = [("Detail", str(n)) for n in range(35)]
        labels += [("Identifier candidate", self.key)] * 2
        retained = self.publish_items(self.note, labels)
        peer = self.original("Second original")
        self.publish_items(peer, [("Identifier candidate", self.key)])
        ranked = self.ranked()
        self.assertEqual(ranked[0], (35, REVIEW_SIGNALS["matched_identifier"], 1))
        self.assertEqual(ranked[1], (0, "", 1))
        self.assertEqual(ranked[-1], (36, "", 2))
        self.assertEqual(retained.data["items"][0]["label"], "Detail")
        TextEvidence.objects.filter(pk=peer.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.users["owner"],
        )
        self.assertNotIn(
            REVIEW_SIGNALS["matched_identifier"],
            [reason for _, reason, _ in self.ranked()],
        )
        TextEvidence.objects.filter(pk=peer.pk).update(
            is_archived=False, body="Changed"
        )
        self.assertNotIn(
            REVIEW_SIGNALS["matched_identifier"],
            [reason for _, reason, _ in self.ranked()],
        )

    def test_copies_reruns_common_values_and_superseded_matches_do_not_promote(self):
        items = [("Identifier candidate", self.key)]
        self.publish_items(self.note, items)
        self.publish_items(self.note, items, parameters={"alternate": True})
        copy = self.original(self.note.body)
        self.publish_items(copy, items)
        self.assertNotIn(
            REVIEW_SIGNALS["matched_identifier"],
            [reason for _, reason, _ in self.ranked()],
        )
        peer = self.original("Independent bytes")
        self.publish_items(peer, items)
        self.publish_items(peer, [], status="empty")
        self.assertNotIn(
            REVIEW_SIGNALS["matched_identifier"],
            [reason for _, reason, _ in self.ranked()],
        )
        for n in range(5):
            self.publish_items(self.original(f"Signature footer {n}"), items)
        self.assertNotIn(
            REVIEW_SIGNALS["matched_identifier"],
            [reason for _, reason, _ in self.ranked()],
        )

    def test_identifier_lookup_budget_preserves_every_item_and_favors_specific_matches(
        self,
    ):
        first = ("Identifier candidate", self.key)
        second = ("Identifier candidate", "B-11111")
        self.publish_items(self.note, [second, first, first])
        self.publish_items(self.original("Other receipt"), [first, second])
        self.publish_items(self.original("Footer"), [second])
        with patch("core.analysis.ranking.MAX_MATCH_KEYS", 1):
            self.assertEqual(
                self.ranked(),
                [(1, REVIEW_SIGNALS["matched_identifier"], 1), (0, "", 1), (2, "", 2)],
            )

    def test_other_case_projections_cannot_promote_a_finding(self):
        items = [("Identifier candidate", self.key)]
        self.publish_items(self.note, items)
        current = self.case
        self.case = self.other_case
        self.publish_items(self.original("Outside evidence"), items)
        self.case = current
        self.assertEqual(self.ranked(), [(0, "", 1)])

    def test_migration_backfills_exactly_the_new_projection_and_keeps_indices(self):
        retained = self.publish_items(self.note, [("Detail", "one"), ("Detail", "two")])
        projections = AnalysisFinding.objects.filter(result=retained).order_by(
            "item_index"
        )
        saved = list(
            projections.values_list("pk", "item_index", "repeat_key", "review_signal")
        )
        projections.update(repeat_key="")
        migration = import_module("core.migrations.0010_backfill_finding_review")
        for _ in range(2):
            migration.backfill(apps, SimpleNamespace(connection=connection))
        self.assertEqual(
            list(
                projections.values_list(
                    "pk", "item_index", "repeat_key", "review_signal"
                )
            ),
            saved,
        )
