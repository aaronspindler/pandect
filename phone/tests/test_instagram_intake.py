"""Private review, original-byte retention, and retry for Instagram imports."""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO, StringIO
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import OperationalError, connection, connections, transaction
from django.http import Http404
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from cases.deletion import delete_case_record
from cases.models import Case, CaseMembership
from core.analysis.bulk import prepare_case_analysis_batch
from core.analysis.errors import AnalysisError
from core.analysis.findings import evidence_findings_context
from core.analysis.tests.test_gateway import CONFIG
from core.evidence.capacity import MEDIA_MODELS
from core.evidence.deletion import execute_deletion, plan_deletion
from core.evidence.deletion_plan import CASE_CONFLICT
from core.models import CaseAnalysisBatch, TaskDelivery
from core.storage import open_private_file
from core.task_delivery import TaskStatus, execute_delivery
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from image.models import ImageEvidence
from phone.daily_tasks import prepare_daily_reports
from phone.instagram_imports import (
    InstagramImportError,
    cancel_review,
    confirm_review,
    create_review,
    publication_can_retry,
    retry_review,
    review_snapshot,
    stage_upload,
)
from phone.instagram_publication import (
    _copy_private_file,
    expire_review,
    publish_review,
)
from phone.models import (
    CommunicationContext,
    InstagramReview,
    InstagramStagedFile,
    MessageImageAttachment,
    TextMessageEvidence,
)

THREAD_PATH = "your_instagram_activity/messages/inbox/synthetic_thread"
PICTURE = "photos/synthetic"
VIDEO = "videos/synthetic.mp4"


def source_page(*messages, participants=("River", "Lake")):
    return json.dumps(
        {
            "title": "Synthetic thread",
            "thread_path": THREAD_PATH,
            "participants": [{"name": name} for name in participants],
            "messages": messages,
        }
    ).encode()


def message(sender="River", **fields):
    return {"sender_name": sender, "timestamp_ms": 1700000001000, **fields}


def picture():
    with BytesIO() as output:
        Image.new("RGB", (3, 3), "green").save(output, "JPEG")
        return output.getvalue()


class InstagramIntakeTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.actor = self.users["editor"]
        self.review = create_review(self.case, self.actor)

    def stage(self, path, content, *, kind="source", review=None):
        review = review or self.review
        return stage_upload(
            self.case,
            self.actor,
            review.pk,
            path=path,
            kind=kind,
            upload=SimpleUploadedFile(path.rsplit("/", 1)[-1], content),
        )

    def confirm(self, *, review=None, people=None):
        review = review or self.review
        return confirm_review(
            self.case,
            self.actor,
            review.pk,
            manifest=review_snapshot(review)["manifest"],
            people=people
            if people is not None
            else {
                "River": {"name": "River"},
                "Lake": {"name": "Lake"},
            },
        )

    def publish(self, review=None):
        review = review or self.review
        with self.captureOnCommitCallbacks(execute=True):
            count = publish_review.call(str(self.case.pk), str(review.pk))
        review.refresh_from_db()
        return count

    def fail_publication(self, review=None):
        review = review or self.review
        with patch.object(
            TextMessageEvidence.objects, "bulk_create", side_effect=OSError
        ):
            self.assertIsNone(self.publish(review))
        self.assertEqual(review.state, InstagramReview.State.FAILED)

    def superuser(self):
        owner = self.users["owner"]
        owner.is_superuser = True
        owner.save(update_fields=["is_superuser"])
        return owner

    def test_manual_upload_name_must_match_the_path_even_on_retry(self):
        raw = source_page(message(photos=[{"uri": PICTURE}]))
        photo = picture()

        def mismatched(path, name, kind, content):
            with self.assertRaisesMessage(InstagramImportError, "exact name"):
                stage_upload(
                    self.case,
                    self.actor,
                    self.review.pk,
                    path=path,
                    kind=kind,
                    upload=SimpleUploadedFile(name, content),
                )

        mismatched("message_1.json", "message_2.json", "source", raw)
        self.assertFalse(self.review.files.exists())
        self.stage("message_1.json", raw)
        mismatched(PICTURE, "different.jpg", "media", photo)
        self.assertFalse(self.review.files.filter(path=PICTURE).exists())
        self.stage(PICTURE, photo, kind="media")
        mismatched(PICTURE, "different.jpg", "media", photo)
        self.assertEqual(self.review.files.count(), 2)

    def test_publication_checks_capacity_once_for_distinct_used_originals(self):
        paths = [f"photos/{number}.jpg" for number in range(4)]
        raw = source_page(
            message(photos=[{"uri": path} for path in [*paths[:3], paths[0]]]),
            message("Unknown", photos=[{"uri": paths[3]}]),
        )
        self.stage("message_1.json", raw)
        photo = picture()
        for path in paths:
            self.stage(path, photo, kind="media")
        self.confirm(people={"River": {"name": "River"}})
        size = len(raw) + 3 * len(photo)
        with patch("core.evidence.capacity.MEDIA_LIMITS", ((size, 3),) * 3):
            self.assertIsNone(self.publish())
        self.assertEqual(self.review.state, InstagramReview.State.FAILED)
        self.assertFalse(ImageEvidence.objects.exists())
        self.assertFalse(DocumentEvidence.objects.exists())
        self.assertFalse(self.review.files.filter(permanent_key="").exists())
        unused = self.review.files.get(path=paths[3])
        retry_review(self.case, self.actor, self.review.pk)
        with (
            patch("core.evidence.capacity.MEDIA_LIMITS", ((size, 4),) * 3),
            CaptureQueriesContext(connection) as queries,
        ):
            self.assertEqual(self.publish(), 1)
        aggregates = [q for q in queries if 'AS "installation_bytes"' in q["sql"]]
        self.assertEqual(len(aggregates), len(MEDIA_MODELS))
        self.assertEqual(ImageEvidence.objects.count(), 3)
        self.assertEqual(MessageImageAttachment.objects.count(), 4)
        self.assertFalse(unused.file.storage.exists(unused.permanent_key))

    def test_retains_originals_only_after_confirming_frozen_selection(self):
        original1 = source_page(message(photos=[{"uri": f"{THREAD_PATH}/{PICTURE}"}]))
        original2 = source_page(message("Lake", videos=[{"uri": VIDEO}]))
        video = b"\x00\x00\x00\x18ftypmp42synthetic"
        self.stage("message_1.json", original1)
        stale = review_snapshot(self.review)["manifest"]
        self.stage("message_2.json", original2)
        with self.assertRaises(InstagramImportError):
            confirm_review(
                self.case, self.actor, self.review.pk, manifest=stale, people={}
            )
        # Looking up one attachment must not read or hash the whole review.
        with patch(
            "phone.instagram_imports.review_snapshot", side_effect=AssertionError
        ):
            for path, data in ((PICTURE, picture()), (VIDEO, video)):
                staged = self.stage(path, data, kind="media")
                self.assertEqual(staged.pk, self.stage(path, data, kind="media").pk)
        self.assertFalse(DocumentEvidence.objects.exists())
        self.assertFalse(ImageEvidence.objects.exists())
        self.assertFalse(TextMessageEvidence.objects.exists())

        queued = self.confirm()
        self.assertEqual(queued.pk, self.confirm().pk)
        self.assertEqual(self.publish(), 2)
        self.assertEqual(self.review.state, InstagramReview.State.COMPLETE)
        self.assertEqual(self.review.thread.sources.count(), 2)
        for source, raw in zip(
            self.review.thread.sources.all(), (original1, original2), strict=True
        ):
            self.assertEqual(source.document.sha256, hashlib.sha256(raw).hexdigest())
            with source.document.file.open("rb") as retained:
                self.assertEqual(retained.read(), raw)
        self.assertEqual(
            set(
                CommunicationContext.objects.values_list(
                    "source_context__json_pointer", flat=True
                )
            ),
            {"/messages/0"},
        )
        original_video = MessageImageAttachment.objects.get(kind="video").document
        self.assertEqual(original_video.sha256, hashlib.sha256(video).hexdigest())
        self.assertEqual(ImageEvidence.objects.get().original_filename, "synthetic")
        self.assertFalse(self.review.files.exists())
        self.assertIsNone(self.publish())
        self.assertEqual(TextMessageEvidence.objects.count(), 2)

    def test_open_drafts_are_scoped_to_this_case_and_investigator(self):
        self.login("editor")
        self.stage(
            "message_1.json", source_page(message(content="Private draft text."))
        )
        other = create_review(self.case, self.users["owner"])
        expired = create_review(self.case, self.actor)
        InstagramReview.objects.filter(pk=expired.pk).update(expires_at=timezone.now())
        url = reverse("phone:instagram_start", args=[self.case.pk])
        with patch(
            "phone.instagram_intake_views.review_snapshot", side_effect=AssertionError
        ):
            page = self.client.get(url, {"from": "conversations", "list_page": "3"})
        self.assertContains(page, "Resume Synthetic thread")
        self.assertContains(page, "1 file staged")
        self.assertContains(page, "Expires")
        self.assertNotContains(page, "Private draft text.")
        self.assertNotContains(page, other.pk)
        self.assertNotContains(page, expired.pk)
        (draft,) = page.context["drafts"]
        self.assertEqual(draft.pk, self.review.pk)
        self.assertContains(self.client.get(draft.review_url), 'id="cancel-review"')
        self.login("viewer")
        self.assertEqual(self.client.get(url).status_code, 403)
        self.login("owner")
        self.assertNotContains(self.client.get(url), self.review.pk)

    def test_own_queued_failed_and_completed_imports_are_reachable(self):
        self.login("editor")
        start = reverse("phone:instagram_start", args=[self.case.pk])
        url = reverse("phone:instagram_review", args=[self.case.pk, self.review.pk])
        self.stage(
            "message_1.json",
            source_page(message(content="Caption", photos=[{"uri": PICTURE}])),
        )
        review = self.client.get(url)
        self.assertContains(review, "1 of 1 attachment missing")
        self.assertContains(review, "Match 2 reported names")
        self.assertLess(
            review.content.index(b"Match 2"), review.content.index(b"Source paths")
        )
        self.confirm()
        queued = self.client.get(start)
        self.assertContains(queued, "Publishing Synthetic thread")
        self.assertContains(queued, url)
        self.assertNotContains(queued, "Cancel review")
        self.fail_publication()
        failed = self.client.get(start)
        self.assertContains(failed, "Publication failed")
        self.assertContains(failed, url)
        self.login("owner")
        self.assertNotContains(self.client.get(start), url)
        self.login("editor")
        retry_review(self.case, self.actor, self.review.pk)
        self.publish()
        thread = reverse(
            "phone:instagram_thread", args=[self.case.pk, self.review.thread_id]
        )
        self.assertContains(self.client.get(start), thread)
        InstagramReview.objects.filter(pk=self.review.pk).update(
            created_at=timezone.now() - timedelta(hours=1)
        )
        InstagramReview.objects.bulk_create(
            [
                InstagramReview(
                    case=self.case,
                    requested_by=self.actor,
                    thread=self.review.thread,
                    state=InstagramReview.State.COMPLETE,
                    expires_at=self.review.expires_at,
                )
                for _ in range(5)
            ]
        )
        older = self.client.get(start, {"completed": 2})
        self.assertContains(older, thread)
        self.assertEqual(older.context["completed"][0].pk, self.review.pk)

    def test_cancel_and_expiry_discard_pages_and_media(self):
        raw = source_page(message(photos=[{"uri": PICTURE}]))
        source = self.stage("message_1.json", raw)
        media = self.stage(PICTURE, picture(), kind="media")
        with self.captureOnCommitCallbacks(execute=True):
            cancel_review(self.case, self.actor, self.review.pk)
        for item in (source, media):
            self.assertFalse(item.file.storage.exists(item.file.name))
        self.assertFalse(DocumentEvidence.objects.exists())
        with self.assertRaises(InstagramImportError):
            self.stage("message_1.json", raw)

        review = create_review(self.case, self.actor)
        source = self.stage("message_1.json", raw, review=review)
        InstagramReview.objects.filter(pk=review.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        with self.captureOnCommitCallbacks(execute=True):
            expire_review.call(str(self.case.pk), str(review.pk))
        review.refresh_from_db()
        self.assertEqual(review.state, InstagramReview.State.EXPIRED)
        self.assertFalse(source.file.storage.exists(source.file.name))
        self.assertFalse(DocumentEvidence.objects.exists())

    def test_changed_participant_selection_cannot_publish_prepared_files(self):
        self.stage("message_1.json", source_page(message(content="Synthetic line.")))
        self.confirm()

        def change_selection(review, item):
            _copy_private_file(review, item)
            InstagramReview.objects.filter(pk=review.pk).update(
                confirmation=review.confirmation | {"people": {}}
            )

        with patch(
            "phone.instagram_publication._copy_private_file",
            side_effect=change_selection,
        ):
            self.assertIsNone(self.publish())
        self.assertEqual(self.review.state, InstagramReview.State.FAILED)
        self.assertFalse(DocumentEvidence.objects.exists())
        self.assertFalse(TextMessageEvidence.objects.exists())
        item = self.review.files.get()
        self.assertTrue(item.file.storage.exists(item.permanent_key))
        InstagramReview.objects.filter(pk=self.review.pk).update(
            expires_at=timezone.now()
        )
        with self.captureOnCommitCallbacks(execute=True):
            expire_review.call(str(self.case.pk), str(self.review.pk))
        self.assertFalse(item.file.storage.exists(item.permanent_key))

    def test_unfinished_staging_invalidates_the_final_manifest(self):
        self.stage("message_1.json", source_page(message(content="Synthetic line.")))
        self.confirm()

        def interrupt_staging(review, item):
            _copy_private_file(review, item)
            review.files.filter(pk=item.pk).update(ready=False)

        with patch(
            "phone.instagram_publication._copy_private_file",
            side_effect=interrupt_staging,
        ):
            self.assertIsNone(self.publish())
        self.assertEqual(self.review.state, InstagramReview.State.FAILED)
        self.assertFalse(DocumentEvidence.objects.exists())
        self.assertFalse(TextMessageEvidence.objects.exists())

    def test_failed_publication_recovers_the_permanent_copy(self):
        self.stage("message_1.json", source_page(message(content="Synthetic line.")))
        self.confirm()
        self.fail_publication()
        self.assertFalse(DocumentEvidence.objects.exists())
        source = self.review.files.get()
        self.assertTrue(source.file.storage.exists(source.permanent_key))
        retry_review(self.case, self.actor, self.review.pk)
        self.assertEqual(self.publish(), 1)
        self.assertEqual(DocumentEvidence.objects.get().file.name, source.permanent_key)
        self.assertTrue(source.file.storage.exists(source.permanent_key))
        self.assertFalse(source.file.storage.exists(source.file.name))

    def test_retry_preserves_unavailable_copy_and_repairs_changed_bytes(self):
        raw = source_page(message(content="Synthetic line."))
        self.stage("message_1.json", raw)
        self.confirm()
        self.fail_publication()
        item = self.review.files.get()
        storage = item.file.storage
        retry_review(self.case, self.actor, self.review.pk)
        with (
            patch(
                "phone.instagram_publication.verify_file_contents",
                side_effect=AnalysisError("source_unavailable"),
            ),
            patch.object(storage, "delete", wraps=storage.delete) as delete,
        ):
            self.assertIsNone(self.publish())
            delete.assert_not_called()
        self.assertEqual(self.review.state, InstagramReview.State.FAILED)
        self.assertFalse(DocumentEvidence.objects.exists())
        with storage.open(item.permanent_key, "rb") as copy:
            self.assertEqual(copy.read(), raw)
        with storage.open(item.permanent_key, "wb") as copy:
            copy.write(b"damaged")
        retry_review(self.case, self.actor, self.review.pk)
        self.assertEqual(self.publish(), 1)
        with DocumentEvidence.objects.get().file.open("rb") as retained:
            self.assertEqual(retained.read(), raw)

    def test_delayed_publisher_cannot_touch_replacements_verified_copy(self):
        raw = source_page(message(content="Synthetic line."))
        self.stage("message_1.json", raw)
        self.confirm()

        def delay_first_attempt(first, item):
            TaskDelivery.objects.filter(pk=first.delivery_id).update(
                status=TaskStatus.RUNNING,
                started_at=timezone.now() - timedelta(minutes=46),
            )
            replacement = retry_review(self.case, self.actor, first.pk)
            self.assertNotEqual(replacement.delivery_id, first.delivery_id)

            def copy_for_replacement(current, staged):
                _copy_private_file(current, staged)
                # Resume the old attempt after verification, before publication.
                with (
                    patch(
                        "phone.instagram_publication.verify_file_contents",
                        side_effect=AnalysisError("source_unavailable"),
                    ) as verify,
                    patch(
                        "phone.instagram_publication.open_private_file",
                        side_effect=AssertionError,
                    ) as read,
                    self.assertRaisesMessage(InstagramImportError, "no longer current"),
                ):
                    _copy_private_file(first, item)
                read.assert_not_called()
                verify.assert_not_called()

            with patch(
                "phone.instagram_publication._copy_private_file",
                side_effect=copy_for_replacement,
            ):
                self.assertEqual(self.publish(), 1)

        with patch(
            "phone.instagram_publication._copy_private_file",
            side_effect=delay_first_attempt,
        ):
            self.assertIsNone(self.publish())
        self.assertEqual(self.review.state, InstagramReview.State.COMPLETE)
        with DocumentEvidence.objects.get().file.open("rb") as retained:
            self.assertEqual(retained.read(), raw)

    def test_expiry_rolls_back_the_claim_and_retries_on_database_failure(self):
        staged = self.stage("message_1.json", source_page(message(content="Draft")))
        past = timezone.now() - timedelta(minutes=1)
        InstagramReview.objects.filter(pk=self.review.pk).update(expires_at=past)
        delivery = TaskDelivery.objects.get(task_path=expire_review.module_path)
        delivery.run_after = past
        delivery.save(update_fields=["run_after"])
        with (
            patch(
                "phone.instagram_publication._locked_review",
                side_effect=OperationalError,
            ),
            self.assertRaises(OperationalError),
        ):
            execute_delivery(delivery.pk)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, TaskStatus.READY)
        self.assertTrue(staged.file.storage.exists(staged.file.name))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(execute_delivery(delivery.pk))
        self.review.refresh_from_db()
        self.assertEqual(self.review.state, InstagramReview.State.EXPIRED)
        self.assertFalse(staged.file.storage.exists(staged.file.name))

    def test_expiry_sweep_bounds_recovery_and_leaves_publishers_alone(self):
        raw = source_page(message(content="Review"))
        draft = self.stage("message_1.json", raw)
        failed = create_review(self.case, self.actor)
        self.stage("message_1.json", raw, review=failed)
        self.confirm(review=failed)
        self.fail_publication(failed)
        copies = failed.files.get()
        queued = create_review(self.case, self.actor)
        live = self.stage("message_1.json", raw, review=queued)
        self.confirm(review=queued)
        now = timezone.now()
        InstagramReview.objects.filter(case=self.case).update(expires_at=now)
        InstagramReview.objects.filter(pk=self.review.pk).update(
            expires_at=now - timedelta(seconds=10)
        )
        output = StringIO()
        call_command("expire_instagram_reviews", "--dry-run", stdout=output)
        self.assertIn("2 overdue", output.getvalue())
        storage = draft.file.storage
        self.assertTrue(storage.exists(draft.file.name))
        with self.captureOnCommitCallbacks(execute=True):
            call_command("expire_instagram_reviews", "--limit", 1, stdout=output)
        self.assertFalse(storage.exists(draft.file.name))
        self.assertTrue(storage.exists(copies.permanent_key))
        with self.captureOnCommitCallbacks(execute=True):
            call_command("expire_instagram_reviews", stdout=output)
        self.assertFalse(storage.exists(copies.permanent_key))
        self.assertFalse(storage.exists(copies.file.name))
        self.assertTrue(storage.exists(live.file.name))
        self.assertEqual(self.publish(queued), 1)
        with self.captureOnCommitCallbacks(execute=True):
            expire_review.call(str(self.case.pk), str(queued.pk))
        self.assertTrue(storage.exists(DocumentEvidence.objects.get().file.name))

    def test_expiry_recovers_interrupted_deliveries_and_protects_running_work(self):
        now = timezone.now()
        staged = {}
        for state in ("missing", "failed", "abandoned", "active"):
            review = create_review(self.case, self.actor)
            staged[state] = self.stage(
                "message_1.json", source_page(message(content=state)), review=review
            )
            queued = self.confirm(review=review)
            if state == "missing":
                queued.delivery.delete()
            elif state == "failed":
                TaskDelivery.objects.filter(pk=queued.delivery_id).update(
                    status=TaskStatus.FAILED
                )
            else:
                age = timedelta(minutes=46 if state == "abandoned" else 1)
                TaskDelivery.objects.filter(pk=queued.delivery_id).update(
                    status=TaskStatus.RUNNING,
                    started_at=now - age,
                )
            InstagramReview.objects.filter(pk=review.pk).update(expires_at=now)
        output = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("expire_instagram_reviews", stdout=output)
        self.assertIn("0 overdue", output.getvalue())
        for state, item in staged.items():
            self.assertEqual(
                item.file.storage.exists(item.file.name), state == "active"
            )
        self.assertEqual(
            InstagramReview.objects.get(state="queued").pk, staged["active"].review_id
        )

    def test_case_deletion_removes_staged_files_after_commit(self):
        draft = self.stage("message_1.json", source_page(message(content="Draft")))
        with self.captureOnCommitCallbacks(execute=True):
            delete_case_record(self.case, self.case.pk, row_limit=10000)
            self.assertTrue(draft.file.storage.exists(draft.file.name))
        self.assertFalse(draft.file.storage.exists(draft.file.name))

    def test_interrupted_delivery_can_retry_the_frozen_review(self):
        self.stage("message_1.json", source_page(message(content="Synthetic line.")))
        confirmed = self.confirm()
        TaskDelivery.objects.filter(pk=confirmed.delivery_id).update(
            status="RUNNING", started_at=timezone.now() - timedelta(minutes=46)
        )
        confirmed.refresh_from_db()
        self.assertTrue(publication_can_retry(confirmed))
        retried = retry_review(self.case, self.actor, confirmed.pk)
        self.assertNotEqual(retried.delivery_id, confirmed.delivery_id)
        self.assertEqual(self.publish(), 1)

    def test_group_pages_keep_the_reported_roster_and_exact_page_destinations(self):
        roster = ("River", "Lake", "Silent participant")
        self.stage(
            "message_1.json",
            source_page(message(content="First."), participants=roster),
        )
        self.stage(
            "message_2.json",
            source_page(message("Lake", content="Second."), participants=roster),
        )
        snapshot = review_snapshot(self.review)
        self.assertTrue(snapshot["is_group"])
        self.assertEqual(snapshot["participants"], ["Lake", "River"])
        self.confirm()
        self.assertEqual(self.publish(), 2)
        for context in CommunicationContext.objects.select_related("message"):
            self.assertIsNone(context.message.recipient_id)
            self.assertEqual(
                context.message.group_source_id, context.source_document_id
            )
            self.assertEqual(context.participants, list(roster))

    def test_group_review_bounds_all_reported_names_before_confirming(self):
        for number in (1, 2):
            self.stage(
                f"message_{number}.json",
                source_page(
                    message(content="Synthetic line."),
                    participants=(
                        "River",
                        *(f"Member {number}-{i}" for i in range(51)),
                    ),
                ),
            )
        snapshot = review_snapshot(self.review)
        self.assertIn(
            "This conversation exceeds the participant limit.", snapshot["errors"]
        )
        self.assertFalse(snapshot["manifest"])

    def stage_supplement(self):
        self.stage(
            "message_1.json",
            source_page(
                message(content="Captioned", photos=[{"uri": PICTURE}]),
                message("Lake", photos=[{"uri": PICTURE}]),
            ),
        )
        self.confirm()
        self.assertEqual(self.publish(), 1)
        self.assertEqual(self.review.result["omitted"], 1)
        supplement = create_review(self.case, self.actor, thread=self.review.thread)
        self.stage(PICTURE, picture(), kind="media", review=supplement)
        return supplement

    def test_supplement_resolves_only_the_missing_source_occurrence(self):
        supplement = self.stage_supplement()
        original = DocumentEvidence.objects.get()
        message_id = TextMessageEvidence.objects.get().pk
        self.confirm(review=supplement, people={})
        self.assertEqual(self.publish(supplement), 1)
        self.assertEqual(DocumentEvidence.objects.get().pk, original.pk)
        self.assertTrue(TextMessageEvidence.objects.filter(pk=message_id).exists())
        self.assertEqual(MessageImageAttachment.objects.count(), 2)
        self.assertEqual(ImageEvidence.objects.count(), 1)

    def test_only_new_supplement_photos_queue_offline_checks_once(self):
        self.case.external_ai_enabled = False
        self.case.save(update_fields=["external_ai_enabled"])
        existing = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.actor,
            title="Unrelated",
            file=SimpleUploadedFile("original.jpg", picture()),
        )
        supplement = self.stage_supplement()
        self.confirm(review=supplement, people={})
        self.assertEqual(self.publish(supplement), 1)
        self.assertIsNone(self.publish(supplement))
        reused = create_review(self.case, self.actor, thread=self.review.thread)
        self.confirm(review=reused, people={})
        self.assertEqual(self.publish(reused), 0)
        added = ImageEvidence.objects.exclude(pk=existing.pk).get()
        batch = CaseAnalysisBatch.objects.get(case=self.case)
        self.assertEqual(batch.scope["image_ids"], [str(added.pk)])
        self.assertEqual(batch.scope["executions"], {})
        for photo in (added, existing):
            context = evidence_findings_context(self.case, "image", photo, {})
            self.assertEqual(context["analysis_pending"], photo == added)
        self.assertEqual(prepare_case_analysis_batch(batch.pk), "queued")
        self.assertEqual(prepare_case_analysis_batch(batch.pk), "complete")
        run = batch.runs.get()
        self.assertEqual(run.operation, "image_metadata")
        self.assertEqual(run.inputs[0]["evidence_id"], str(added.pk))
        self.assertFalse(
            TaskDelivery.objects.filter(
                task_path=prepare_daily_reports.module_path
            ).exists()
        )

    @override_settings(PANDECT_AI_GATEWAY=CONFIG)
    def test_new_messages_wake_eligible_scans_in_publication_transaction(self):
        Case.objects.filter(pk=self.case.pk).update(
            external_ai_enabled=True,
            daily_reports_enabled=True,
            reporting_timezone="America/Toronto",
            automatic_message_leads_enabled=True,
        )
        self.stage("message_1.json", source_page(message(content="For analysis")))
        self.login("editor")
        url = reverse("phone:instagram_review", args=[self.case.pk, self.review.pk])
        self.assertContains(self.client.get(url), "Cloudflare AI Gateway")
        with override_settings(PANDECT_AIRGAP=True):
            self.assertNotContains(self.client.get(url), "Cloudflare AI Gateway")
        self.confirm()
        reports = TaskDelivery.objects.filter(
            task_path=prepare_daily_reports.module_path
        )
        leads = CaseAnalysisBatch.objects.filter(
            case=self.case, scope__type="message_leads"
        )
        with patch(
            "phone.message_lead_jobs.wake_message_lead_scan", side_effect=OSError
        ):
            self.assertIsNone(self.publish())
        self.assertFalse(reports.exists())
        self.assertFalse(leads.exists())
        retry_review(self.case, self.actor, self.review.pk)
        self.assertEqual(self.publish(), 1)
        self.assertEqual(reports.count(), 1)
        self.assertEqual(leads.count(), 1)

    def test_queued_supplement_cannot_recreate_a_deleted_message(self):
        supplement = self.stage_supplement()
        staged = supplement.files.get()
        queued = self.confirm(review=supplement, people={})
        plan = plan_deletion(TextMessageEvidence.objects.get(), "text-message")
        self.assertFalse(plan.blocker)
        self.assertEqual(plan.counts["files"], 1)
        with self.captureOnCommitCallbacks(execute=True):
            execute_deletion(plan, self.superuser())
        self.assertFalse(staged.file.storage.exists(staged.file.name))
        self.assertTrue(execute_delivery(queued.delivery_id))
        self.assertFalse(TextMessageEvidence.objects.exists())
        self.assertFalse(ImageEvidence.objects.exists())
        self.assertTrue(DocumentEvidence.objects.exists())

    def test_source_deletion_reviews_both_copies_and_cleans_up_only_on_commit(self):
        supplement = self.stage_supplement()
        original = DocumentEvidence.objects.get()
        draft = plan_deletion(original, "document")
        self.assertEqual(draft.counts["files"], 2)
        self.confirm(review=supplement, people={})
        self.fail_publication(supplement)
        staged = supplement.files.get()
        keys = [original.file.name, staged.file.name, staged.permanent_key]
        storage = original.file.storage
        plan = plan_deletion(original, "document")
        self.assertFalse(plan.blocker)
        self.assertEqual(plan.counts["files"], 3)
        self.assertNotEqual(plan.fingerprint, draft.fingerprint)
        supplement.files.update(permanent_key=staged.permanent_key + "a")
        self.assertNotEqual(
            plan_deletion(original, "document").fingerprint, plan.fingerprint
        )
        supplement.files.update(
            permanent_key=staged.permanent_key.replace(
                str(self.case.pk), str(self.other_case.pk)
            )
        )
        self.assertEqual(plan_deletion(original, "document").blocker, CASE_CONFLICT)
        supplement.files.update(permanent_key=staged.permanent_key)
        owner = self.superuser()
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            execute_deletion(plan_deletion(original, "document"), owner)
            transaction.set_rollback(True)
        self.assertTrue(all(map(storage.exists, keys)))
        original = DocumentEvidence.objects.get()
        with self.captureOnCommitCallbacks(execute=True):
            execute_deletion(plan_deletion(original, "document"), owner)
            self.assertTrue(all(map(storage.exists, keys)))
        self.assertFalse(any(map(storage.exists, keys)))

    def test_live_review_refetches_delivery_failure_without_a_work_revision(self):
        self.login("editor")
        self.stage("message_1.json", source_page(message(content="Delivery")))
        queued = self.confirm()
        url = reverse("phone:instagram_review", args=[self.case.pk, queued.pk])
        activity = reverse("cases:activity", args=[self.case.pk])
        self.assertContains(self.client.get(url), 'data-live-refresh-after="30000"')
        processing = reverse("core:analysis:processing", args=[self.case.pk])
        pending = self.client.get(processing)
        self.assertContains(pending, 'data-live-refresh-after="30000"')
        self.assertContains(pending, url)
        self.login("owner")
        self.assertFalse(self.client.get(activity).json()["active"])
        self.assertNotContains(self.client.get(processing), url)
        self.login("editor")
        before = self.client.get(activity).json()
        self.assertTrue(before["active"])
        TaskDelivery.objects.filter(pk=queued.delivery_id).update(
            status=TaskStatus.FAILED
        )
        after = self.client.get(activity).json()
        self.assertFalse(after["active"])
        self.assertEqual(before["versions"]["work"], after["versions"]["work"])
        fragment = self.client.get(url, HTTP_X_PANDECT_LIVE="1")
        self.assertContains(fragment, "Retry import")
        self.assertNotContains(fragment, "data-live-refresh-after")
        stopped = self.client.get(processing, HTTP_X_PANDECT_LIVE="1")
        self.assertContains(stopped, "Review failed import")
        self.assertNotContains(stopped, "data-live-refresh-after")
        self.assertEqual(stopped.context["failed_count"], 1)

        # An expired, abandoned delivery no longer offers retry or shows progress.
        now = timezone.now()
        InstagramReview.objects.filter(pk=queued.pk).update(expires_at=now)
        TaskDelivery.objects.filter(pk=queued.delivery_id).update(
            status=TaskStatus.RUNNING, started_at=now - timedelta(minutes=46)
        )
        self.assertFalse(self.client.get(activity).json()["active"])
        fragment = self.client.get(url, HTTP_X_PANDECT_LIVE="1")
        self.assertContains(fragment, "Start a fresh review")
        self.assertNotContains(fragment, "Importing the reviewed conversation")

    def test_activity_tracks_publication_failure_and_retry(self):
        self.login("editor")
        url = reverse("cases:activity", args=[self.case.pk])
        self.stage("message_1.json", source_page(message(content="Live")))
        self.assertFalse(self.client.get(url).json()["active"])
        self.confirm()
        queued = self.client.get(url).json()
        self.assertTrue(queued["active"])
        self.fail_publication()
        failed = self.client.get(url).json()
        self.assertFalse(failed["active"])
        self.assertGreater(failed["versions"]["work"], queued["versions"]["work"])
        retry_review(self.case, self.actor, self.review.pk)
        retry = self.client.get(url).json()
        self.assertTrue(retry["active"])
        self.assertEqual(self.publish(), 1)
        complete = self.client.get(url).json()
        self.assertFalse(complete["active"])
        self.assertGreater(complete["versions"]["work"], retry["versions"]["work"])

    def test_revocation_after_confirmation_prevents_publication(self):
        self.stage("message_1.json", source_page(message(content="Synthetic line.")))
        self.confirm()
        CaseMembership.objects.filter(case=self.case, user=self.actor).delete()
        self.assertIsNone(self.publish())
        self.assertEqual(self.review.state, InstagramReview.State.FAILED)
        self.assertFalse(DocumentEvidence.objects.exists())
        with self.assertRaises(Http404):
            cancel_review(self.case, self.actor, self.review.pk)

    @override_settings(
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
            "staticfiles": {
                "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
            },
        }
    )
    def test_import_with_private_storage_that_has_no_local_file_identity(self):
        self.stage("message_1.json", source_page(message(photos=[{"uri": PICTURE}])))
        original = picture()
        self.stage(PICTURE, original, kind="media")
        self.confirm()
        self.assertEqual(self.publish(), 1)
        with ImageEvidence.objects.get().file.open("rb") as retained:
            self.assertEqual(retained.read(), original)

    def test_same_bytes_independently_collected_and_review_retry(self):
        request_id = uuid4()
        review = create_review(self.case, self.actor, submission_id=request_id)
        self.assertEqual(
            review.pk, create_review(self.case, self.actor, submission_id=request_id).pk
        )
        raw = source_page(message(content="Independently collected."))
        self.stage("message_1.json", raw)
        self.stage("message_1.json", raw, review=review)
        for item in (self.review, review):
            self.confirm(review=item)
            self.assertEqual(self.publish(item), 1)
        self.assertNotEqual(self.review.thread_id, review.thread_id)
        self.assertEqual(DocumentEvidence.objects.count(), 2)


