"""Case and source access for the shared chat and Important readers."""

import re
from datetime import timedelta
from html import unescape
from unittest.mock import patch
from uuid import uuid4

from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from core.analysis.errors import AnalysisError
from core.evidence_chat import ai, corpus
from core.models import ChatSource, ChatTurn, EvidenceChat, ImportantItem
from core.tests.testing import EvidenceViewTestMixin
from people.models import Person
from phone.models import TextMessageEvidence


class ChatViewTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(
            patch.object(
                ai,
                "turn_execution",
                return_value=(
                    {
                        "location": "external",
                        "backend": "gateway",
                        "provider": "workers-ai",
                        "model": "@cf/mock/synthetic",
                    },
                    "revision",
                ),
            )
        )
        self.login("editor")
        self.index = reverse("core:chat:list", args=[self.case.pk])
        self.form_data = {
            "question": "When did the pickup move?",
            "route": self.client.get(self.index).context["route_token"],
            "submission_id": uuid4(),
        }

    def _ask(self):
        self.assertEqual(self.client.post(self.index, self.form_data).status_code, 302)
        return ChatTurn.objects.get(submission_id=self.form_data["submission_id"])

    def test_interrupted_legacy_literal_review_explains_why_to_ask_again(self):
        self.form_data["question"] = 'Find all records that mention "Sam".'
        turn = self._ask()
        ChatTurn.objects.filter(pk=turn.pk).update(
            status="failed",
            mode="full",
            error_code="chat_agent_unavailable",
            plan=turn.plan | {"review_version": 3, "literal": "Sam"},
        )
        reply = self.client.get(
            reverse("core:chat:reply", args=[self.case.pk, turn.chat_id, turn.pk])
        )
        self.assertContains(reply, "This review used earlier literal matching rules.")
        self.assertContains(reply, "Ask again")
        self.assertNotContains(reply, "Retry question")

    def test_failed_question_retry_and_ask_again_follow_current_chat(self):
        self.form_data["review"] = "text-message"
        turn = self._ask()
        ChatTurn.objects.filter(pk=turn.pk).update(status="failed")
        args = [self.case.pk, turn.chat_id, turn.pk]
        reply = reverse("core:chat:reply", args=args)
        retry = reverse("core:chat:retry", args=args)
        thread = reverse("core:chat:detail", args=args[:2])
        processing = reverse("core:analysis:processing", args=args[:1])
        latest = self.client.get(reply)
        self.assertContains(latest, "Retry question")
        self.assertEqual(self.client.get(processing).context["failed_count"], 1)
        route = {"route": latest.context["route_token"]}
        self.assertEqual(self.client.post(retry, route).status_code, 302)
        turn.refresh_from_db()
        self.assertEqual(turn.status, "queued")
        ChatTurn.objects.filter(pk=turn.pk).update(status="failed")
        followup = self.form_data | {
            "question": "Another question?",
            "submission_id": uuid4(),
        }
        self.assertEqual(self.client.post(thread, followup).status_code, 302)
        busy = self.client.get(reply)
        self.assertNotContains(busy, "Retry question")
        self.assertNotContains(busy, "Ask again")
        self.assertEqual(self.client.post(retry, route).status_code, 302)
        turn.refresh_from_db()
        self.assertEqual(turn.status, "failed")
        ChatTurn.objects.filter(submission_id=followup["submission_id"]).update(
            status="complete"
        )
        previous = self.client.get(reply)
        self.assertNotContains(previous, "Retry question")
        self.assertContains(previous, "Ask again")
        self.assertEqual(self.client.get(processing).context["failed_count"], 0)
        history = self.client.get(processing, {"outcome": "failed"})
        self.assertContains(history, reply)
        prepared = self.client.get(thread, {"again": turn.pk})
        self.assertEqual(prepared.context["form"].initial["question"], turn.question)
        self.assertEqual(ChatTurn.objects.count(), 2)
        self.login("viewer")
        self.assertNotContains(self.client.get(reply), "Ask again")
        self.assertEqual(self.client.post(retry, route).status_code, 403)

    def test_retry_requires_unchanged_settings_and_an_eligible_requester(self):
        turn = self._ask()
        ChatTurn.objects.filter(pk=turn.pk).update(status="failed")
        args = [self.case.pk, turn.chat_id, turn.pk]
        reply = reverse("core:chat:reply", args=args)
        retry = reverse("core:chat:retry", args=args)
        self.login("owner")
        route = {"route": self.client.get(reply).context["route_token"]}
        with patch.object(
            ai, "turn_execution", return_value=(turn.execution, "changed")
        ):
            changed = self.client.get(reply)
            self.assertNotContains(changed, "Retry question")
            self.assertContains(changed, "Ask again")
            self.client.post(retry, route)
        CaseMembership.objects.filter(case=self.case, user=turn.asked_by).delete()
        revoked = self.client.get(reply)
        self.assertNotContains(revoked, "Retry question")
        self.assertContains(revoked, "Ask again")
        self.client.post(retry, route)
        turn.refresh_from_db()
        self.assertEqual(turn.status, "failed")

    def test_wider_review_prefills_a_verified_question_and_waits_for_send(self):
        turn = self._ask()
        answer = {"clarification": "Please choose a scope."}
        ChatTurn.objects.filter(pk=turn.pk).update(
            status="complete",
            mode="clarification",
            plan={"stop_reason": "review_intent_required"},
            answer=answer,
        )
        url = reverse("core:chat:detail", args=[self.case.pk, turn.chat_id])
        with patch("core.evidence_chat.services.inspect_turn", return_value=answer):
            prepared = self.client.get(url, {"wider": turn.pk})
            self.assertContains(prepared, "Prepare a full review")
            self.assertEqual(
                prepared.context["form"].initial["question"], turn.question
            )
            self.assertEqual(prepared.context["form"].initial["review"], "all")
            self.assertEqual(ChatTurn.objects.count(), 1)
        post = self.form_data | {"submission_id": uuid4(), "review": "all"}
        self.assertEqual(self.client.post(url, post).status_code, 302)
        self.assertEqual(
            ChatTurn.objects.get(submission_id=post["submission_id"]).question,
            "Full review: " + turn.question,
        )

    def test_message_review_never_widens_an_explicit_scope(self):
        self.form_data.update(
            question="Review all messages: Compare accounts.", review="all"
        )
        response = self.client.post(self.index, self.form_data)
        self.assertContains(response, "Choose the same review scope")
        self.assertFalse(ChatTurn.objects.exists())
        self.form_data.update(question="Compare accounts.", review="text-message")
        self.assertEqual(self._ask().question, "Review all messages: Compare accounts.")

    def test_case_chat_is_shared_current_and_duplicate_safe(self):
        turn = self._ask()
        self._ask()
        self.assertEqual(ChatTurn.objects.count(), 1)
        url = reverse("core:chat:detail", args=[self.case.pk, turn.chat_id])
        self.login("viewer")
        self.assertContains(self.client.get(self.index), turn.question)
        self.assertContains(self.client.get(url), "Queued")
        self.assertNotContains(self.client.get(url), 'name="question"')
        self.assertEqual(self.client.post(url, self.form_data).status_code, 403)
        self.login("owner")
        foreign = reverse("core:chat:detail", args=[self.case.pk, uuid4()])
        self.assertEqual(self.client.get(foreign).status_code, 404)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        self.login("editor")
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(self.index, self.form_data).status_code, 404)

    def test_viewer_reads_saved_selection_without_locking_the_case(self):
        turn = self._ask()
        ChatTurn.objects.filter(pk=turn.pk).update(
            status=ChatTurn.Status.COMPLETE,
            plan={"recorded_selection": {"snapshot": str(turn.pk)}},
        )
        self.login("viewer")
        url = reverse("core:chat:selection", args=(self.case.pk, turn.chat_id, turn.pk))
        with (
            patch("core.evidence_chat.services.inspect_turn", return_value={}),
            CaptureQueriesContext(connection) as queries,
        ):
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertFalse(any("FOR UPDATE" in query["sql"] for query in queries))

    def test_starters_prefill_an_editable_draft_only_in_their_context(self):
        start = self.client.get(self.index, {"starter": "find"}).context
        self.assertEqual(
            [item.key for item in start["question_starters"]],
            ["find", "timeline", "compare"],
        )
        self.assertEqual(
            start["form"]["question"].value(), start["question_starters"][0].question
        )
        unknown = self.client.get(self.index, {"starter": "context"}).context
        self.assertIsNone(unknown["form"]["question"].value())
        self.assertFalse(EvidenceChat.objects.exists())
        invalid = self.client.post(
            self.index + "?starter=find", self.form_data | {"route": "stale"}
        )
        self.assertEqual(
            invalid.context["form"]["question"].value(), self.form_data["question"]
        )
        turn = self._ask()
        detail = reverse("core:chat:detail", args=[self.case.pk, turn.chat_id])
        pending = self.client.get(detail, {"starter": "context"}).context
        self.assertNotIn("question_starters", pending)
        self.assertIsNone(pending["form"]["question"].value())
        ChatTurn.objects.filter(pk=turn.pk).update(status=ChatTurn.Status.COMPLETE)
        follow_up = self.client.get(detail, {"starter": "context"}).context
        self.assertEqual(
            [item.key for item in follow_up["question_starters"]],
            ["context", "uncertainty"],
        )
        self.assertEqual(
            follow_up["form"]["question"].value(),
            follow_up["question_starters"][0].question,
        )
        with patch.object(
            ai,
            "turn_execution",
            side_effect=AnalysisError("external_processing_not_approved"),
        ):
            unavailable = self.client.get(detail, {"starter": "context"}).context
        self.assertNotIn("question_starters", unavailable)
        self.assertIsNone(unavailable["form"]["question"].value())
        self.login("viewer")
        viewer = self.client.get(detail, {"starter": "context"}).context
        self.assertNotIn("form", viewer)
        self.assertNotIn("question_starters", viewer)
        self.assertEqual(ChatTurn.objects.count(), 1)

    def test_reply_returns_to_actual_transcript_page_with_ordinal_gaps(self):
        turn = self._ask()
        turns = ChatTurn.objects.bulk_create(
            ChatTurn(
                case=self.case,
                chat_id=turn.chat_id,
                asked_by=self.users["editor"],
                ordinal=ordinal,
                question=f"Follow-up {ordinal}",
                submission_id=uuid4(),
                status=ChatTurn.Status.COMPLETE,
            )
            for ordinal in range(20, 30)
        )
        for target, page in ((turns[-2], 1), (turns[-1], 2)):
            reply = reverse(
                "core:chat:reply", args=[self.case.pk, turn.chat_id, target.pk]
            )
            expected = reverse(
                "core:chat:detail",
                args=[self.case.pk, turn.chat_id],
                query={"page": page},
                fragment=f"turn-{target.pk}",
            )
            self.assertEqual(
                self.client.get(reply).context["conversation_url"], expected
            )

    def test_new_questions_use_active_evidence_even_with_an_old_form(self):
        self.assertNotContains(self.client.get(self.index), 'name="include_archived"')
        stale_form = self.form_data | {"include_archived": "on"}
        self.assertEqual(self.client.post(self.index, stale_form).status_code, 302)
        first = ChatTurn.objects.get(submission_id=stale_form["submission_id"])
        self.assertFalse(first.include_archived)

        first.status = ChatTurn.Status.COMPLETE
        first.include_archived = True
        first.save(update_fields=("status", "include_archived"))
        detail_url = reverse("core:chat:detail", args=[self.case.pk, first.chat_id])
        detail = self.client.get(detail_url)
        self.assertNotContains(detail, 'name="include_archived"')
        self.assertContains(detail, "Active and archived evidence")
        follow_up = stale_form | {
            "submission_id": uuid4(),
            "question": "Which source records the change?",
        }
        self.assertEqual(self.client.post(detail_url, follow_up).status_code, 302)
        second = ChatTurn.objects.get(submission_id=follow_up["submission_id"])
        self.assertEqual(second.chat_id, first.chat_id)
        self.assertFalse(second.include_archived)

    def test_detail_recent_chats_are_bounded_case_scoped_and_lazy(self):
        in_case = EvidenceChat.objects.bulk_create(
            EvidenceChat(
                case=self.case, created_by=self.users["owner"], title=f"Chat {i}"
            )
            for i in range(11)
        )
        foreign = EvidenceChat.objects.create(
            case=self.other_case,
            created_by=self.users["outsider"],
            title="Unrelated case chat",
        )
        turns = ChatTurn.objects.bulk_create(
            ChatTurn(
                case=chat.case,
                chat=chat,
                asked_by=chat.created_by,
                ordinal=1,
                question=chat.title,
                submission_id=uuid4(),
            )
            for chat in [*in_case, foreign]
        )
        now = timezone.now()
        for i, turn in enumerate(turns):
            turn.created_at = now + timedelta(minutes=i)
        ChatTurn.objects.bulk_update(turns, ["created_at"])
        older_turn = ChatTurn.objects.create(
            case=self.case,
            chat=in_case[-1],
            asked_by=self.users["owner"],
            ordinal=2,
            question="A turn with an older creation timestamp",
            submission_id=uuid4(),
            status="complete",
        )
        foreign_turn = ChatTurn.objects.create(
            case=self.other_case,
            chat=in_case[0],
            asked_by=self.users["outsider"],
            ordinal=2,
            question="Do not account for a cross-case turn",
            submission_id=uuid4(),
            status="complete",
        )
        ChatTurn.objects.filter(pk=older_turn.pk).update(created_at=now)
        ChatTurn.objects.filter(pk=foreign_turn.pk).update(
            created_at=now + timedelta(hours=1)
        )

        self.login("viewer")
        with CaptureQueriesContext(connection) as queries:
            index = self.client.get(self.index)
        self.assertEqual(list(index.context["page_obj"]), list(reversed(in_case)))
        count_queries = [
            query["sql"]
            for query in queries
            if "COUNT(*)" in query["sql"] and "core_evidencechat" in query["sql"]
        ]
        self.assertEqual(len(count_queries), 1)
        self.assertNotIn("core_chatturn", count_queries[0])
        url = reverse("core:chat:detail", args=[self.case.pk, in_case[-1].pk])
        full = self.client.get(url)
        self.assertEqual(
            list(full.context["recent_chats"]), list(reversed(in_case[1:]))
        )
        older_url = reverse("core:chat:detail", args=[self.case.pk, in_case[0].pk])
        older = self.client.get(older_url)
        self.assertContains(
            older, f'href="{older_url}#latest-turn" aria-current="page"'
        )
        with CaptureQueriesContext(connection) as queries:
            partial = self.client.get(url, headers={"X-Pandect-Live": "1"})
        self.assertEqual(partial.headers["X-Pandect-Live"], "1")
        self.assertFalse(any("last_asked_at" in query["sql"] for query in queries))

    def test_current_destination_and_form_errors_retain_question(self):
        with patch(
            "core.evidence_chat.ai.turn_execution",
            side_effect=AnalysisError("external_processing_not_approved"),
        ):
            response = self.client.post(self.index, self.form_data)
        self.assertContains(response, self.form_data["question"])
        self.assertContains(response, "Review the current setting")
        self.assertFalse(ChatTurn.objects.exists())
        altered = self.form_data | {"route": "unseen"}
        response = self.client.post(self.index, altered)
        self.assertContains(response, "processing destination changed")
        self.assertEqual(
            response.context["form"]["route"].value(), self.form_data["route"]
        )
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.users["owner"])
        self.assertEqual(csrf_client.post(self.index, self.form_data).status_code, 403)

    def test_pending_chat_status_is_case_scoped_and_contains_only_progress(self):
        turn = self._ask()

        def snapshot(case):
            return self.client.get(
                reverse("cases:activity", args=(case.pk,)),
                {"chat": str(turn.chat_id)},
            ).json()

        self.login("owner")
        self.assertEqual(
            snapshot(self.case)["chat_progress"],
            [str(turn.pk), "queued", "", 0, 0, 0],
        )
        self.login("outsider")
        self.assertIsNone(snapshot(self.other_case)["chat_progress"])

    def test_direct_message_citation_returns_to_its_reply(self):
        source = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Dispatch message",
            body="The harbour gate was closed.",
            sender=self.person,
            recipient=Person.objects.create(case=self.case, first_name="Recipient"),
        )
        locator = next(
            row
            for row in corpus.discover(self.case, False)
            if row["pk"] == str(source.pk)
        )
        turn = self._ask()
        ChatSource.objects.create(
            case=self.case,
            turn=turn,
            key=locator["key"],
            record_key=locator["record_key"],
            locator=locator,
            evidence_id=source.pk,
            evidence_kind="text-message",
        )
        turn.status = ChatTurn.Status.COMPLETE
        turn.answer = {
            "claims": [
                {
                    "text": source.body,
                    "citations": [
                        {
                            "key": locator["key"],
                            "quote": source.body,
                            "start": 0,
                            "end": len(source.body),
                        }
                    ],
                }
            ]
        }
        turn.save(update_fields=["status", "answer"])
        reply = reverse("core:chat:reply", args=[self.case.pk, turn.chat_id, turn.pk])
        response = self.client.get(reply)
        match = re.search(r'href="([^"]+)" aria-label="Reference 1:', response.text)
        self.assertIsNotNone(match)
        reader = self.client.get(unescape(match[1]))
        self.assertEqual(reader.context["selected_message"].pk, source.pk)
        self.assertEqual(reader.context["citation_back_url"], reply)
        self.assertContains(reader, ">Back to reply</a>")

    def test_note_on_count_remains_readable_without_exposing_a_stale_total(self):
        from core.case_search import exact
        from core.evidence_chat.services import reply_available

        source = self.text()
        self.form_data["question"] = "How many records mention café?"
        turn = self._ask()
        turn.status = "complete"
        turn.plan["exact_count"] = {
            "query": "café",
            "record_type": "",
            "body_only": False,
            "records": 1,
            "occurrences": 1,
            "complete": True,
            "missing": 0,
        }
        turn.answer = {"summary": "1 matching record · 1 occurrence"}
        turn.save(update_fields=["status", "plan", "answer"])
        self.assertTrue(reply_available(turn))
        mark = reverse("core:important:mark_reply", args=[self.case.pk, turn.pk])
        self.assertEqual(self.client.post(mark, {"action": "mark"}).status_code, 302)
        saved = ImportantItem.objects.get(chat_turn=turn)
        notes = reverse("core:important:notes", args=[self.case.pk, saved.pk])
        note = "Visit the café to confirm."
        self.assertEqual(self.client.post(notes, {"body": note}).status_code, 302)
        self.assertContains(self.client.get(notes), note)
        self.assertFalse(reply_available(turn))
        reply = reverse("core:chat:reply", args=[self.case.pk, turn.chat_id, turn.pk])
        self.assertNotContains(self.client.get(reply), turn.answer["summary"])
        current = exact.search(self.case, self.users["owner"], "café")
        self.assertEqual((current.records, current.occurrences), (2, 2))
        self.client.post(self.url("archive", source))
        self.assertEqual(self.client.get(notes).status_code, 404)
        self.assertFalse(exact.search(self.case, self.users["owner"], note).hits)

    def test_marks_and_notes_validate_the_whole_reply(self):
        source = self.text()
        locator = next(
            row
            for row in corpus.discover(self.case, False)
            if row["evidence_id"] == str(source.pk)
        )
        turn = self._ask()
        ChatSource.objects.create(
            case=self.case,
            turn=turn,
            key=locator["key"],
            record_key=locator["record_key"],
            locator=locator,
            evidence_id=source.pk,
            evidence_kind="text",
        )
        turn.status = "complete"
        turn.include_archived = True
        turn.answer = {
            "claims": [
                {
                    "text": "A witness supplied the original.",
                    "citations": [
                        {
                            "key": locator["key"],
                            "quote": "Original",
                            "start": 0,
                            "end": 8,
                        }
                    ],
                }
            ]
        }
        turn.save(update_fields=("status", "include_archived", "answer"))
        reply = reverse("core:chat:reply", args=[self.case.pk, turn.chat_id, turn.pk])
        mark = reverse("core:important:mark_reply", args=[self.case.pk, turn.pk])
        important = reverse("core:important:list", args=[self.case.pk])
        response = self.client.get(reply)
        self.assertContains(response, "Reference 1")
        handoff = re.search(
            r'href="([^"]+)">Use original in a case brief</a>', response.text
        )
        self.assertIsNotNone(handoff)
        selected = self.client.get(unescape(handoff[1]))
        self.assertContains(selected, "Start a new brief")
        self.assertNotContains(selected, "A witness supplied the original.")
        follow_up = re.search(
            r'href="([^"]+)">Start a follow-up from this original</a>', response.text
        )
        self.assertIsNotNone(follow_up)
        gap = self.client.get(unescape(follow_up[1]), follow=True)
        self.assertContains(gap, "Create follow-up")
        self.assertNotContains(gap, "A witness supplied the original.")
        match = re.search(r'href="([^"]+)" aria-label="Reference 1:', response.text)
        self.assertIsNotNone(match)
        original_url = unescape(match[1])
        original = self.client.get(original_url)
        self.assertContains(
            original,
            '<mark id="cited-passage" tabindex="-1">Original</mark>',
            html=True,
        )
        self.assertEqual(original.context["citation_back_url"], reply)
        marked = self.client.post(
            original.context["important_action_url"],
            {
                "action": "mark",
                "reader_return": original.context["important_reader_return"],
            },
        )
        self.assertEqual(marked["Location"], original_url)
        self.assertRedirects(self.client.post(mark, {"action": "mark"}), reply)
        saved = ImportantItem.objects.get(chat_turn=turn)
        notes = reverse("core:important:notes", args=[self.case.pk, saved.pk])
        self.assertEqual(
            self.client.post(
                notes, {"body": "Private working annotation."}
            ).status_code,
            302,
        )
        self.login("viewer")
        self.assertContains(self.client.get(important), "Evidence chat reply")
        self.assertContains(self.client.get(notes), "Private working annotation.")
        self.assertEqual(self.client.post(mark, {"action": "unmark"}).status_code, 403)
        self.login("owner")
        self.client.post(self.url("archive", source))
        self.assertContains(self.client.get(reply), "Reply unavailable")
        self.assertNotContains(self.client.get(reply), "A witness supplied")
        self.assertEqual(self.client.get(notes).status_code, 404)
        self.client.post(self.url("restore", source))
        self.assertContains(self.client.get(reply), "Reference 1")
        self.assertContains(self.client.get(notes), "Private working annotation.")
        source.__class__.objects.filter(pk=source.pk).update(
            body="Unavailable source version."
        )
        self.assertContains(self.client.get(reply), "Reply unavailable")
        self.assertNotContains(self.client.get(reply), "A witness supplied")
        self.assertNotContains(self.client.get(important), turn.question)
        self.assertEqual(self.client.get(notes).status_code, 404)
