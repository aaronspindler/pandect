"""Private review, original-byte retention, and retry for Instagram imports."""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connections
from django.http import Http404
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from PIL import Image

from cases.models import Case, CaseMembership
from core.models import TaskDelivery
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from image.models import ImageEvidence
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
from phone.instagram_publication import expire_review, publish_review
from phone.models import (
    CommunicationContext,
    InstagramReview,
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

    def test_failed_publication_recovers_the_permanent_copy(self):
        self.stage("message_1.json", source_page(message(content="Synthetic line.")))
        self.confirm()
        with patch.object(
            TextMessageEvidence.objects, "bulk_create", side_effect=OSError
        ):
            self.assertIsNone(self.publish())
        self.assertEqual(self.review.state, InstagramReview.State.FAILED)
        self.assertFalse(DocumentEvidence.objects.exists())
        source = self.review.files.get()
        self.assertTrue(source.file.storage.exists(source.permanent_key))
        retry_review(self.case, self.actor, self.review.pk)
        self.assertEqual(self.publish(), 1)
        self.assertEqual(DocumentEvidence.objects.get().file.name, source.permanent_key)
        self.assertTrue(source.file.storage.exists(source.permanent_key))
        self.assertFalse(source.file.storage.exists(source.file.name))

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

    def test_supplement_resolves_only_the_missing_source_occurrence(self):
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
        original = DocumentEvidence.objects.get()
        message_id = TextMessageEvidence.objects.get().pk
        supplement = create_review(self.case, self.actor, thread=self.review.thread)
        self.stage(PICTURE, picture(), kind="media", review=supplement)
        self.confirm(review=supplement, people={})
        self.assertEqual(self.publish(supplement), 1)
        self.assertEqual(DocumentEvidence.objects.get().pk, original.pk)
        self.assertTrue(TextMessageEvidence.objects.filter(pk=message_id).exists())
        self.assertEqual(MessageImageAttachment.objects.count(), 2)
        self.assertEqual(ImageEvidence.objects.count(), 1)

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
