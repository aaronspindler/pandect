"""Debug-only bulk deletion retains the confirmed, case-scoped deletion contract."""

import json
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.tests.testing import verify_test_email
from cases.models import CaseMembership
from core.evidence import bulk_deletion, deletion
from core.evidence.deletion import CHANGED, execute_deletion
from core.models import AnalysisRun, SavedSelection
from core.models.task_delivery import TaskDelivery, TaskStatus
from core.task_delivery import execute_delivery
from core.tests.testing import ALL_MODELS, EvidenceTestMixin
from document.models import DocumentEvidence
from geo.models import VehicleLocationImport
from people.models import Person
from phone.models import CallEvidenceAttachment, PhoneCallEvidence, TextMessageEvidence


@override_settings(DEBUG=True)
class DebugBulkEvidenceDeletionTests(EvidenceTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.operator = get_user_model().objects.create_superuser(
            username="operator", email="operator@example.com", password=None
        )
        verify_test_email(self.operator)
        self.membership = CaseMembership.objects.create(
            case=self.case, user=self.operator
        )
        self.client.force_login(self.operator)

    def submit(self, items, *, query_params=None, **extra):
        model = type(items[0])
        return self.client.post(
            reverse(
                f"admin:{model._meta.app_label}_{model._meta.model_name}_changelist"
            ),
            {
                "action": "delete_selected",
                "_selected_action": [str(item.pk) for item in items],
                **extra,
            },
            query_params=query_params,
        )

    def confirmation(self, items):
        response = self.submit(items)
        self.assertEqual(response.status_code, 200)
        return {
            "revision": response.context["revisions"],
            "post": "yes",
            "confirm": "yes",
        }

    def queue_deletion(self, items, **selection):
        review = self.submit(items, **selection)
        self.assertEqual(review.status_code, 200)
        response = self.submit(
            items,
            **selection,
            revision=review.context["revisions"],
            post="yes",
            confirm="yes",
        )
        self.assertEqual(response.status_code, 302)
        delivery = TaskDelivery.objects.get(
            task_path=bulk_deletion.finish_bulk_deletion.module_path
        )
        self.assertEqual(delivery.status, TaskStatus.READY)
        model = type(items[0])
        self.assertEqual(
            urlsplit(response.url).path,
            reverse(
                f"admin:{model._meta.app_label}_{model._meta.model_name}_bulk_deletion_status",
                args=[delivery.pk],
            ),
        )
        return delivery, response.url

    def test_every_evidence_type_requires_review_and_deletes_only_selected(self):
        for model in ALL_MODELS:
            with self.subTest(model=model.__name__):
                items = [
                    self.create_evidence(
                        model,
                        is_archived=True,
                        archive_changed_at=timezone.now(),
                        archive_changed_by=self.operator,
                    )
                    for _ in range(2)
                ]
                ids = [item.pk for item in items]
                retained = self.create_evidence(model)
                files = [item.file for item in items if getattr(item, "file", None)]
                confirmation = self.confirmation(items)
                self.assertEqual(model.objects.filter(pk__in=ids).count(), 2)
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.submit(items, **confirmation)
                    for original in files:
                        self.assertTrue(original.storage.exists(original.name))
                self.assertEqual(response.status_code, 302)
                self.assertFalse(model.objects.filter(pk__in=ids).exists())
                self.assertTrue(model.objects.filter(pk=retained.pk).exists())
                for original in files:
                    self.assertFalse(original.storage.exists(original.name))
                self.assertEqual(
                    LogEntry.objects.filter(
                        user=self.operator,
                        action_flag=DELETION,
                        object_id__in=[str(pk) for pk in ids],
                    ).count(),
                    2,
                )

    def test_debug_false_blocks_both_initial_and_already_confirmed_requests(self):
        items = [self.create_evidence() for _ in range(2)]
        confirmation = self.confirmation(items)
        with self.settings(DEBUG=False):
            for data in ({}, confirmation):
                response = self.submit(items, **data)
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(
                    response, "Delete selected evidence (DEBUG only)"
                )
        self.assertEqual(type(items[0]).objects.count(), 2)

    def test_inventory_limit_applies_to_all_selected_cases_together(self):
        CaseMembership.objects.create(case=self.other_case, user=self.operator)
        first = self.create_evidence()
        second = self.create_evidence(case=self.other_case, uploaded_by=self.outsider)
        confirmation = self.confirmation([first, second])
        with patch.object(bulk_deletion, "BULK_DELETION_ROW_LIMIT", 3):
            response = self.submit([first, second], **confirmation)
        self.assertContains(
            response, bulk_deletion.BULK_DELETION_TOO_LARGE, status_code=409, html=True
        )
        self.assertNotContains(
            response, "Permanently delete selected evidence", status_code=409
        )
        self.assertEqual(
            type(first).objects.filter(pk__in=[first.pk, second.pk]).count(), 2
        )

    @patch.object(deletion, "DELETION_ROW_LIMIT", 3)
    @patch.object(bulk_deletion, "BULK_DELETION_SYNC_ROWS", 3)
    def test_large_filtered_selection_deletes_reviewed_messages_in_worker(self):
        peer = Person.objects.create(case=self.case, first_name="Synthetic peer")
        first = self.create_evidence(TextMessageEvidence, recipient=peer)
        reply = self.create_evidence(TextMessageEvidence, sender=peer)
        unrelated = self.create_evidence(TextMessageEvidence)
        delivery, status_url = self.queue_deletion(
            [first],
            select_across="1",
            query_params={"conversation_pair": f"{self.person.pk},{peer.pk}"},
        )
        self.assertEqual(self.client.get(status_url).status_code, 200)
        self.assertEqual(TextMessageEvidence.objects.count(), 3)
        self.assertFalse(LogEntry.objects.filter(action_flag=DELETION).exists())

        later_match = self.create_evidence(TextMessageEvidence, recipient=peer)
        self.assertTrue(execute_delivery(delivery.pk))
        delivery.refresh_from_db()
        self.assertEqual(delivery.return_value, {"deleted": 2})
        self.assertCountEqual(
            TextMessageEvidence.objects.values_list("pk", flat=True),
            [unrelated.pk, later_match.pk],
        )
        self.assertCountEqual(
            LogEntry.objects.filter(user=self.operator, action_flag=DELETION)
            .order_by()
            .values_list("object_id", flat=True),
            [str(first.pk), str(reply.pk)],
        )

    @patch.object(bulk_deletion, "BULK_DELETION_SYNC_ROWS", 1)
    def test_confirmation_rechecks_verification_before_queueing_large_deletion(self):
        items = [self.create_evidence() for _ in range(2)]
        confirmation = self.confirmation(items)
        plan_bulk_deletion = bulk_deletion.plan_bulk_deletion

        def prepare_with_verification_revoked(*args, **kwargs):
            plans = plan_bulk_deletion(*args, **kwargs)
            EmailAddress.objects.filter(user=self.operator).update(verified=False)
            return plans

        # Verification can change after the admin site has admitted the request.
        with patch.object(
            bulk_deletion,
            "plan_bulk_deletion",
            side_effect=prepare_with_verification_revoked,
        ):
            response = self.submit(items, **confirmation)

        self.assertContains(response, bulk_deletion.VERIFY_BEFORE_QUEUEING)
        self.assertNotContains(response, "Permanently delete selected evidence")
        self.assertFalse(
            TaskDelivery.objects.filter(
                task_path=bulk_deletion.finish_bulk_deletion.module_path
            ).exists()
        )
        self.assertEqual(type(items[0]).objects.count(), 2)
        self.assertFalse(LogEntry.objects.filter(action_flag=DELETION).exists())

    @patch.object(bulk_deletion, "BULK_DELETION_SYNC_ROWS", 1)
    def test_queued_worker_requires_review_again_when_related_analysis_changes(self):
        first, second = (self.create_evidence() for _ in range(2))
        delivery, status_url = self.queue_deletion([first, second])
        newer = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.operator,
            operation="native_text",
            inputs=[{"id": str(uuid4()), "kind": "text", "evidence_id": str(first.pk)}],
        )

        self.assertTrue(execute_delivery(delivery.pk))
        self.assertContains(self.client.get(status_url), CHANGED)
        self.assertEqual(type(first).objects.count(), 2)
        self.assertTrue(AnalysisRun.objects.filter(pk=newer.pk).exists())
        self.assertFalse(LogEntry.objects.filter(action_flag=DELETION).exists())

    @patch.object(bulk_deletion, "BULK_DELETION_SYNC_ROWS", 1)
    def test_queued_worker_rechecks_access_to_every_case(self):
        CaseMembership.objects.create(case=self.other_case, user=self.operator)
        first = self.create_evidence()
        second = self.create_evidence(case=self.other_case, uploaded_by=self.outsider)
        delivery, status_url = self.queue_deletion([first, second])
        self.membership.delete()

        self.assertTrue(execute_delivery(delivery.pk))
        delivery.refresh_from_db()
        self.assertIn("notice", delivery.return_value)
        self.assertEqual(self.client.get(status_url).status_code, 404)
        self.assertEqual(type(first).objects.count(), 2)
        self.assertFalse(LogEntry.objects.filter(action_flag=DELETION).exists())

    def test_staff_permissions_do_not_grant_bulk_delete(self):
        items = [self.create_evidence()]
        for user in (self.owner, self.editor, self.viewer, self.outsider):
            with self.subTest(user=user):
                user.is_staff = True
                user.save(update_fields=["is_staff"])
                verify_test_email(user)
                user.user_permissions.set(
                    Permission.objects.filter(content_type__app_label="text")
                )
                self.client.force_login(user)
                response = self.submit(items, post="yes", confirm="yes")
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(
                    response, "Delete selected evidence (DEBUG only)"
                )
        self.assertTrue(type(items[0]).objects.filter(pk=items[0].pk).exists())

    def test_missing_or_forged_confirmation_and_changed_selection_require_review(self):
        items = [self.create_evidence() for _ in range(2)]
        confirmation = self.confirmation(items)
        for extra in (
            {"post": "yes", "confirm": "yes"},
            {**confirmation, "revision": ["forged"]},
        ):
            response = self.submit(items, **extra)
            self.assertContains(response, CHANGED, status_code=409)
        self.assertEqual(
            self.submit(items, **{**confirmation, "confirm": ""}).status_code, 200
        )
        response = self.submit(items[:1], **confirmation)
        self.assertContains(response, CHANGED, status_code=409)
        self.assertEqual(type(items[0]).objects.count(), 2)

    def test_shared_analysis_is_inventoried_once_and_new_analysis_requires_review(self):
        items = [self.create_evidence() for _ in range(2)]
        inputs = [
            {"id": str(uuid4()), "kind": "text", "evidence_id": str(item.pk)}
            for item in items
        ]
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.operator,
            operation="native_text",
            inputs=inputs,
        )
        selection = SavedSelection.objects.create(
            case=self.case,
            name="Retained selection",
            created_by=self.operator,
            updated_by=self.operator,
            members=[{"source": inputs[0]}],
        )
        response = self.submit(items)
        entries = response.context["deletion_plan"]["counts"]
        self.assertEqual(entries["records"], 3)
        self.assertContains(
            response, "1 shared selection will retain references marked unavailable."
        )
        confirmation = self.confirmation(items)
        newer = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.operator,
            operation="native_text",
            inputs=inputs,
        )
        response = self.submit(items, **confirmation)
        self.assertContains(response, CHANGED, status_code=409)
        self.assertTrue(AnalysisRun.objects.filter(pk=run.pk).exists())
        self.submit(items, **self.confirmation(items))
        self.assertFalse(AnalysisRun.objects.filter(pk__in=[run.pk, newer.pk]).exists())
        self.assertTrue(SavedSelection.objects.filter(pk=selection.pk).exists())

    def test_large_selection_summarizes_types_and_cases_without_loading_bodies(self):
        CaseMembership.objects.create(case=self.other_case, user=self.operator)
        items = [
            self.create_evidence(
                title=f"Source {number}", body="Synthetic text " * 1000
            )
            for number in range(120)
        ]
        with CaptureQueriesContext(connection) as small_queries:
            self.submit(items[:1])
        with CaptureQueriesContext(connection) as large_queries:
            response = self.submit(items)
        # Query count must not grow per source, nor fetch large original bodies.
        self.assertLessEqual(len(large_queries), len(small_queries) + 1)
        self.assertFalse(
            any('"text_textevidence"."body"' in query["sql"] for query in large_queries)
        )
        self.assertEqual(
            response.context["deletion_record_counts"], [("Text evidence", 120)]
        )
        self.assertContains(response, "120 selected evidence records")
        self.assertNotContains(response, items[0].title)
        self.assertNotContains(response, "Next inventory page")

        other = self.create_evidence(
            case=self.other_case, title="Separate synthetic source"
        )
        response = self.submit([*items, other])
        cases = {row["name"]: row for row in response.context["deletion_cases"]}
        self.assertEqual(cases[str(self.case)]["selected"], 120)
        self.assertEqual(cases[str(self.case)]["counts"]["records"], 120)
        self.assertEqual(cases[str(self.other_case)]["selected"], 1)
        self.assertContains(response, str(self.case))
        self.assertContains(response, str(self.other_case))
        self.assertNotContains(response, other.title)

    def test_revoked_case_changes_inventory_without_partial_deletion(self):
        CaseMembership.objects.create(case=self.other_case, user=self.operator)
        items = [self.create_evidence(), self.create_evidence(case=self.other_case)]
        confirmation = self.confirmation(items)
        self.membership.delete()
        response = self.submit(items, **confirmation)
        self.assertContains(response, CHANGED, status_code=409)
        self.assertNotContains(response, str(items[0].pk), status_code=409)
        self.assertEqual(type(items[0]).objects.count(), 2)

    def test_foreign_case_is_not_disclosed_or_deleted(self):
        item = self.create_evidence()
        hidden = self.create_evidence(
            case=self.other_case, title="Hidden foreign source"
        )
        response = self.submit([item, hidden])
        self.assertNotContains(response, hidden.title)
        self.assertNotContains(response, str(hidden.pk))
        self.submit([item, hidden], **self.confirmation([item, hidden]))
        self.assertTrue(type(hidden).objects.filter(pk=hidden.pk).exists())

    def test_cross_case_failure_rolls_back_records_history_and_files(self):
        CaseMembership.objects.create(case=self.other_case, user=self.operator)
        items = [
            self.create_evidence(DocumentEvidence),
            self.create_evidence(DocumentEvidence, case=self.other_case),
        ]
        confirmation = self.confirmation(items)
        with (
            patch("core.evidence.admin.execute_deletion") as execute,
            self.captureOnCommitCallbacks(execute=True) as callbacks,
        ):
            # Execute the first plan for real before failing the second case.
            def fail_second(plan, actor):
                if execute.call_count == 2:
                    raise RuntimeError("Synthetic failure")
                return execute_deletion(plan, actor)

            execute.side_effect = fail_second
            with self.assertRaisesMessage(RuntimeError, "Synthetic failure"):
                self.submit(items, **confirmation)
        self.assertEqual(callbacks, [])
        self.assertEqual(DocumentEvidence.objects.count(), 2)
        self.assertFalse(LogEntry.objects.filter(action_flag=DELETION).exists())
        for item in items:
            self.assertTrue(item.file.storage.exists(item.file.name))

    def test_inconsistent_cascade_blocks_whole_batch_without_private_labels(self):
        items = [self.create_evidence(PhoneCallEvidence) for _ in range(2)]
        attachment = CallEvidenceAttachment.objects.create(
            case=self.case,
            phone_call=items[0],
            uploaded_by=self.editor,
            file=SimpleUploadedFile("hidden.wav", b"Synthetic audio"),
        )
        confirmation = self.confirmation(items)
        CallEvidenceAttachment.objects.filter(pk=attachment.pk).update(
            case=self.other_case
        )
        response = self.submit(items, **confirmation)
        self.assertContains(response, "inconsistent case links", status_code=409)
        self.assertNotContains(response, attachment.original_filename, status_code=409)
        self.assertEqual(type(items[0]).objects.count(), 2)

    def test_import_dependents_summary_manifest_and_select_across(self):
        items = [self.create_evidence(DocumentEvidence) for _ in range(26)]
        batch = VehicleLocationImport.objects.create(
            case=self.case, uploaded_by=self.editor, document=items[0], timezone="UTC"
        )
        confirmation = self.confirmation(items)
        response = self.submit(items)
        self.assertContains(response, "27 records and 26 stored files")
        self.assertEqual(response.context["deletion_cases"][0]["selected"], 26)
        self.assertIn(
            ("Document evidence", 26), response.context["deletion_record_counts"]
        )
        self.assertNotContains(response, str(batch.pk))
        response = self.submit(
            items, revision=confirmation["revision"], download="manifest"
        )
        inventory = json.loads(b"".join(response.streaming_content))
        self.assertEqual(inventory["counts"], {"files": 26, "records": 27})
        self.assertEqual(len(inventory["entries"]), 53)
        self.assertIn(str(batch.pk), {entry["id"] for entry in inventory["entries"]})
        self.assertIn("private", response["Cache-Control"])
        self.assertIn("no-store", response["Cache-Control"])
        response = self.submit(items[:1], select_across="1")
        self.assertEqual(len(response.context["items"]), 26)
        self.assertEqual(len(response.context["selected_items"]), 1)
        self.submit(
            items[:1],
            select_across="1",
            **{**confirmation, "revision": response.context["revisions"]},
        )
        self.assertFalse(DocumentEvidence.objects.exists())
        self.assertFalse(VehicleLocationImport.objects.exists())

    def test_csrf_is_required(self):
        item = self.create_evidence()
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.operator)
        response = client.post(
            reverse("admin:text_textevidence_changelist"),
            {"action": "delete_selected", "_selected_action": str(item.pk)},
        )
        self.assertEqual(response.status_code, 403)
