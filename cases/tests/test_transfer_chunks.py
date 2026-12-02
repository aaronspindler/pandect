from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import Http404
from django.test import TestCase, override_settings

from accounts.tests.testing import verify_test_email
from cases import transfer
from cases.models import CaseTransfer
from cases.transfer_archive import TransferError
from cases.transfer_storage import workspace
from core.evidence.uploads import TRANSFER_MULTIPART_OVERHEAD


@override_settings(
    PANDECT_CASE_TRANSFER_MAX_BYTES=12,
    PANDECT_CASE_TRANSFER_STORAGE_BYTES=256,
)
class TransferChunkTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = get_user_model().objects.create_user(username="transfer-owner")
        cls.unrelated = get_user_model().objects.create_superuser(username="unrelated")
        verify_test_email(cls.actor)
        verify_test_email(cls.unrelated)

    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=Path(directory)))
        self.enterContext(patch("cases.transfer.enabled", return_value=True))
        self.enterContext(patch("core.evidence.uploads.TRANSFER_CHUNK_BYTES", 4))
        self.job = transfer.start_import(self.actor)
        self.upload_id = uuid4()
        self.path = workspace(self.job.pk, self.upload_id) / "encrypted"

    def _put(self, content, offset, *, upload_id=None, total=8):
        upload_id = upload_id or self.upload_id
        upload = SimpleUploadedFile("fixture.pandect", content)
        token = transfer.claim_upload(
            self.actor,
            self.job.pk,
            claimed_bytes=upload.size,
            chunk=(upload_id, offset, total),
        )
        try:
            return transfer.accept_upload_chunk(
                self.actor,
                self.job.pk,
                upload,
                token,
                upload_id=upload_id,
                offset=offset,
                total=total,
            )
        finally:
            transfer.release_upload(self.job.pk, token)

    def test_workspace_rejects_unexpected_identifiers_and_directory_redirects(self):
        with self.assertRaises(TransferError):
            workspace("not-a-transfer-id")
        with self.assertRaises(TransferError):
            workspace(self.job.pk, "not-an-upload-id")
        directory = workspace(self.job.pk)
        directory.mkdir(parents=True)
        different_job = workspace(uuid4())
        different_job.mkdir()
        (directory / str(self.upload_id)).symlink_to(
            different_job, target_is_directory=True
        )
        with self.assertRaises(TransferError):
            workspace(self.job.pk, self.upload_id)

    def test_retries_ranges_safely_after_writing_an_uncommitted_tail(self):
        first = self._put(b"abcd", 0, total=7)
        self.assertEqual(first.status, CaseTransfer.Status.AWAITING_UPLOAD)
        self.assertEqual(first.bytes, 4)
        self.assertEqual(first.expected_upload_bytes, 7)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self._put(b"abcd", 0, total=7).bytes, 4)
        self.assertEqual(self.path.read_bytes(), b"abcd")

        with self.assertRaises(TransferError) as overlap:
            self._put(b"over", 3, total=7)
        self.assertEqual(overlap.exception.code, "state")

        # Simulate a request that terminated before it committed its offset.
        with self.path.open("ab") as target:
            target.write(b"stale")
        final = self._put(b"efg", 4, total=7)
        self.assertEqual(final.status, CaseTransfer.Status.AWAITING_CODE)
        self.assertEqual(final.input_generation, self.upload_id)
        self.assertEqual(final.bytes, 7)
        self.assertEqual(final.expected_upload_bytes, 7)
        self.assertEqual(self.path.read_bytes(), b"abcdefg")

    def test_rejects_oversized_or_mismatched_chunks_and_native_replacement(self):
        with self.assertRaises(TransferError) as oversized:
            self._put(b"abcde", 0)
        self.assertEqual(oversized.exception.code, "limit")
        with self.assertRaises(TransferError) as short:
            self._put(b"abc", 0)
        self.assertEqual(short.exception.code, "invalid")
        with self.assertRaises(TransferError) as ahead:
            self._put(b"bc", 1)
        self.assertEqual(ahead.exception.code, "state")
        self.assertFalse(self.path.exists())
        self._put(b"abcd", 0)

        with self.assertRaises(TransferError) as binding:
            self._put(b"efg", 4, upload_id=uuid4())
        self.assertEqual(binding.exception.code, "state")
        with self.assertRaises(TransferError) as total:
            self._put(b"efg", 4, total=9)
        self.assertEqual(total.exception.code, "state")
        with self.assertRaises(TransferError) as native:
            transfer.claim_upload(self.actor, self.job.pk, claimed_bytes=8)
        self.assertEqual(native.exception.code, "state")
        self.assertEqual(self.path.read_bytes(), b"abcd")

    @override_settings(PANDECT_CASE_TRANSFER_MAX_BYTES=24)
    def test_existing_attempt_remains_bound_by_its_original_reservation(self):
        # An instance created before a deployment's capacity increase has a
        # reservation based on the earlier package limit.
        self.assertEqual(self.job.reservation, 4 * 12)
        self.assertEqual(transfer.upload_attempt_limit(self.job), 12)
        with self.assertRaises(TransferError) as chunk:
            self._put(b"abcd", 0, total=13)
        self.assertEqual(chunk.exception.code, "limit")
        with self.assertRaises(TransferError) as claim:
            transfer.claim_upload(
                self.actor,
                self.job.pk,
                claimed_bytes=13 + TRANSFER_MULTIPART_OVERHEAD,
            )
        self.assertEqual(claim.exception.code, "limit")
        token = transfer.claim_upload(self.actor, self.job.pk, claimed_bytes=None)
        try:
            with self.assertRaises(TransferError) as actual_size:
                transfer.accept_upload(
                    self.actor,
                    self.job.pk,
                    SimpleUploadedFile("oversized.pandect", b"x" * 13),
                    token,
                )
        finally:
            transfer.release_upload(self.job.pk, token)
        self.assertEqual(actual_size.exception.code, "limit")
        self.assertFalse(self.path.exists())
        self.assertEqual(self._put(b"abcd", 0, total=12).bytes, 4)

    def test_rechecks_account_access_before_writing_each_chunk(self):
        chunk = (self.upload_id, 0, 8)
        with self.assertRaises(Http404):
            transfer.claim_upload(
                self.unrelated, self.job.pk, claimed_bytes=4, chunk=chunk
            )
        token = transfer.claim_upload(
            self.actor, self.job.pk, claimed_bytes=4, chunk=chunk
        )
        get_user_model().objects.filter(pk=self.actor.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            transfer.accept_upload_chunk(
                self.actor,
                self.job.pk,
                SimpleUploadedFile("package.pandect", b"abcd"),
                token,
                upload_id=self.upload_id,
                offset=0,
                total=8,
            )
        self.assertFalse(self.path.exists())
