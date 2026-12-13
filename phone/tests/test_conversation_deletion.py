"""Admin conversation deletion reviews and removes only authorized material."""

import json
from unittest.mock import patch
from uuid import uuid4

from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.auth import get_user_model
from django.db.migrations.loader import MigrationLoader
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.tests.testing import verify_test_email
from cases.models import CaseMembership
from core.evidence import deletion
from core.evidence.deletion_plan import CASE_CONFLICT
from core.models import (
    AnalysisFinding,
    AnalysisFindingSource,
    AnalysisResult,
    AnalysisRun,
    CaseAnalysisBatch,
)
from core.models.task_delivery import TaskDelivery, TaskStatus
from core.task_delivery import execute_delivery
from core.tests.testing import EvidenceTestMixin
from document.models import DocumentEvidence
from people.models import Person
from phone.conversation_deletion import process_conversation_deletion
from phone.models import (
    CommunicationContext,
    ConversationDeletion,
    ConversationGrouping,
    ConversationGroupingRequest,
    ConversationPairRevision,
    ConversationSession,
    ConversationSessionMember,
    DailyConversationReport,
    TextMessageEvidence,
)


@override_settings(DEBUG=False)
class ConversationDeletionTests(EvidenceTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.operator = get_user_model().objects.create_superuser(
            username="operator", email="operator@example.test", password=None
        )
        verify_test_email(cls.operator)
        cls.membership = CaseMembership.objects.create(
            case=cls.case, user=cls.operator, role=CaseMembership.Role.VIEWER
        )
        cls.correspondent = Person.objects.create(
            case=cls.case, first_name="Synthetic correspondent"
        )

    def setUp(self):
        super().setUp()
        self.client.force_login(self.operator)

    def test_previous_web_schema_can_create_review(self):
        old_state = MigrationLoader(None).project_state(
            [("phone", "0029_merge_message_matches_and_conversation_deletion")]
        )
        previous_deletion = old_state.apps.get_model("phone", "ConversationDeletion")
        review = previous_deletion.objects.create(
            case_id=self.case.pk,
            actor_id=self.operator.pk,
            anchor_id=uuid4(),
            first_id=self.correspondent.pk,
            expires_at=timezone.now(),
        )
        self.assertEqual(ConversationDeletion.objects.get(pk=review.pk).target_kind, "")

    @staticmethod
    def deletion_url(message):
        return reverse(
            "admin:phone_textmessageevidence_delete_conversation", args=[message.pk]
        )

    def message(self, **values):
        return self.create_evidence(
            TextMessageEvidence, **({"recipient": self.correspondent} | values)
        )

    def group_message(self, source, row, **values):
        message = self.message(group_source=source, recipient=None, **values)
        context = CommunicationContext.objects.create(
            case=self.case,
            message=message,
            source_document=source,
            source_sha256=source.sha256,
            source_row=row,
            source_start=0,
            source_end=source.byte_size,
            parser_version="imessage-csv-v1",
            timezone="UTC",
            raw_sender="Synthetic group member",
        )
        return message, context

    def analysis_run(self, *messages, result=None):
        inputs = [
            {
                "id": str(uuid4()),
                "kind": "text-message",
                "evidence_id": str(message.pk),
                "sha256": message.sha256,
            }
            for message in messages
        ]
        return AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.operator,
            operation="content_events",
            inputs=inputs,
            parameters={"finding_refs": [{"result_id": str(result.pk)}]}
            if result
            else {},
        )

    def saved_grouping(self, message):
        first, second = sorted((message.sender_id, message.recipient_id))
        batch = CaseAnalysisBatch.objects.create(
            case=self.case, requested_by=self.owner
        )
        grouping = ConversationGrouping.objects.create(
            case=self.case,
            batch=batch,
            first_person_id=first,
            second_person_id=second,
            source_count=1,
            cursor={"time": None, "id": str(message.pk)},
        )
        request = ConversationGroupingRequest.objects.create(
            case=self.case, batch=batch, grouping=grouping
        )
        session = ConversationSession.objects.create(
            case=self.case,
            grouping=grouping,
            start_ordinal=1,
            message_count=1,
        )
        member = ConversationSessionMember.objects.create(
            case=self.case,
            session=session,
            message=message,
            ordinal=1,
            sha256=message.sha256,
        )
        pair = ConversationPairRevision.objects.get(
            case=self.case, first_person_id=first, second_person_id=second
        )
        report = DailyConversationReport.objects.create(
            case=self.case,
            pair=pair,
            day=timezone.now().date(),
            configuration="UTC:v1",
            digest="d" * 64,
            source_ids=[str(message.pk)],
            source_count=1,
            status=DailyConversationReport.Status.COMPLETE,
        )
        return grouping, request, session, member, report

    def deliver(self, status):
        delivery = TaskDelivery.objects.filter(
            task_path=process_conversation_deletion.module_path,
            status=TaskStatus.READY,
            args_kwargs__args__1=status,
        ).get()
        self.assertTrue(execute_delivery(delivery.pk))

    def review(self, message):
        response = self.client.post(self.deletion_url(message))
        self.assertEqual(response.status_code, 302)
        self.deliver("preparing")
        review = self.client.get(response.url)
        self.assertEqual(review.status_code, 200)
        job = review.context["job"]
        self.assertEqual(job.status, ConversationDeletion.Status.REVIEW, job.notice)
        return response.url, job.fingerprint

    def confirm(self, url, fingerprint):
        response = self.client.post(url, {"confirm": "yes", "fingerprint": fingerprint})
        self.assertEqual(response.status_code, 302)
        self.deliver("deleting")

    @staticmethod
    def still_exists(item):
        return type(item).objects.filter(pk=item.pk).exists()

    def test_large_direct_conversation_removes_both_directions_and_related_analysis(
        self,
    ):
        sent = [self.message() for _ in range(65)]
        reply = self.message(
            sender=self.correspondent,
            recipient=self.person,
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.operator,
        )
        unrelated = self.message(recipient=self.person)
        shared_result_run = self.analysis_run(sent[0], reply, unrelated)
        result = AnalysisResult.objects.create(case=self.case, run=shared_result_run)
        finding = AnalysisFinding.objects.create(
            case=self.case,
            result=result,
            item_index=0,
            label="Synthetic finding",
            search_text="Synthetic matching content",
        )
        link = AnalysisFindingSource.objects.create(
            case=self.case,
            finding=finding,
            source_id=shared_result_run.inputs[0]["id"],
            kind="text-message",
            evidence_id=sent[0].pk,
            source_sha256=sent[0].sha256,
        )
        downstream = self.analysis_run(unrelated, result=result)
        separate_run = self.analysis_run(unrelated)
        grouping_records = self.saved_grouping(sent[0])
        removed = [
            *sent,
            reply,
            shared_result_run,
            result,
            finding,
            link,
            downstream,
            *grouping_records,
        ]

        change = self.client.get(
            reverse("admin:phone_textmessageevidence_change", args=[sent[0].pk])
        )
        self.assertContains(change, self.deletion_url(sent[0]))
        response = self.client.get(self.deletion_url(sent[0]))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            TaskDelivery.objects.filter(
                task_path=process_conversation_deletion.module_path
            ).exists()
        )

        with patch.object(deletion, "DELETION_ROW_LIMIT", 64):
            url, fingerprint = self.review(sent[0])
            manifest = self.client.get(url, {"download": "manifest"})
            self.assertEqual(manifest.status_code, 200)
            inventory = json.loads(b"".join(manifest.streaming_content))
            ids = {entry["id"] for entry in inventory["entries"]}
            self.assertTrue({str(item.pk) for item in removed} <= ids)
            self.assertNotIn(str(unrelated.pk), ids)
            self.assertNotIn(str(separate_run.pk), ids)
            self.assertTrue(all(self.still_exists(item) for item in removed))
            self.confirm(url, fingerprint)

        self.assertFalse(any(self.still_exists(item) for item in removed))
        self.assertTrue(self.still_exists(unrelated))
        self.assertTrue(self.still_exists(separate_run))
        self.assertTrue(self.still_exists(grouping_records[0].batch))
        self.assertCountEqual(
            LogEntry.objects.filter(user=self.operator, action_flag=DELETION)
            .order_by()
            .values_list("object_id", flat=True),
            [str(message.pk) for message in [*sent, reply]],
        )

    def test_group_deletion_is_limited_to_its_export(self):
        source = self.create_evidence(DocumentEvidence)
        separate_source = self.create_evidence(DocumentEvidence)
        first, context = self.group_message(source, 1)
        second, second_context = self.group_message(
            source, 2, sender=self.correspondent
        )
        separate, separate_context = self.group_message(separate_source, 1)
        direct = self.message()
        shared_run = self.analysis_run(first, second, separate)
        separate_run = self.analysis_run(separate)

        url, fingerprint = self.review(first)
        self.confirm(url, fingerprint)

        self.assertFalse(
            any(
                self.still_exists(item)
                for item in (
                    first,
                    second,
                    context,
                    second_context,
                    shared_run,
                )
            )
        )
        self.assertTrue(
            all(
                self.still_exists(item)
                for item in (
                    source,
                    separate_source,
                    separate,
                    separate_context,
                    separate_run,
                    direct,
                )
            )
        )
        self.assertTrue(source.file.storage.exists(source.file.name))

    def test_cross_case_grouping_blocks_review_before_exposing_inventory(self):
        message = self.message()
        grouping = self.saved_grouping(message)[0]
        foreign_batch = CaseAnalysisBatch.objects.create(
            case=self.other_case, requested_by=self.outsider
        )
        ConversationGrouping.objects.filter(pk=grouping.pk).update(batch=foreign_batch)

        response = self.client.post(self.deletion_url(message))
        self.assertEqual(response.status_code, 302)
        self.deliver("preparing")

        review = self.client.get(response.url, {"download": "manifest"})
        self.assertContains(review, CASE_CONFLICT)
        self.assertNotContains(review, str(foreign_batch.pk))
        self.assertTrue(self.still_exists(message))
        self.assertTrue(self.still_exists(grouping))

    def test_changed_inventory_requires_new_confirmation(self):
        message = self.message()
        url, fingerprint = self.review(message)
        new_run = self.analysis_run(message)

        self.confirm(url, fingerprint)

        self.assertTrue(self.still_exists(message))
        self.assertTrue(self.still_exists(new_run))
        response = self.client.get(url)
        self.assertContains(response, deletion.CHANGED)
        current_fingerprint = response.context["job"].fingerprint
        self.assertNotEqual(fingerprint, current_fingerprint)

        new_reply = self.message(sender=self.correspondent, recipient=self.person)
        self.confirm(url, current_fingerprint)
        self.assertTrue(self.still_exists(new_reply))
        response = self.client.get(url)
        self.assertContains(response, deletion.CHANGED)
        self.confirm(url, response.context["job"].fingerprint)
        self.assertFalse(self.still_exists(message))
        self.assertFalse(self.still_exists(new_reply))
        self.assertFalse(self.still_exists(new_run))

    def test_review_recovers_when_the_starting_message_is_deleted(self):
        message = self.message()
        reply = self.message(sender=self.correspondent, recipient=self.person)
        anchor_url = self.deletion_url(message)
        url, _ = self.review(message)
        deletion.execute_deletion(
            deletion.plan_deletion(message, "text-message"), self.operator
        )

        review = self.client.get(url)
        self.assertContains(review, "Open a remaining message")
        self.assertNotContains(review, anchor_url)
        self.assertEqual(review.context["job"].entries, [])
        new_url, fingerprint = self.review(reply)
        self.confirm(new_url, fingerprint)
        self.assertFalse(self.still_exists(reply))

    def test_start_requires_csrf_staff_superuser_and_current_case_access(self):
        message = self.message()
        url = self.deletion_url(message)
        guarded_client = Client(enforce_csrf_checks=True)
        guarded_client.force_login(self.operator)
        self.assertEqual(guarded_client.post(url).status_code, 403)

        self.owner.is_staff = True
        self.owner.save(update_fields=["is_staff"])
        verify_test_email(self.owner)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(url).status_code, 403)

        self.client.force_login(self.operator)
        self.membership.delete()
        self.assertEqual(self.client.post(url).status_code, 404)
        self.assertTrue(self.still_exists(message))
        self.assertFalse(
            TaskDelivery.objects.filter(
                task_path=process_conversation_deletion.module_path
            ).exists()
        )

    def test_only_the_reviewing_operator_can_download_or_confirm(self):
        message = self.message()
        url, fingerprint = self.review(message)
        self.client.post(url, {"confirm": "yes", "fingerprint": "invalid"})
        self.client.post(url, {"fingerprint": fingerprint})
        self.assertFalse(
            TaskDelivery.objects.filter(
                task_path=process_conversation_deletion.module_path,
                args_kwargs__args__1="deleting",
            ).exists()
        )

        other_operator = get_user_model().objects.create_superuser(
            username="other-operator",
            email="other-operator@example.test",
            password=None,
        )
        verify_test_email(other_operator)
        CaseMembership.objects.create(case=self.case, user=other_operator)
        self.client.force_login(other_operator)
        self.assertEqual(self.client.get(self.deletion_url(message)).status_code, 200)
        self.assertEqual(
            self.client.get(url, {"download": "manifest"}).status_code, 404
        )
        response = self.client.post(url, {"confirm": "yes", "fingerprint": fingerprint})
        self.assertEqual(response.status_code, 404)
        self.assertTrue(self.still_exists(message))

    def test_worker_rechecks_access_after_confirmation(self):
        message = self.message()
        url, fingerprint = self.review(message)
        response = self.client.post(url, {"confirm": "yes", "fingerprint": fingerprint})
        self.assertEqual(response.status_code, 302)

        self.membership.delete()
        self.deliver("deleting")

        self.assertTrue(self.still_exists(message))
        self.assertEqual(self.client.get(url).status_code, 404)
