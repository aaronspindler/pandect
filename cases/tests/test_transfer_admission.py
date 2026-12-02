from datetime import timedelta
from hashlib import sha256
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from cases import transfer
from cases.models import CaseTransfer
from cases.transfer_archive import TransferError
from cases.transfer_tasks import _require_package_trust, clean_case_transfer
from core.models.task_delivery import TaskDelivery
from core.tests.testing import EvidenceViewTestMixin


class TransferAdmissionTests(EvidenceViewTestMixin, TestCase):
    @override_settings(
        PANDECT_CASE_TRANSFER_MAX_BYTES=1024,
        PANDECT_CASE_TRANSFER_STORAGE_BYTES=4096,
    )
    def test_expired_empty_attempt_releases_capacity_and_new_attempt_has_cleanup(self):
        owner = self.users["owner"]
        with patch("cases.transfer.enabled", return_value=True):
            expired = transfer.start_import(owner)
            CaseTransfer.objects.filter(pk=expired.pk).update(
                expires_at=timezone.now() - timedelta(minutes=1)
            )
            ready = transfer.start_import(owner)
        expired.refresh_from_db()
        self.assertEqual(expired.reservation, 0)
        self.assertEqual(ready.reservation, 4096)
        delivery = TaskDelivery.objects.get(
            task_path=clean_case_transfer.module_path, run_after=ready.expires_at
        )
        self.assertEqual(delivery.args_kwargs["args"], [str(ready.pk)])

    def test_import_worker_capacity_is_shared_across_accounts(self):
        with patch("cases.transfer.enabled", return_value=True):
            first = transfer.start_import(self.users["owner"])
            second = transfer.start_import(self.users["editor"])
        first.status = CaseTransfer.Status.QUEUED
        first.save(update_fields=("status",))
        second.bytes = 1024
        with self.assertRaises(TransferError) as failure:
            transfer._reserve_import_work(second)
        self.assertEqual(failure.exception.code, "busy")

    def test_local_export_requires_owner_or_operator_approval(self):
        digest = sha256(b"synthetic encrypted case package").hexdigest()
        owner = self.users["owner"]
        editor = self.users["editor"]
        CaseTransfer.objects.create(
            actor=owner,
            case=self.case,
            direction=CaseTransfer.Direction.EXPORT,
            status=CaseTransfer.Status.READY,
            package_sha256=digest,
            expires_at=timezone.now() + timedelta(hours=1),
        )

        with self.settings(PANDECT_CASE_TRANSFER_TRUSTED_SHA256=frozenset()):
            _require_package_trust(owner.pk, digest)
            with self.assertRaises(TransferError) as failure:
                _require_package_trust(editor.pk, digest)
            self.assertEqual(failure.exception.code, "untrusted")
        with self.settings(PANDECT_CASE_TRANSFER_TRUSTED_SHA256={digest}):
            _require_package_trust(editor.pk, digest)
