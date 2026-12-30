from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import Http404
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.tests.testing import verify_test_email
from cases import transfer
from cases.deletion import delete_case_record
from cases.models import Case, CaseMembership, CaseTransfer, CaseTransferReceipt
from cases.transfer_archive import (
    MAGIC,
    TransferError,
    decrypted_package,
    generate_identity,
    tools_available,
)
from cases.transfer_large_archive import LARGE_MAGIC
from cases.transfer_large_records import MAX_INDEX_BYTES
from cases.transfer_storage import exclusive_writer, original_path, workspace
from cases.transfer_tasks import dispose_transfer, run_case_transfer
from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.models import AnalysisReportIndex, AnalysisRun
from document.models import DocumentEvidence
from people.models import Person
from phone.instagram_parser import PARSER_VERSION
from phone.models import (
    CommunicationContext,
    InstagramSource,
    InstagramThread,
    MessageImageAttachment,
    TextMessageEvidence,
)
from text.models import TextEvidence

Status = CaseTransfer.Status
ORIGINAL = b"Synthetic original for case transfer.\n" * 256


@skipUnless(tools_available(), "Case transfer tests require age and age-keygen.")
class CaseTransferLifecycleTests(TransactionTestCase):
    def setUp(self):
        storage = self.enterContext(TemporaryDirectory())
        wrapping_identity, _ = generate_identity()
        self.enterContext(
            override_settings(
                MEDIA_ROOT=Path(storage),
                PANDECT_CASE_TRANSFER_ENABLED=True,
                PANDECT_CASE_TRANSFER_IDENTITY_KEY=wrapping_identity,
            )
        )
        users = get_user_model().objects
        self.source_owner = users.create_user(username="local-owner")
        self.source_editor = users.create_user(username="local-editor")
        self.importer = users.create_user(username="server-owner")
        self.unrelated = users.create_superuser(username="unrelated-owner")
        for user in (
            self.source_owner,
            self.source_editor,
            self.importer,
            self.unrelated,
        ):
            verify_test_email(user)
        self.source = Case.objects.create(
            owner=self.source_owner, name="Transfer fixture"
        )
        self.case_id = self.source.pk
        CaseMembership.objects.create(
            case=self.source, user=self.source_editor, role="editor"
        )
        self.document = DocumentEvidence.objects.create(
            case=self.source,
            uploaded_by=self.source_editor,
            title="Original document",
            file=SimpleUploadedFile(
                "original.txt", ORIGINAL, content_type="text/plain"
            ),
            is_archived=True,
            archive_changed_by=self.source_owner,
            archive_changed_at=timezone.now(),
        )

    def _run(self, job):
        # The service enqueues the real database task. Run its worker function
        # after the request transaction so the export can set snapshot isolation.
        run_case_transfer.call(str(job.pk))
        job.refresh_from_db()

    def _export(self):
        preview = transfer.export_preview(self.source)
        job, code = transfer.start_export(
            self.source_owner, self.source, preview["omissions"]
        )
        self.assertEqual(job.status, Status.QUEUED)
        self._run(job)
        self.assertEqual(job.status, Status.READY, job.error_message)
        with transfer.download(self.source_owner, job.pk) as package:
            ciphertext = package.read()
        self.enterContext(
            override_settings(PANDECT_CASE_TRANSFER_TRUSTED_SHA256={job.package_sha256})
        )
        self.assertNotIn(ORIGINAL, ciphertext)
        self.assertNotIn(code.encode(), ciphertext)
        self.assertEqual(job.bytes, len(ciphertext))
        return job, code, ciphertext

    def _upload(self, ciphertext):
        job = transfer.start_import(self.importer)
        token = transfer.claim_upload(
            self.importer, job.pk, claimed_bytes=len(ciphertext)
        )
        try:
            transfer.accept_upload(
                self.importer,
                job.pk,
                SimpleUploadedFile("case.pandect", ciphertext),
                token,
            )
        finally:
            transfer.release_upload(job.pk, token)
        job.refresh_from_db()
        self.assertEqual(job.status, Status.AWAITING_CODE)
        return job

    def _verify(self, job, code):
        transfer.unlock(self.importer, job.pk, code)
        self._run(job)
        self.assertEqual(job.status, Status.READY, job.error_message)
        self.assertEqual(bytes(job.wrapped_code), b"")

    def _publish(self, job, name="Hosted copy"):
        transfer.confirm_import(self.importer, job.pk, job.digest, name)
        self._run(job)

    def _assert_fresh_attempt_can_import(self, ciphertext, code):
        fresh = self._upload(ciphertext)
        self._verify(fresh, code)
        self._publish(fresh)
        self.assertEqual(fresh.status, Status.COMPLETE, fresh.error_message)
        self.assertEqual(fresh.receipt.case_id, self.case_id)

    def _assert_package_header(self, ciphertext, code, expected):
        with TemporaryFile() as package:
            package.write(ciphertext)
            package.seek(0)
            with decrypted_package(package, code, transfer.upload_limit()) as plain:
                self.assertEqual(plain.readline(), expected)

    def test_standard_package_preserves_verified_bagit_receipt(self):
        self._round_trip_receipt(MAGIC)

    def test_large_package_preserves_verified_bagit_receipt(self):
        self._round_trip_receipt(LARGE_MAGIC)

    def _round_trip_receipt(self, format_header):
        from document.tests.test_bagit import INVOICE, delivery, package

        files = delivery()
        files[INVOICE] = b"CAD 480\n"
        original = DocumentEvidence.objects.create(
            case=self.source,
            uploaded_by=self.source_editor,
            title="Supplier delivery",
            source="First office",
            file=SimpleUploadedFile("delivery.zip", package(files, root="Delivery/")),
        )
        run, _ = start_run(
            self.source_editor,
            self.case_id,
            "bagit_receipt",
            [{"kind": "document", "id": str(original.pk)}],
        )
        self.assertEqual(process_run(run.pk), str(run.result.pk))
        saved = run.result.data
        original.source = "Updated office"
        original.save(update_fields=["source"])
        if format_header == LARGE_MAGIC:
            with patch("cases.transfer_graph.MAX_MANIFEST", 1024):
                export, code, ciphertext = self._export()
        else:
            export, code, ciphertext = self._export()
        self._assert_package_header(ciphertext, code, format_header)
        delete_case_record(self.source, self.case_id)
        self.assertTrue(dispose_transfer(export.pk))
        self._assert_fresh_attempt_can_import(ciphertext, code)
        restored = AnalysisRun.objects.get(case_id=self.case_id, pk=run.pk).result
        self.assertEqual(restored.data, saved)
        self.assertEqual(restored.provenance["reported_source"], "First office")
        self.assertEqual(
            DocumentEvidence.objects.get(pk=original.pk).source, "Updated office"
        )
        self.assertEqual(restored.data["items"][1]["label"], "Changed")
        self.assertEqual(
            restored.data["items"][1]["anchors"][0]["member"], "Delivery/" + INVOICE
        )
        self.assertFalse(restored.findings.exists())

    def test_standard_package_preserves_verified_flight_fields(self):
        self._round_trip_flights(MAGIC)

    def test_large_package_preserves_verified_flight_fields(self):
        self._round_trip_flights(LARGE_MAGIC)

    def _round_trip_flights(self, format_header):
        from document.tests.test_travel import EARLY, LATE, email_bytes, reservation

        sources = []
        for name, data in (
            ("confirmation.eml", email_bytes()),
            (
                "amendment.eml",
                email_bytes(2, status="Amended", depart=LATE, markup=reservation()),
            ),
        ):
            item = DocumentEvidence.objects.create(
                case=self.source,
                uploaded_by=self.source_editor,
                title=name,
                file=SimpleUploadedFile(name, data),
            )
            sources.append({"kind": "document", "id": str(item.pk)})
        run, _ = start_run(self.source_editor, self.case_id, "travel_history", sources)
        self.assertEqual(process_run(run.pk), str(run.result.pk))
        saved = run.result.data
        if format_header == LARGE_MAGIC:
            with patch("cases.transfer_graph.MAX_MANIFEST", 1024):
                export, code, ciphertext = self._export()
        else:
            export, code, ciphertext = self._export()
        self._assert_package_header(ciphertext, code, format_header)
        delete_case_record(self.source, self.case_id)
        self.assertTrue(dispose_transfer(export.pk))
        self._assert_fresh_attempt_can_import(ciphertext, code)
        restored = AnalysisRun.objects.get(case_id=self.case_id, pk=run.pk).result
        self.assertEqual(restored.data, saved)
        anchor = next(
            a for a in restored.data["items"][1]["anchors"] if a["field"] == "departure"
        )
        self.assertEqual(anchor["value"], LATE)
        self.assertEqual(anchor["markup"], EARLY)
        self.assertFalse(restored.findings.exists())
        self.assertFalse(AnalysisReportIndex.objects.filter(result=restored).exists())

    def test_standard_package_preserves_verified_droid_claims(self):
        self._round_trip_droid(MAGIC)

    def test_large_package_preserves_verified_droid_claims(self):
        self._round_trip_droid(LARGE_MAGIC)

    def _round_trip_droid(self, format_header):
        from document.tests.test_droid import TIFF, claim, picture, report
        from image.models import ImageEvidence

        image = picture("TIFF")
        csv = report(claim(1, image, TIFF, mismatch=True))
        sources = []
        for model, kind, name, data in (
            (DocumentEvidence, "document", "report.csv", csv),
            (ImageEvidence, "image", "scan.jpg", image),
        ):
            item = model.objects.create(
                case=self.source,
                uploaded_by=self.source_editor,
                title=name,
                file=SimpleUploadedFile(name, data),
            )
            sources.append({"kind": kind, "id": str(item.pk)})
        run, _ = start_run(self.source_editor, self.case_id, "droid_report", sources)
        self.assertEqual(process_run(run.pk), str(run.result.pk))
        saved = run.result.data
        if format_header == LARGE_MAGIC:
            with patch("cases.transfer_graph.MAX_MANIFEST", 1024):
                export, code, ciphertext = self._export()
        else:
            export, code, ciphertext = self._export()
        self._assert_package_header(ciphertext, code, format_header)
        delete_case_record(self.source, self.case_id)
        self.assertTrue(dispose_transfer(export.pk))
        self._assert_fresh_attempt_can_import(ciphertext, code)
        restored = AnalysisRun.objects.get(case_id=self.case_id, pk=run.pk).result
        self.assertEqual(restored.data, saved)
        (entry,) = restored.data["items"]
        self.assertEqual(entry["anchors"][1]["line"], 2)
        self.assertEqual(entry["label"], "No preview for reported format")
        self.assertNotIn("file:/", str(restored.data))

    def test_standard_package_preserves_verified_attachment_parts(self):
        self._round_trip_comparison(MAGIC)

    def test_large_package_preserves_verified_attachment_parts(self):
        self._round_trip_comparison(LARGE_MAGIC)

    def _round_trip_comparison(self, format_header):
        from document.tests.test_email_attachments import CHANGED, RECEIPT, mail

        sources = []
        for name, data in (
            ("receipt.csv", RECEIPT),
            ("note.eml", mail(("same.csv", CHANGED), ("same.csv", RECEIPT))),
        ):
            item = DocumentEvidence.objects.create(
                case=self.source,
                uploaded_by=self.source_editor,
                title=name,
                file=SimpleUploadedFile(name, data),
            )
            sources.append({"kind": "document", "id": str(item.pk)})
        run, _ = start_run(
            self.source_editor, self.case_id, "email_attachments", sources
        )
        self.assertEqual(process_run(run.pk), str(run.result.pk))
        saved = run.result.data
        if format_header == LARGE_MAGIC:
            with patch("cases.transfer_graph.MAX_MANIFEST", 1024):
                export, code, ciphertext = self._export()
        else:
            export, code, ciphertext = self._export()
        self._assert_package_header(ciphertext, code, format_header)
        delete_case_record(self.source, self.case_id)
        self.assertTrue(dispose_transfer(export.pk))
        self._assert_fresh_attempt_can_import(ciphertext, code)
        restored = AnalysisRun.objects.get(case_id=self.case_id, pk=run.pk).result
        self.assertEqual(restored.data, saved)
        self.assertEqual(restored.data["items"][1]["anchors"][0]["email_part"], "3")
        self.assertFalse(AnalysisReportIndex.objects.filter(result=restored).exists())

    def test_restoring_to_same_owner_allows_encrypted_reexport(self):
        _, code, ciphertext = self._export()
        delete_case_record(self.source, self.case_id)
        self.importer = self.source_owner
        self._assert_fresh_attempt_can_import(ciphertext, code)
        self.source = Case.objects.get(pk=self.case_id)
        self._export()

    def test_standard_transfer_preserves_manifest_decisions(self):
        self._round_trip_manifest(MAGIC)

    def test_large_transfer_preserves_manifest_decisions(self):
        self._round_trip_manifest(LARGE_MAGIC)

    def _round_trip_manifest(self, header):
        from document.models import TravelerLink
        from document.tests.test_travel_manifest import MANIFEST, decisions

        roster = DocumentEvidence.objects.create(
            case=self.source,
            uploaded_by=self.source_editor,
            title="Harbour roster",
            file=SimpleUploadedFile("ferry.csv", MANIFEST),
        )
        person = Person.objects.create(case=self.source, first_name="Mara")
        url = reverse("core:evidence:travel_manifest", args=[self.case_id, roster.pk])
        self.client.force_login(self.source_editor)
        data = decisions(self.client.get(url), person)
        self.assertRedirects(self.client.post(url, data), url)
        if header == LARGE_MAGIC:
            with patch("cases.transfer_graph.MAX_MANIFEST", 1024):
                export, code, package = self._export()
        else:
            export, code, package = self._export()
        self._assert_package_header(package, code, header)
        delete_case_record(self.source, self.case_id)
        self.assertTrue(dispose_transfer(export.pk))
        self._assert_fresh_attempt_can_import(package, code)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.importer)
        response = self.client.get(url)
        self.assertContains(response, "2 published")
        self.assertContains(response, "2026-07-05T19:45Z")
        self.assertContains(response, "Lee, Marah")
        link = TravelerLink.objects.get()
        self.assertEqual((link.source_row, link.person_id), (2, person.pk))
        self.assertEqual(
            link.manifest.reviewed_by.historical_attribution.label,
            self.source_editor.username,
        )

    @override_settings(
        PANDECT_CASE_TRANSFER_MAX_BYTES=524288,
        PANDECT_CASE_TRANSFER_STORAGE_BYTES=5 * 524288,
    )
    def test_standard_export_rechecks_staging_after_package_limit_increase(self):
        pending = transfer.start_import(self.importer)
        preview = transfer.export_preview(self.source)
        with override_settings(PANDECT_CASE_TRANSFER_MAX_BYTES=65536):
            job, _ = transfer.start_export(
                self.source_owner, self.source, preview["omissions"]
            )
        self.assertEqual(job.reservation, 2 * 65536)
        with patch("cases.transfer_tasks.write_package") as write:
            self._run(job)
        write.assert_not_called()
        self.assertEqual(job.status, Status.FAILED)
        self.assertEqual(job.error, "staging_limit")
        self.assertEqual(job.reservation, 0)
        pending.refresh_from_db()
        self.assertEqual(pending.reservation, 4 * 524288)

    @override_settings(
        PANDECT_CASE_TRANSFER_MAX_BYTES=64 * 1024**2,
        PANDECT_CASE_TRANSFER_STORAGE_BYTES=4 * 64 * 1024**2,
    )
    def test_large_export_releases_staging_if_reservation_cannot_grow(self):
        preview = transfer.export_preview(self.source)
        job, _code = transfer.start_export(
            self.source_owner, self.source, preview["omissions"]
        )
        with patch("cases.transfer_graph.MAX_MANIFEST", 1):
            self._run(job)

        self.assertEqual(job.status, Status.FAILED)
        self.assertEqual(job.error, "staging_limit")
        self.assertEqual(job.reservation, 0)
        self.assertFalse(workspace(job.pk).exists())
        self.client.force_login(self.source_owner)
        status = self.client.get(reverse("cases:transfer_status", args=[job.pk]))
        self.assertContains(status, job.error_message)

    @override_settings(
        PANDECT_CASE_TRANSFER_MAX_BYTES=64 * 1024**2,
        PANDECT_CASE_TRANSFER_STORAGE_BYTES=1024**3,
    )
    def test_large_export_can_follow_expired_export_with_legacy_reservation(self):
        with patch("cases.transfer_graph.MAX_MANIFEST", 1):
            previous, _, _ = self._export()
            CaseTransfer.objects.filter(pk=previous.pk).update(
                reservation=640 * 1024**2,
                expires_at=timezone.now() - timedelta(minutes=1),
            )
            job, code, package = self._export()

        self.assertEqual(job.reservation, job.bytes)
        self._assert_package_header(package, code, LARGE_MAGIC)

    @override_settings(
        PANDECT_CASE_TRANSFER_MAX_BYTES=64 * 1024**2,
        PANDECT_CASE_TRANSFER_STORAGE_BYTES=768 * 1024**2,
    )
    def test_large_export_reports_staging_reserved_by_another_attempt(self):
        pending_import = transfer.start_import(self.importer)
        preview = transfer.export_preview(self.source)
        job, _ = transfer.start_export(
            self.source_owner, self.source, preview["omissions"]
        )
        with patch("cases.transfer_graph.MAX_MANIFEST", 1):
            self._run(job)

        self.assertEqual(job.status, Status.FAILED)
        self.assertEqual(job.error, "staging_limit")
        self.assertEqual(job.reservation, 0)
        self.assertFalse(workspace(job.pk).exists())
        reserved = pending_import.reservation
        pending_import.refresh_from_db()
        self.assertEqual(pending_import.reservation, reserved)

    @override_settings(
        PANDECT_CASE_TRANSFER_MAX_BYTES=64 * 1024**2,
        PANDECT_CASE_TRANSFER_STORAGE_BYTES=1024**3,
    )
    def test_large_encrypted_round_trip_preserves_records_and_originals(self):
        note = TextEvidence.objects.create(
            case=self.source,
            uploaded_by=self.source_editor,
            title="Retained text",
            body="Synthetic interview — second line.\n" * 128,
        )
        instagram_bytes = b'{"messages":[{"content":"Synthetic Instagram message"}]}'
        instagram = DocumentEvidence.objects.create(
            case=self.source,
            uploaded_by=self.source_editor,
            title="Instagram page",
            file=SimpleUploadedFile("message_1.json", instagram_bytes),
        )
        thread = InstagramThread.objects.create(
            case=self.source, title="Instagram thread", thread_path="inbox/synthetic"
        )
        page = InstagramSource.objects.create(
            thread=thread, document=instagram, page_number=1, path="message_1.json"
        )
        sender = Person.objects.create(case=self.source, first_name="Synthetic sender")
        message = TextMessageEvidence.objects.create(
            case=self.source,
            uploaded_by=self.source_editor,
            title="Instagram message",
            body="Synthetic Instagram message",
            sender=sender,
            group_source=instagram,
        )
        source = CommunicationContext.objects.create(
            case=self.source,
            message=message,
            source_document=instagram,
            source_sha256=instagram.sha256,
            source_row=1,
            source_start=0,
            source_end=1,
            parser_version=PARSER_VERSION,
            timezone="UTC",
            raw_sender="Synthetic sender",
            source_context={"json_pointer": "/messages/0"},
        )
        video_bytes = b"Synthetic Instagram video original."
        video = DocumentEvidence.objects.create(
            case=self.source,
            uploaded_by=self.source_editor,
            title="Instagram video",
            file=SimpleUploadedFile("video.mp4", video_bytes),
        )
        MessageImageAttachment.objects.create(
            context=source,
            kind="video",
            document=video,
            path="videos/video.mp4",
            part=1,
        )
        with patch("cases.transfer_graph.MAX_MANIFEST", 1024):
            export, code, ciphertext = self._export()

        self._assert_package_header(ciphertext, code, LARGE_MAGIC)
        delete_case_record(self.source, self.case_id)
        # The source-side worker would release the cancelled export's staging
        # before this fixture switches to the receiving installation.
        self.assertTrue(dispose_transfer(export.pk))

        job = self._upload(ciphertext)
        self._verify(job, code)
        self.assertFalse(Case.objects.filter(pk=self.case_id).exists())
        self.assertEqual(job.digest, export.digest)
        self.assertEqual(job.reservation, 8 * transfer.upload_limit() + MAX_INDEX_BYTES)
        with self.assertRaises(Http404):
            transfer.confirm_import(self.unrelated, job.pk, job.digest, "Other case")
        self._publish(job)

        self.assertEqual(job.status, Status.COMPLETE, job.error_message)
        self.assertEqual(job.receipt.case_id, self.case_id)
        self.assertEqual(job.receipt.case.owner, self.importer)
        self.assertEqual(job.reservation, 0)
        self.assertFalse(workspace(job.pk).exists())
        restored = TextEvidence.objects.get(pk=note.pk, case_id=self.case_id)
        self.assertEqual(restored.body, note.body)
        self.assertEqual(restored.sha256, note.sha256)
        self.assertEqual(restored.created_at, note.created_at)
        self.assertEqual(
            restored.uploaded_by.historical_attribution.label,
            self.source_editor.username,
        )
        document = DocumentEvidence.objects.get(
            pk=self.document.pk, case_id=self.case_id
        )
        self.assertTrue(document.is_archived)
        self.assertEqual(document.sha256, self.document.sha256)
        with document.file.open("rb") as original:
            self.assertEqual(original.read(), ORIGINAL)
        restored_page = InstagramSource.objects.get(pk=page.pk, thread=thread.pk)
        self.assertEqual(restored_page.document.sha256, instagram.sha256)
        with restored_page.document.file.open("rb") as original:
            self.assertEqual(original.read(), instagram_bytes)
        restored_source = CommunicationContext.objects.get(pk=source.pk)
        self.assertEqual(restored_source.source_context["json_pointer"], "/messages/0")
        with restored_source.image_attachments.get().document.file.open(
            "rb"
        ) as original:
            self.assertEqual(original.read(), video_bytes)

    def test_telegram_links_survive_encrypted_transfer_with_their_original(self):
        from socialmedia.models import PublicCapture, TelegramReview
        from socialmedia.tests.telegram_fixtures import ORIGIN, changed, export

        raw = export(changed())
        doc = DocumentEvidence.objects.create(
            case=self.source,
            uploaded_by=self.source_editor,
            title="Ferry posts",
            file=SimpleUploadedFile(
                "result.json", raw, content_type="application/json"
            ),
        )
        PublicCapture.objects.create(
            case=self.source,
            document=doc,
            source_url=ORIGIN,
            collected_at=timezone.now(),
        )
        person = Person.objects.create(case=self.source, first_name="Riley")
        url = reverse("core:evidence:telegram_post", args=[self.case_id, doc.pk, 1])
        self.client.force_login(self.source_editor)
        for selected in (person.pk, ""):
            page = self.client.get(url)
            self.assertEqual(
                self.client.post(
                    url,
                    {
                        "revision": page.context["form"].initial["revision"],
                        "person": selected,
                        "confirm": "on",
                        "reason": "Reviewed the ferry change.",
                    },
                ).status_code,
                302,
            )
        _, code, ciphertext = self._export()
        delete_case_record(self.source, self.case_id)
        self._assert_fresh_attempt_can_import(ciphertext, code)
        self.client.force_login(self.importer)
        page = self.client.get(url)
        self.assertContains(page, "Pier 4")
        self.assertContains(page, "Reviewed the ferry change.", count=2)
        self.assertContains(page, "Riley")
        self.assertIsNone(page.context["latest"].person_id)
        self.assertEqual(TelegramReview.objects.get(revision=1).person_id, person.pk)
        with page.context["capture"].document.file.open("rb") as source:
            self.assertEqual(source.read(), raw)
        self.client.force_login(self.source_editor)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_encrypted_round_trip_with_wrong_key_and_idempotent_retry(self):
        _export, code, ciphertext = self._export()
        self._assert_package_header(ciphertext, code, MAGIC)
        delete_case_record(self.source, self.case_id)
        self.assertFalse(Case.objects.filter(pk=self.case_id).exists())

        job = self._upload(ciphertext)
        with self.assertRaises(Http404):
            transfer.get_job(self.unrelated, job.pk)
        wrong_code, _ = generate_identity()
        transfer.unlock(self.importer, job.pk, wrong_code)
        self._run(job)
        self.assertEqual(job.status, Status.AWAITING_CODE)
        self.assertEqual(job.error, "key")
        self.assertEqual(bytes(job.wrapped_code), b"")
        self.assertFalse(Case.objects.filter(pk=self.case_id).exists())

        self._verify(job, code)
        self.assertFalse(Case.objects.filter(pk=self.case_id).exists())
        self._publish(job)
        self.assertEqual(job.status, Status.COMPLETE, job.error_message)
        restored = Case.objects.get(pk=self.case_id)
        self.assertEqual(restored.owner, self.importer)
        self.assertEqual(restored.name, "Hosted copy")
        self.assertFalse(restored.external_ai_enabled)
        self.assertFalse(restored.memberships.exists())
        self.assertFalse(workspace(job.pk).exists())

        retained = DocumentEvidence.objects.get(pk=self.document.pk)
        self.assertEqual(retained.sha256, self.document.sha256)
        self.assertEqual(retained.created_at, self.document.created_at)
        self.assertEqual(retained.archive_changed_at, self.document.archive_changed_at)
        self.assertTrue(retained.is_archived)
        self.assertFalse(retained.uploaded_by.is_active)
        self.assertEqual(
            retained.uploaded_by.historical_attribution.label,
            self.source_editor.username,
        )
        self.assertNotEqual(retained.file.name, self.document.file.name)
        with retained.file.open("rb") as file:
            self.assertEqual(file.read(), ORIGINAL)

        receipt = job.receipt
        self.assertEqual(receipt.case, restored)
        self.assertEqual(receipt.actor, self.importer)
        self.assertEqual(receipt.digest, job.digest)
        replay = self._upload(ciphertext)
        self._verify(replay, code)
        self._publish(replay, "Replay cannot rename")
        self.assertEqual(replay.status, Status.COMPLETE, replay.error_message)
        self.assertEqual(replay.receipt, receipt)
        self.assertEqual(CaseTransferReceipt.objects.filter(case=restored).count(), 1)
        restored.refresh_from_db()
        self.assertEqual(restored.name, "Hosted copy")

    def test_changed_omissions_require_review_without_discarding_local_work(self):
        preview = transfer.export_preview(self.source)
        job, _code = transfer.start_export(
            self.source_owner, self.source, preview["omissions"]
        )
        running = AnalysisRun.objects.create(
            case=self.source,
            requested_by=self.source_owner,
            operation="native_text",
            method_version="1",
            status=AnalysisRun.Status.RUNNING,
        )
        self._run(job)
        self.assertEqual(job.status, Status.READY, job.error_message)
        self.assertTrue(job.omissions_changed)
        self.assertEqual(job.manifest["omissions"], {"core.analysisrun": 1})
        with self.assertRaises(TransferError):
            transfer.download(self.source_owner, job.pk)
        with self.assertRaises(TransferError):
            transfer.acknowledge_export(self.source_owner, job.pk, "stale")
        transfer.acknowledge_export(self.source_owner, job.pk, job.digest)
        with transfer.download(self.source_owner, job.pk) as package:
            self.assertTrue(package.read(1))
        running.refresh_from_db()
        self.assertEqual(running.status, AnalysisRun.Status.RUNNING)

    def test_order_verification_limit_stops_import_before_publication(self):
        from core.analysis.services import start_run
        from core.analysis.worker import process_run
        from document.tests.test_app_orders import documents

        run, _ = start_run(
            self.source_owner,
            self.case_id,
            "native_text",
            [{"kind": "document", "id": str(doc.pk)} for doc in documents(self.source)],
        )
        process_run(run.pk)
        _export, code, ciphertext = self._export()
        job = self._upload(ciphertext)
        transfer.unlock(self.importer, job.pk, code)
        with (
            patch("cases.transfer_validation.MAX_ORDER_REPLAY_FILES", 1),
            patch("document.analysis.deterministic.run_parser") as parser,
        ):
            self._run(job)
        self.assertEqual(job.error, "order_limit")
        self.assertIn("app order", job.error_message)
        self.assertEqual(job.status, Status.FAILED)
        parser.assert_not_called()
        self.assertFalse(workspace(job.pk).exists())
        self.assertFalse(
            CaseTransferReceipt.objects.filter(case_id=self.case_id).exists()
        )
        self.assertEqual(
            Case.objects.get(pk=self.case_id).owner_id, self.source_owner.pk
        )

    def test_existing_case_conflict_leaves_its_original_and_owner_untouched(self):
        _export, code, ciphertext = self._export()
        job = self._upload(ciphertext)
        self._verify(job, code)
        self._publish(job)
        self.assertEqual(job.status, Status.FAILED)
        self.assertEqual(job.error, "conflict")
        self.assertFalse(
            CaseTransferReceipt.objects.filter(case_id=self.case_id).exists()
        )
        self.assertEqual(Case.objects.get(pk=self.case_id).owner, self.source_owner)
        with self.document.file.open("rb") as file:
            self.assertEqual(file.read(), ORIGINAL)

    def test_whole_case_deletion_cancels_confirmed_import(self):
        _export, code, ciphertext = self._export()
        old = self._upload(ciphertext)
        self._verify(old, code)
        transfer.confirm_import(self.importer, old.pk, old.digest, "Pending import")

        delete_case_record(self.source, self.case_id)
        self._run(old)
        self.assertEqual(old.status, Status.CANCELLED)
        self.assertFalse(Case.objects.filter(pk=self.case_id).exists())
        self.assertFalse(CaseTransferReceipt.objects.exists())
        with self.assertRaises(TransferError) as error:
            transfer.confirm_import(self.importer, old.pk, old.digest, "Old retry")
        self.assertEqual(error.exception.code, "expired")
        self.assertTrue(dispose_transfer(old.pk))
        self.assertFalse(workspace(old.pk).exists())

        self._assert_fresh_attempt_can_import(ciphertext, code)

    def test_whole_case_deletion_fences_unverified_package(self):
        _export, code, ciphertext = self._export()
        old = self._upload(ciphertext)
        transfer.unlock(self.importer, old.pk, code)
        old.refresh_from_db()
        self.assertEqual(old.status, Status.QUEUED)
        self.assertEqual(old.manifest, {})

        delete_case_record(self.source, self.case_id)
        self._run(old)
        self.assertEqual(old.status, Status.FAILED)
        self.assertEqual(old.error, "conflict")
        self.assertEqual(bytes(old.wrapped_code), b"")
        self.assertFalse(Case.objects.filter(pk=self.case_id).exists())
        self.assertFalse(CaseTransferReceipt.objects.exists())
        self.assertFalse(workspace(old.pk).exists())

        self._assert_fresh_attempt_can_import(ciphertext, code)

    def test_writer_lock_storage_failure_terminates_unclaimed_job(self):
        _export, code, ciphertext = self._export()
        job = self._upload(ciphertext)
        transfer.unlock(self.importer, job.pk, code)
        job.refresh_from_db()
        self.assertEqual(job.status, Status.QUEUED)
        self.assertTrue(job.wrapped_code)
        with patch("cases.transfer_tasks.exclusive_writer", side_effect=OSError):
            self._run(job)
        self.assertEqual(job.status, Status.FAILED)
        self.assertEqual(job.error, "storage")
        self.assertIsNone(job.generation)
        self.assertEqual(bytes(job.wrapped_code), b"")
        self.assertTrue(dispose_transfer(job.pk))
        self.assertFalse(workspace(job.pk).exists())

    def test_interrupted_publication_recovers_without_orphaning_final_files(self):
        _export, code, ciphertext = self._export()
        delete_case_record(self.source, self.case_id)
        job = self._upload(ciphertext)
        self._verify(job, code)
        transfer.confirm_import(self.importer, job.pk, job.digest, "Recovered")
        with (
            patch(
                "cases.transfer_tasks.transfer_publication.insert",
                side_effect=RuntimeError,
            ),
            self.assertLogs("core.background.transfer", "ERROR"),
            self.assertRaises(TransferError),
        ):
            self._run(job)
        job.refresh_from_db()
        self.assertEqual(job.status, Status.PUBLISHING)
        self.assertFalse(Case.objects.filter(pk=self.case_id).exists())
        self.assertEqual(len(job.final_keys), 1)
        orphan = original_path(job.final_keys[0], self.case_id)
        self.assertTrue(orphan.is_file())
        with exclusive_writer(job.pk), self.assertRaises(TransferError):
            transfer.retry_transfer(self.importer, job.pk)
        transfer.retry_transfer(self.importer, job.pk)
        self._run(job)
        self.assertEqual(job.status, Status.COMPLETE, job.error_message)
        self.assertFalse(orphan.exists())
        self.assertEqual(job.final_keys, [])
        retained = DocumentEvidence.objects.get(pk=self.document.pk)
        self.assertTrue(original_path(retained.file.name, self.case_id).is_file())

        CaseTransfer.objects.filter(pk=job.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        self.assertTrue(dispose_transfer(job.pk))
        self.assertFalse(CaseTransfer.objects.filter(pk=job.pk).exists())
        self.assertTrue(
            CaseTransferReceipt.objects.filter(case_id=self.case_id).exists()
        )
        self.assertTrue(original_path(retained.file.name, self.case_id).is_file())

    def test_failure_after_receipt_commit_cannot_unpublish_original(self):
        _export, code, ciphertext = self._export()
        delete_case_record(self.source, self.case_id)
        job = self._upload(ciphertext)
        self._verify(job, code)
        transfer.confirm_import(self.importer, job.pk, job.digest, "Committed")
        with (
            patch("cases.transfer_tasks._dispose", side_effect=RuntimeError),
            self.assertLogs("core.background.transfer", "ERROR"),
            self.assertRaises(TransferError),
        ):
            self._run(job)

        job.refresh_from_db()
        self.assertEqual(job.status, Status.COMPLETE)
        self.assertEqual(job.result_case_id, self.case_id)
        retained = DocumentEvidence.objects.get(pk=self.document.pk)
        receipt = job.receipt
        retry = transfer.confirm_import(self.importer, job.pk, job.digest, "Retry")
        self.assertEqual(retry.receipt, receipt)
        self.assertTrue(dispose_transfer(job.pk))
        self.assertEqual(Case.objects.get(pk=self.case_id).name, "Committed")
        with retained.file.open("rb") as file:
            self.assertEqual(file.read(), ORIGINAL)

    def test_truncated_and_appended_encrypted_packages_stay_unpublished(self):
        _export, code, ciphertext = self._export()
        delete_case_record(self.source, self.case_id)
        for bad_package in (ciphertext[:-1], ciphertext + b"unexpected"):
            with self.subTest(length=len(bad_package)):
                job = self._upload(bad_package)
                transfer.unlock(self.importer, job.pk, code)
                self._run(job)
                self.assertEqual(job.status, Status.FAILED)
                self.assertEqual(job.error, "untrusted")
                self.assertFalse(Case.objects.filter(pk=self.case_id).exists())
                self.assertFalse(workspace(job.pk).exists())

    def test_standard_transfer_preserves_assignment_readings(self):
        self._round_trip_assignments(MAGIC)

    def test_large_transfer_preserves_assignment_readings(self):
        self._round_trip_assignments(LARGE_MAGIC)

    def _round_trip_assignments(self, header):
        from image.models import AssignmentReview, ImageEvidence
        from image.tests.test_assignments import DAY, account_body, submission
        from image.tests.testing import jpeg_bytes

        event = ImageEvidence.objects.create(
            case=self.source,
            uploaded_by=self.source_editor,
            title="Depot",
            file=SimpleUploadedFile("depot.jpg", jpeg_bytes()),
        )
        records = {
            key: TextEvidence.objects.create(
                case=self.source,
                uploaded_by=self.source_editor,
                title=key,
                body=account_body(change),
            ).pk
            for key, change in (("schedule", "18:00"), ("report", "18:10"))
        }
        choose = reverse(
            "core:evidence:assignments", args=[self.case_id, event.pk], query=records
        )
        self.client.force_login(self.source_editor)
        for at in ("17:56", "18:03"):
            data = submission() | {"at": DAY + at}
            comparison = self.client.post(choose, data)
            self.assertEqual(comparison.status_code, 200)
            saved = self.client.post(
                choose, data | {"save": comparison.context["revision"]}
            )
            self.assertEqual(saved.status_code, 302)
        if header == LARGE_MAGIC:
            with patch("cases.transfer_graph.MAX_MANIFEST", 1024):
                export, code, package = self._export()
        else:
            export, code, package = self._export()
        self._assert_package_header(package, code, header)
        delete_case_record(self.source, self.case_id)
        self.assertTrue(dispose_transfer(export.pk))
        self._assert_fresh_attempt_can_import(package, code)
        self.assertEqual(self.client.get(saved.url).status_code, 404)
        self.client.force_login(self.importer)
        restored = self.client.get(saved.url)
        self.assertContains(restored, "Riley · Driver")
        self.assertContains(restored, "Morgan · Driver")
        reviews = AssignmentReview.objects.filter(case_id=self.case_id)
        self.assertEqual(
            reviews.get(current=False).snapshot["clock"]["at"], DAY + "17:56"
        )
        self.assertEqual(
            reviews.get(current=True).reviewed_by.historical_attribution.label,
            self.source_editor.username,
        )
