"""Saved local search totals remain reproducible across case transfer boundaries."""

from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import uuid4

from django.db import transaction
from django.test import TestCase
from django.urls import reverse

from cases.transfer_graph import capture
from cases.transfer_large_records import DiskRecords
from cases.transfer_publication import insert
from cases.transfer_records import GraphError
from cases.transfer_validation import validate
from core.case_search import exact
from core.case_search.annotations import read as read_annotation
from core.evidence.retention import set_evidence_archive
from core.evidence_chat import corpus, services
from core.evidence_chat.checkpoints import source_row
from core.evidence_chat.engine import empty_answer
from core.evidence_chat.engine_counts import count_summary, count_terms
from core.models import ChatTurn, EvidenceChat, ImportantItem, ImportantNote
from core.tests.testing import EvidenceViewTestMixin
from phone.models import TextMessageEvidence


class TransferredCountTests(EvidenceViewTestMixin, TestCase):
    def message(self, text, *, case=None):
        return TextMessageEvidence.objects.create(
            case=case or self.case,
            uploaded_by=self.users["owner"],
            sender=self.person,
            recipient=self.person,
            title="Flight",
            occurred_at=datetime(2026, 4, 3, 1, tzinfo=UTC),
            body=text,
        )

    def count(
        self,
        question="How many messages mention the airport?",
        *,
        total=0,
        related=None,
    ):
        term, kind = count_terms(question)
        count = {
            "query": term,
            "record_type": kind,
            "body_only": kind == "text-message",
            "records": total,
            "occurrences": total,
            "missing": 0,
            "partial_extractions": 0,
            "complete": True,
        }
        answer = empty_answer(count_summary(count))
        owner = self.users["owner"]
        turn = ChatTurn.objects.create(
            case=self.case,
            chat=EvidenceChat.objects.create(
                case=self.case, created_by=owner, title="Trip"
            ),
            asked_by=owner,
            ordinal=1,
            submission_id=uuid4(),
            question=question,
            status="complete",
            mode="ordinary",
            answer=answer,
            plan={
                "exact_count": count,
                "count_revision": exact.source_revision(
                    self.case, body_only=count["body_only"]
                ),
                "timezone": "America/Toronto",
                "agent_version": 1,
                "coverage": {"search_index": "queued"},
                "search_preparing": True,
                "related_unverified": True,
                "count_cursor": "nonportable",
            },
        )
        if related:
            locator = next(
                loc
                for loc in corpus.discover(self.case, False)
                if loc["pk"] == str(related.pk)
            )
            source_row(turn, locator, "context").save()
            turn.answer["related"] = [
                {
                    "key": locator["key"],
                    "start": 0,
                    "end": len(related.body),
                    "quote": related.body,
                }
            ]
            turn.save(update_fields=["answer"])
        return turn

    def restore(self, graph, *, name="Imported case"):
        self.case.delete()
        with transaction.atomic():
            return insert(graph, self.users["outsider"], name, {})

    def annotate(self, turn):
        return ImportantNote.objects.create(
            item=ImportantItem.objects.create(case=self.case, chat_turn=turn),
            author=self.users["owner"],
            body="Visit the café to confirm.",
        )

    def test_note_citation_and_later_count_survive_two_transfers(self):
        self.text()
        question = "How many records mention café?"
        first = self.count(question, total=1)
        note = self.annotate(first)
        later = self.count(question, total=2)
        found = read_annotation(self.case, "note", note.pk, 0, 1600)
        citation = {
            "key": found.locator["key"],
            "quote": note.body,
            "start": 0,
            "end": len(note.body),
        }
        reply = ChatTurn.objects.create(
            case=self.case,
            chat=first.chat,
            asked_by=self.users["owner"],
            ordinal=2,
            question="What did the investigator suggest?",
            status="complete",
            submission_id=uuid4(),
            answer={"claims": [{"text": "A follow-up.", "citations": [citation]}]},
        )
        source_row(reply, found.locator, "context").save()
        with (
            DiskRecords.open(1024**2) as disk,
            patch("core.case_search.hosted.search") as remote,
        ):
            for records, name in (
                (None, "Renamed destination"),
                (disk, "Another destination"),
            ):
                graph, _ = capture(self.case, records=records)
                self.assertEqual(graph["available_count_annotations"], [str(first.pk)])
                self.assertCountEqual(
                    graph["available_replies"], [str(reply.pk), str(later.pk)]
                )
                previous = first.plan["count_revision"]
                self.case = self.restore(graph, name=name)
                for turn in (first, later, reply):
                    turn.refresh_from_db()
                self.assertNotEqual(first.plan["count_revision"], previous)
                self.assertEqual(
                    first.plan["count_revision"],
                    exact.source_revision(self.case, notes_through=first.created_at),
                )
                self.assertFalse(services.reply_available(first))
                self.assertTrue(services.reply_available(first, for_annotation=True))
                self.assertTrue(services.reply_available(later))
                self.assertEqual(
                    services.inspect_turn(reply)["claims"][0]["citations"][0]["quote"],
                    note.body,
                )
                result = exact.search(self.case, self.users["outsider"], "café")
                self.assertEqual((result.records, result.occurrences), (2, 2))
            remote.assert_not_called()

    def test_message_count_notes_are_ready_before_later_case_wide_counts(self):
        first = self.count()
        self.annotate(first)
        later = self.count("How many records mention café?", total=1)
        graph, _ = capture(self.case)
        self.assertNotIn("available_count_annotations", graph)
        with patch(
            "cases.transfer_counts.exact.search", wraps=exact.search
        ) as searches:
            self.restore(graph)
            self.assertEqual(searches.call_count, 2)
        for turn in (first, later):
            turn.refresh_from_db()
            self.assertTrue(services.reply_available(turn))

    def test_annotated_count_rejects_new_non_note_evidence_and_forged_eligibility(self):
        self.text()
        turn = self.count("How many records mention café?", total=1)
        self.annotate(turn)
        self.text()
        graph, _ = capture(self.case)
        self.assertNotIn("available_count_annotations", graph)
        graph["available_count_annotations"] = [str(turn.pk)]
        self.restore(graph)
        turn.refresh_from_db()
        self.assertIsNone(turn.plan["count_revision"])
        self.assertFalse(services.reply_available(turn, for_annotation=True))

    def test_annotation_verifies_original_even_when_unchanged_total_matches(self):
        source = self.text()
        turn = self.count("How many records mention volcano?")
        locator = next(
            loc
            for loc in corpus.discover(self.case, False)
            if loc["pk"] == str(source.pk)
        )
        source_row(turn, locator, "context").save()
        self.annotate(turn)
        set_evidence_archive(
            self.users["owner"], self.case.pk, "text", source.pk, archived=True
        )
        graph, _ = capture(self.case)
        graph["available_count_annotations"] = [str(turn.pk)]
        restored = self.restore(graph)
        turn.refresh_from_db()
        self.assertIsNone(turn.plan["count_revision"])
        self.assertFalse(services.reply_available(turn))
        self.assertFalse(services.reply_available(turn, for_annotation=True))
        self.assertFalse(
            exact.search(restored, self.users["outsider"], "Visit the café").hits
        )

    def test_forged_current_list_cannot_publish_a_tally_unchanged_by_a_note(self):
        turn = self.count("How many records mention volcano?")
        self.annotate(turn)
        graph, _ = capture(self.case)
        graph["available_replies"] = graph.pop("available_count_annotations")
        self.restore(graph)
        turn.refresh_from_db()
        self.assertFalse(services.reply_available(turn))
        self.assertIsNone(turn.plan["count_revision"])

    def test_annotation_inventory_cannot_show_a_current_total(self):
        turn = self.count("How many records mention café?")
        graph, _ = capture(self.case)
        self.assertNotIn("available_count_annotations", graph)
        for value in ([str(turn.pk)], [str(uuid4())], [1], "wrong"):
            graph["available_count_annotations"] = value
            with self.assertRaises(GraphError):
                validate(graph)
        graph["available_replies"] = []
        graph["available_count_annotations"] = [str(turn.pk)]
        self.restore(graph)
        turn.refresh_from_db()
        self.assertFalse(services.reply_available(turn))
        self.assertFalse(services.reply_available(turn, for_annotation=True))

    def test_stale_zero_hits_stay_withheld_and_current_counts_rebind(self):
        stale = self.count()
        self.message("Airport")
        current = self.count(total=1)
        zero = self.count("How many messages mention a gate?")
        self.assertFalse(services.reply_available(stale))
        self.assertTrue(services.reply_available(zero))
        graph, _ = capture(self.case)
        self.assertCountEqual(
            graph["available_replies"], [str(current.pk), str(zero.pk)]
        )
        for row in graph["records"]["core.chatturn"]:
            self.assertNotIn("count_cursor", row["plan"])
        restored = self.restore(graph)
        for turn in (stale, current, zero):
            turn.refresh_from_db()
        self.assertFalse(services.reply_available(stale))
        self.assertIsNone(stale.plan["count_revision"])
        for turn in (current, zero):
            self.assertTrue(services.reply_available(turn))
            self.assertEqual(
                turn.plan["count_revision"],
                exact.source_revision(restored, body_only=True),
            )
        reexported, _ = capture(restored)
        self.assertEqual(graph["available_replies"], reexported["available_replies"])
        self.message("Gate", case=restored)
        self.assertFalse(services.reply_available(zero))
        self.assertFalse(services.reply_available(current))

    def test_disk_import_preserves_count_scope_coverage_and_citations(self):
        nearby = self.message("Terminal three")
        turn = self.count(
            "How many messages mention the airport? on:2026-04-02", related=nearby
        )
        with DiskRecords.open(1024**2) as records:
            graph, _ = capture(self.case, records=records)
            with patch("core.case_search.hosted.search") as remote:
                restored = self.restore(graph)
                remote.assert_not_called()
        turn.refresh_from_db()
        self.assertEqual(
            services.inspect_turn(turn)["related"][0]["quote"], nearby.body
        )
        self.assertTrue(turn.plan["search_preparing"])
        self.assertTrue(turn.plan["related_unverified"])
        self.assertEqual(turn.plan["coverage"], {"search_index": "queued"})
        self.login("outsider")
        response = self.client.get(
            reverse("core:chat:reply", args=[restored.pk, turn.chat_id, turn.pk])
        )
        self.assertContains(response, "0 matching messages")
        self.assertContains(response, nearby.body)
        query = response.context["row"]["count"]["url"]
        for value in (
            "q=airport",
            "type=text-message",
            "body_only=1",
            "local_only=1",
            "start=2026-04-02",
            "end=2026-04-02",
            "timezone=America%2FToronto",
            "revision=",
        ):
            self.assertIn(value, query)
        self.assertFalse(self.client.get(query).context["exact"].stale)

    def test_unavailable_search_remains_a_no_total_reply_without_a_recount(self):
        turn = self.count()
        saved = turn.plan["exact_count"]
        for field in (
            "records",
            "occurrences",
            "partial_extractions",
            "missing",
            "complete",
        ):
            del saved[field]
        turn.plan.update(exact_unavailable=True, related_unavailable=True)
        turn.answer = empty_answer(count_summary(saved))
        turn.save(update_fields=["plan", "answer"])
        graph, _ = capture(self.case)
        with patch("cases.transfer_counts.exact.search") as search:
            self.restore(graph)
            search.assert_not_called()
        turn.refresh_from_db()
        self.assertTrue(turn.plan["exact_unavailable"])
        self.assertTrue(turn.plan["related_unavailable"])
        self.assertNotIn("records", turn.plan["exact_count"])
        self.assertIn(
            "No count could be verified", services.inspect_turn(turn)["summary"]
        )

    def test_related_passage_cannot_be_substituted_at_the_same_offsets(self):
        self.count(related=self.message("Gate A"))
        graph, _ = capture(self.case)
        graph["records"]["core.chatturn"][0]["answer"]["related"][0]["quote"] = "Gate B"
        with self.assertRaisesMessage(GraphError, "changed availability"):
            self.restore(graph)

    def test_rejects_malformed_scope_false_totals_and_related_citations(self):
        self.count(related=self.message("Terminal three"))
        graph, _ = capture(self.case)
        for key, value in (
            ("query", "a different term"),
            ("record_type", "document"),
            ("body_only", 1),
            ("records", True),
            ("occurrences", -1),
            ("partial_extractions", "none"),
            ("complete", False),
            ("private", "token"),
        ):
            changed = deepcopy(graph)
            changed["records"]["core.chatturn"][0]["plan"]["exact_count"][key] = value
            with self.subTest(field=key), self.assertRaises(GraphError):
                validate(changed)
        for key, value in (
            ("count_revision", 123),
            ("timezone", "Unknown/Zone"),
            ("related_unavailable", "no"),
            ("related_unverified", 1),
        ):
            changed = deepcopy(graph)
            changed["records"]["core.chatturn"][0]["plan"][key] = value
            with self.subTest(field=key), self.assertRaises(GraphError):
                validate(changed)
        for key, value in (
            ("key", []),
            ("quote", "wrong length"),
            ("start", False),
            ("end", -1),
        ):
            changed = deepcopy(graph)
            changed["records"]["core.chatturn"][0]["answer"]["related"][0][key] = value
            with self.subTest(field=key), self.assertRaises(GraphError):
                validate(changed)
        graph["records"]["core.chatturn"][0]["answer"]["summary"] = (
            "99 matching messages"
        )
        with self.assertRaises(GraphError):
            validate(graph)

    def test_manifest_cannot_turn_a_stale_count_into_a_verified_total(self):
        stale = self.count()
        self.message("Airport")
        graph, _ = capture(self.case)
        graph["available_replies"].append(str(stale.pk))
        self.restore(graph)
        stale.refresh_from_db()
        self.assertFalse(services.reply_available(stale))

    def test_repeated_scopes_share_one_recount_and_budget_never_implies_zero(self):
        same = [self.count(), self.count()]
        other = self.count("How many documents mention a gate?")
        graph, _ = capture(self.case)
        with (
            patch("cases.transfer_counts.MAX_SCOPES", 1),
            patch("cases.transfer_counts.exact.search", wraps=exact.search) as search,
        ):
            self.restore(graph)
            self.assertEqual(search.call_count, 1)
        for turn in same:
            turn.refresh_from_db()
            self.assertTrue(services.reply_available(turn))
        other.refresh_from_db()
        self.assertFalse(services.reply_available(other))