class InstagramConfirmationConcurrencyTests(TransactionTestCase):
    def editor_review(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(self.settings(MEDIA_ROOT=directory))
        actor = get_user_model().objects.create_user(
            username="importer", email="actor@example.test"
        )
        EmailAddress.objects.create(user=actor, email=actor.email, verified=True)
        case = Case.objects.create(
            owner=get_user_model().objects.create_user(username="owner")
        )
        CaseMembership.objects.create(case=case, user=actor, role="editor")
        review = create_review(case, actor)
        self.addCleanup(self._clear_review, case, actor, review.pk)
        return case, actor, review

    def revoke_during_io(self, case, actor):
        def revoke_access():
            try:
                with transaction.atomic():
                    Case.objects.select_for_update(nowait=True).get(pk=case.pk)
                    CaseMembership.objects.filter(case=case, user=actor).delete()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(revoke_access).result(timeout=10)

    def test_staging_leaves_case_unlocked_and_rechecks_access_before_ready(self):
        case, actor, review = self.editor_review()
        storage = InstagramStagedFile._meta.get_field("file").storage
        save = storage.save

        def save_during_edit(*args):
            self.revoke_during_io(case, actor)
            return save(*args)

        with patch.object(storage, "save", side_effect=save_during_edit):
            with self.assertRaises(Http404):
                stage_upload(
                    case,
                    actor,
                    review.pk,
                    kind="source",
                    path="message_1.json",
                    upload=SimpleUploadedFile(
                        "message_1.json", source_page(message(content="Synthetic"))
                    ),
                )
        staged = review.files.get()
        self.assertFalse(staged.ready)
        self.assertTrue(storage.exists(staged.file.name))
        review.delete()
        self.assertFalse(storage.exists(staged.file.name))

    def test_supplement_read_leaves_case_unlocked_and_rechecks_access(self):
        case, actor, review = self.editor_review()
        stage_upload(
            case,
            actor,
            review.pk,
            kind="source",
            path="message_1.json",
            upload=SimpleUploadedFile(
                "message_1.json", source_page(message(content="Synthetic"))
            ),
        )
        confirm_review(
            case,
            actor,
            review.pk,
            manifest=review_snapshot(review)["manifest"],
            people={"River": {"name": "River"}, "Lake": {"name": "Lake"}},
        )

        self.assertEqual(publish_review.call(str(case.pk), str(review.pk)), 1)
        review.refresh_from_db()

        def open_during_edit(*args):
            self.revoke_during_io(case, actor)
            return open_private_file(*args)

        with patch(
            "phone.instagram_imports.open_private_file", side_effect=open_during_edit
        ):
            with self.assertRaises(Http404):
                create_review(case, actor, thread=review.thread)
        self.assertEqual(InstagramReview.objects.count(), 1)

    def test_copying_private_files_leaves_case_unlocked_and_rechecks_access(self):
        case, actor, review = self.editor_review()
        stage_upload(
            case,
            actor,
            review.pk,
            kind="source",
            path="message_1.json",
            upload=SimpleUploadedFile(
                "message_1.json", source_page(message(content="Synthetic"))
            ),
        )
        confirm_review(
            case,
            actor,
            review.pk,
            manifest=review_snapshot(review)["manifest"],
            people={"River": {"name": "River"}, "Lake": {"name": "Lake"}},
        )

        def open_during_edit(*args):
            self.revoke_during_io(case, actor)
            return open_private_file(*args)

        with patch(
            "phone.instagram_publication.open_private_file",
            side_effect=open_during_edit,
        ) as copied:
            self.assertIsNone(publish_review.call(str(case.pk), str(review.pk)))
        copied.assert_called_once()
        review.refresh_from_db()
        self.assertEqual(review.state, InstagramReview.State.FAILED)
        self.assertFalse(DocumentEvidence.objects.exists())

    def test_simultaneous_confirmations_share_one_delivery(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(self.settings(MEDIA_ROOT=directory))
        actor = get_user_model().objects.create_user(username="importer")
        case = Case.objects.create(owner=actor)
        review = create_review(case, actor)
        self.addCleanup(self._clear_review, case, actor, review.pk)
        stage_upload(
            case,
            actor,
            review.pk,
            kind="source",
            path="message_1.json",
            upload=SimpleUploadedFile(
                "message_1.json", source_page(message(content="Synthetic message."))
            ),
        )
        manifest = review_snapshot(review)["manifest"]
        barrier = Barrier(2)

        def confirm():
            try:
                barrier.wait(timeout=10)
                return confirm_review(
                    case, actor, review.pk, manifest=manifest, people={}
                ).delivery_id
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(confirm), pool.submit(confirm)
            self.assertEqual(first.result(timeout=10), second.result(timeout=10))
        self.assertEqual(
            TaskDelivery.objects.filter(
                task_path="phone.instagram_publication.publish_review"
            ).count(),
            1,
        )

    @staticmethod
    def _clear_review(case, actor, review_id):
        # Keep this fixture's file outside the workspace and remove it before flush.
        InstagramReview.objects.filter(
            pk=review_id, case=case, requested_by=actor
        ).delete()
