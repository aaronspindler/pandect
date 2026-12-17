"""Evidence deletion includes indirect search citations and passage receipts."""

from datetime import timedelta
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone

from core.case_search import annotations
from core.case_search.tests.fixtures import indexed
from core.evidence.deletion import execute_deletion, plan_deletion, plan_deletions
from core.evidence.deletion_plan import CASE_CONFLICT
from core.evidence_chat.checkpoints import source_row
from core.models import (
    AnalysisResult,
    AnalysisReview,
    AnalysisRun,
    ChatTurn,
    EvidenceChat,
    HostedSearchItem,
    ImportantItem,
    ImportantNote,
)
from core.tests.testing import EvidenceTestMixin
from people.models import Person
from phone.models import TextMessageEvidence


class SearchDeletionTests(EvidenceTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.owner.is_superuser = True
        self.original = self.create_evidence()

    def note(self, **target):
        item = ImportantItem.objects.create(case=self.case, **target)
        return ImportantNote.objects.create(
            item=item, author=self.owner, body="Investigator annotation."
        )

    def turn(self, target=None, *, case=None, after=None):
        case = case or self.case
        turn = ChatTurn.objects.create(
            case=case,
            chat=after.chat
            if after
            else EvidenceChat.objects.create(
                case=case, title="Saved reply", created_by=case.owner
            ),
            ordinal=after.ordinal + 1 if after else 1,
            asked_by=case.owner,
            question="What is known?",
            submission_id=uuid4(),
            status="complete",
        )
        if target:
            surface = "note" if isinstance(target, ImportantNote) else "review"
            found = annotations.read(self.case, surface, target.pk, 0, 100)
            source_row(turn, found.locator, "context").save()
        return turn

    def test_reply_notes_cross_threads_and_invalidate_previous_confirmation(self):
        first = self.turn(self.note(evidence_kind="text", evidence_id=self.original.pk))
        followup = self.turn(after=first)
        unrelated = self.turn()
        next_thread = self.turn(self.note(chat_turn=followup), after=unrelated)
        last_note = self.note(chat_turn=next_thread)
        old = plan_deletion(self.original, "text").revision(self.owner)
        last_thread = self.turn(last_note)
        final = self.turn(after=last_thread)
        plan = plan_deletion(self.original, "text")
        self.assertFalse(plan.blocker)
        self.assertFalse(plan.matches(old, self.owner))
        turns = {
            row["id"]
            for row in plan.entries
            if row["type"] == "Evidence chat question and reply"
        }
        self.assertEqual(
            turns,
            {
                str(turn.pk)
                for turn in (first, followup, next_thread, last_thread, final)
            },
        )
        execute_deletion(plan, self.owner)
        self.assertEqual(ChatTurn.objects.get().pk, unrelated.pk)
        self.assertEqual(EvidenceChat.objects.get().pk, unrelated.chat_id)
        self.assertFalse(ImportantNote.objects.exists())

    def test_cross_case_reply_note_blocks_the_entire_inventory(self):
        first = self.turn(self.note(evidence_kind="text", evidence_id=self.original.pk))
        foreign = self.turn(self.note(chat_turn=first), case=self.other_case)
        plan = plan_deletion(self.original, "text")
        self.assertEqual(plan.blocker, CASE_CONFLICT)
        self.assertFalse(plan.entries)
        self.assertTrue(ChatTurn.objects.filter(pk=foreign.pk).exists())

    def test_review_and_note_passages_are_included_before_removal(self):
        note = self.note(evidence_kind="text", evidence_id=self.original.pk)
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.owner,
            operation="entities",
            method_version="1",
            status="complete",
            inputs=[
                {
                    "id": str(self.original.pk),
                    "kind": "text",
                    "evidence_id": str(self.original.pk),
                }
            ],
        )
        result = AnalysisResult.objects.create(case=self.case, run=run)
        review = AnalysisReview.objects.create(
            case=self.case,
            result=result,
            reviewed_by=self.owner,
            decision="unresolved",
            comment="Check source.",
        )
        reply = self.turn(review)
        with indexed(self.case, [("review", "", review.pk), ("note", "", note.pk)]):
            plan = plan_deletion(self.original, "text")
            self.assertFalse(plan.blocker)
            self.assertIn(str(reply.pk), {row["id"] for row in plan.entries})
            removals = {
                row["id"]
                for row in plan.entries
                if row["action"] == "Queue hosted removal"
            }
            self.assertEqual(len(removals), 2)
            execute_deletion(plan, self.owner)
            self.assertEqual(
                removals,
                {
                    str(pk)
                    for pk in HostedSearchItem.objects.filter(
                        status="delete"
                    ).values_list("pk", flat=True)
                },
            )

    def test_deleting_a_neighbor_preserves_unchanged_dense_passages(self):
        from core.case_search import conversations, indexing, material

        recipient = Person.objects.create(case=self.case, first_name="Recipient")
        start = (timezone.now() - timedelta(hours=1)).replace(minute=1, second=0)
        messages = [
            self.create_evidence(
                TextMessageEvidence,
                recipient=recipient,
                occurred_at=start + timedelta(minutes=minute),
                body=f"Message {minute}",
            )
            for minute in (*range(16), 25)
        ]
        with indexed(self.case, [(*conversations.MESSAGE, m.pk) for m in messages]):
            items = HostedSearchItem.objects.exclude(status="delete")
            index = items.first().source.index
            self.assertEqual(indexing.indexed_sources(index), 17)
            keep = set(
                items.exclude(source__source_key=messages[-1].pk).values_list(
                    "pk", flat=True
                )
            )
            plan = plan_deletion(messages[-1], "text-message")
            self.assertFalse(plan.blocker)
            execute_deletion(plan, self.owner)
            self.assertEqual(indexing.indexed_sources(index), 16)
            self.assertEqual({item.pk for item in items}, keep)
            for item in items:
                self.assertIsNotNone(material.current_upload(self.case, item))

    def test_deleting_either_message_withdraws_the_shared_passage_once(self):
        recipient = Person.objects.create(case=self.case, first_name="Recipient")
        start = (timezone.now() - timedelta(hours=1)).replace(minute=1, second=0)
        first, second = [
            self.create_evidence(
                TextMessageEvidence,
                recipient=recipient,
                occurred_at=start + timedelta(minutes=minute),
                body=f"Message {minute}",
            )
            for minute in (0, 1)
        ]
        with indexed(self.case, [("original", "text-message", first.pk)]):
            receipt = HostedSearchItem.objects.get()
            self.assertEqual(receipt.source.source_key, first.pk)
            for selection in ([first, second], [second]):
                plan = plan_deletions(selection, "text-message")
                self.assertFalse(plan.blocker)
                self.assertEqual(
                    [
                        entry["id"]
                        for entry in plan.entries
                        if entry["action"] == "Queue hosted removal"
                    ],
                    [str(receipt.pk)],
                )
            execute_deletion(plan, self.owner)
            receipt.refresh_from_db()
            self.assertEqual(receipt.status, "delete")
            self.assertTrue(TextMessageEvidence.objects.filter(pk=first.pk).exists())
            self.assertFalse(TextMessageEvidence.objects.filter(pk=second.pk).exists())
