from datetime import timedelta
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import IntegrityError, connection
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image

from core.analysis.catalogue import project_result
from core.analysis.services import start_run
from core.analysis.source_selection import snapshot_sources
from core.analysis.worker import process_run
from core.case_search import archive, cloudflare, exact, hosted, lifecycle, material
from core.case_search.index_hooks import EVIDENCE_KINDS
from core.case_search.tests.fixtures import CONFIG, search_chunk
from core.evidence.retention import set_evidence_archive
from core.evidence_chat import corpus, hosted_agent, jobs, selected, services
from core.evidence_chat.analysis_reports import read_analysis_material
from core.evidence_chat.checkpoints import source_row
from core.evidence_chat.tests.test_hosted_agent import GATEWAY, WORKER
from core.models import (
    AnalysisFindingSource,
    AnalysisResult,
    AnalysisReview,
    AnalysisRun,
    ChatTurn,
    EvidenceChat,
    ExtractedPassage,
    HostedSearchIndex,
    HostedSearchItem,
    HostedSearchRefresh,
    HostedSearchSource,
    ImportantItem,
    ImportantNote,
)
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from geo.models import VehicleLocationEvidence, VehicleLocationImport
from geo.trip_jobs import process_trips
from geo.trip_processing import prepare_case_trips
from image.models import ImageEvidence
from people.models import Person
from phone import call_history_jobs
from phone.models import (
    CallEvidenceAttachment,
    CallHistoryImport,
    CallHistoryRow,
    CallImportSource,
    CommunicationContext,
    FaceTimeEvidence,
    PhoneCallEvidence,
    ScreenshotMessageContext,
    ScreenshotMessageSource,
    TextMessageEvidence,
)
from vehicle.models import Vehicle


@override_settings(PANDECT_CLOUDFLARE_SEARCH=CONFIG)
class ArchiveSearchRefreshTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.users["owner"]
        self.case.external_ai_enabled = True
        self.case.external_analysis_approval = {
            "hosted_search": cloudflare.destination()
        }
        self.case.save()
        self.index = HostedSearchIndex.objects.create(
            case_key=self.case.pk,
            revision=self.case.external_ai_revision,
            account=CONFIG["account"],
            namespace=CONFIG["namespace"],
            provisioned=True,
            phase=len(material.surfaces()),
            cursor=uuid4(),
        )

    def stage_receipt(self, surface, kind, item, *, queued=False):
        source, _ = HostedSearchSource.objects.get_or_create(
            index=self.index, surface=surface, kind=kind, source_key=item.pk
        )
        lifecycle.prepare_window(self.case, source)
        receipt = HostedSearchItem.objects.get(source=source)
        if queued:
            return receipt
        receipt.status = "completed"
        receipt.remote_id = str(receipt.pk)
        receipt.save(update_fields=["status", "remote_id"])
        return receipt

    def archive(self, item, kind, *, archived=True):
        set_evidence_archive(self.owner, self.case.pk, kind, item.pk, archived=archived)

    def refresh_page(self):
        refresh = HostedSearchRefresh.objects.filter(
            index=self.index, superseded=False
        ).first()
        return archive._refresh_page(refresh, self.case) if refresh else None

    def stage_derivatives(self):
        for _ in range(24):
            if not archive.apply_refresh(self.index, self.case, self.refresh_page()):
                return
        self.fail("The derivative refresh did not finish.")

    def withdraw_source(self, item, receipts, *, kind="document"):
        self.archive(item, kind)
        for receipt in receipts:
            with self.subTest(upload=receipt.source.surface, kind=receipt.source.kind):
                self.assertIsNone(material.current_upload(self.case, receipt))
                if receipt.status == "queued":
                    with patch.object(cloudflare, "request") as request:
                        lifecycle.send_passages(self.index, [receipt])
                    request.assert_not_called()
        self.stage_derivatives()
        for receipt in receipts:
            with self.subTest(removal=receipt.source.surface, kind=receipt.source.kind):
                receipt.source.refresh_from_db()
                self.assertTrue(receipt.source.dirty)
                lifecycle.prepare_window(self.case, receipt.source)
                receipt.refresh_from_db()
                self.assertEqual(receipt.status, "delete")

    def restore_source(self, item, receipts, *, kind="document"):
        earlier = timezone.now()
        self.archive(item, kind, archived=False)
        self.stage_derivatives()
        for receipt in receipts:
            receipt.source.refresh_from_db()
            self.assertTrue(receipt.source.dirty)
            lifecycle.prepare_window(self.case, receipt.source)
            receipt.refresh_from_db()
            self.assertEqual(receipt.status, "queued")
            self.assertIsNotNone(material.current_upload(self.case, receipt))
            self.assertIsNone(material.read(self.case, receipt.source, through=earlier))
            receipt.status = "completed"
            receipt.save(update_fields=["status"])

    def message(self, body, *, occurred_at=None):
        recipient = Person.objects.create(
            case=self.case, first_name="Synthetic recipient"
        )
        return TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic message",
            body=body,
            occurred_at=occurred_at,
            sender=self.person,
            recipient=recipient,
        )

    def assert_preserved(self, receipt, offset):
        remote_id = receipt.remote_id
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, "completed")
        self.assertEqual(receipt.remote_id, remote_id)
        self.assertFalse(receipt.source.dirty)
        self.assertEqual(receipt.source.offset, offset)

    def result(self, *originals):
        inputs = snapshot_sources(
            self.case,
            [{"kind": EVIDENCE_KINDS[type(item)], "id": item.pk} for item in originals],
        )
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.owner,
            operation="entities",
            method_version="2",
            inputs=inputs,
            status="complete",
        )
        result = AnalysisResult.objects.create(
            case=self.case,
            run=run,
            data={
                "items": [
                    {
                        "label": "Identifier candidate",
                        "text": f"CASE-{100 + number}",
                        "source_ids": [entry["id"]],
                    }
                    for number, entry in enumerate(inputs)
                ]
            },
        )
        project_result(result)
        return result

    @patch.object(cloudflare, "request")
    def test_finding_type_filter_checks_cited_original_before_storage(self, request):
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic document",
            file=ContentFile(b"Retained text", name="note.txt"),
        )
        text = self.text()
        result = self.result(document, text)
        excluded, matching = (
            self.stage_receipt("finding", "", finding)
            for finding in result.findings.order_by("item_index")
        )
        original = self.stage_receipt("original", "text", text)
        filters = {"record_type": "text"}
        # The second finding cites only the text, even though the run used both.
        found = material.read(self.case, matching.source, filters=filters)
        self.assertEqual(found.locator["evidence_id"], str(text.pk))
        request.return_value = {
            "chunks": [
                search_chunk(excluded.filename, "CASE-100"),
                search_chunk(original.filename, "café"),
            ]
        }
        warnings = set()
        with patch.object(
            document.file.storage, "exists", side_effect=OSError
        ) as probe:
            hits = hosted.hits(
                self.case,
                self.owner,
                "café",
                filters=filters,
                interactive=True,
                warnings=warnings,
            )
        probe.assert_not_called()
        self.assertFalse(warnings)
        self.assertEqual([quote for _, _, quote in hits], ["café"])

    def test_report_coverage_distinguishes_archived_and_missing_originals(self):
        baseline = material.source_coverage(self.case, self.index)
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic document",
            file=ContentFile(b"Retained text", name="note.txt"),
        )
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(document.pk)}],
        )
        process_run(run.pk)
        report = self.stage_receipt("report", "", run.result)
        counts, _ = material.source_coverage(self.case, self.index)
        self.assertEqual(counts["indexed"], 1)

        self.archive(document, "document")
        warnings = set()
        self.assertIsNone(material.read(self.case, report.source, warnings=warnings))
        self.assertFalse(warnings)
        self.assertEqual(material.source_coverage(self.case, self.index), baseline)
        self.stage_derivatives()
        report.source.refresh_from_db()
        lifecycle.prepare_window(self.case, report.source)
        self.assertTrue(report.source.unavailable_since_indexing)
        with self.assertNumQueries(1):
            self.assertEqual(material.source_coverage(self.case, self.index), baseline)

        self.archive(document, "document", archived=False)
        self.stage_derivatives()
        restored = self.stage_receipt("report", "", run.result)
        counts, categories = material.source_coverage(self.case, self.index)
        self.assertEqual(counts["indexed"], 1)
        self.assertEqual(categories["indexed"], "Saved analysis")

        document.file.storage.delete(document.file.name)
        self.assertIsNone(material.read(self.case, restored.source, warnings=warnings))
        self.assertEqual(warnings, {"search_original_missing"})
        restored.source.offset = 0
        lifecycle.prepare_window(self.case, restored.source)
        counts, categories = material.source_coverage(self.case, self.index)
        self.assertEqual(counts["unavailable"], 1)
        self.assertEqual(categories["unavailable"], "Saved analysis")

    def test_archive_and_restore_refresh_only_affected_result_material(self):
        changing, sibling, unrelated = self.text(), self.text(), self.text()
        result = self.result(changing, sibling)
        affected = [
            self.stage_receipt("report", "", result),
            *(
                self.stage_receipt("finding", "", finding)
                for finding in result.findings.all()
            ),
        ]
        original = self.stage_receipt("original", "text", changing)
        kept = self.stage_receipt("original", "text", unrelated)
        kept_offset = kept.source.offset
        phase, cursor = self.index.phase, self.index.cursor

        self.archive(changing, "text")

        original.refresh_from_db()
        self.assertEqual(original.status, "delete")
        self.assertFalse(original.source.dirty)
        self.assertTrue(
            HostedSearchRefresh.objects.filter(
                index=self.index, source_key=changing.pk
            ).exists()
        )
        for receipt in affected:
            receipt.source.refresh_from_db()
            self.assertFalse(receipt.source.dirty)
        with patch.object(
            archive, "_affected_results", wraps=archive._affected_results
        ) as discover:
            self.stage_derivatives()
        discover.assert_called_once()
        for receipt in affected:
            receipt.source.refresh_from_db()
            self.assertTrue(receipt.source.dirty)
            lifecycle.prepare_window(self.case, receipt.source)
            receipt.refresh_from_db()
            self.assertEqual(receipt.status, "delete")
        self.index.refresh_from_db()
        self.assertEqual((self.index.phase, self.index.cursor), (phase, cursor))
        self.assert_preserved(kept, kept_offset)

        # Restore also works when discovery has no existing source row to update.
        removed = [receipt.source for receipt in (original, *affected)]
        HostedSearchSource.objects.filter(pk__in=[row.pk for row in removed]).delete()
        self.archive(changing, "text", archived=False)
        self.stage_derivatives()
        for row in removed:
            source = HostedSearchSource.objects.get(
                index=self.index,
                surface=row.surface,
                kind=row.kind,
                source_key=row.source_key,
            )
            self.assertTrue(source.dirty)
            lifecycle.prepare_window(self.case, source)
            self.assertTrue(
                HostedSearchItem.objects.filter(source=source, status="queued").exists()
            )
        self.index.refresh_from_db()
        self.assertEqual((self.index.phase, self.index.cursor), (phase, cursor))
        self.assert_preserved(kept, kept_offset)

    def legacy_result(self, kind, changing, *, original=None):
        original, sibling = original or self.text(), self.text()
        result = self.result(original, sibling)
        receipts = [
            self.stage_receipt("finding", "", finding)
            for finding in result.findings.all()
        ]
        # Simulate an OCR result indexed before it moved out of Findings.
        AnalysisRun.objects.filter(pk=result.run_id).update(operation="ocr")
        passage = ExtractedPassage.objects.create(
            case=self.case,
            result=result,
            kind="text",
            evidence_id=sibling.pk,
            evidence_sha256=sibling.sha256,
            item_index=2,
            text="Synthetic retained passage from the sibling original.",
        )
        receipts.append(self.stage_receipt("passage", "", passage))
        AnalysisFindingSource.objects.create(
            case=self.case,
            finding_id=receipts[0].source.source_key,
            source_id=uuid4(),
            kind=kind,
            evidence_id=changing.pk,
            source_sha256=changing.sha256,
        )
        return result, receipts

    def test_archive_tracks_legacy_finding_source_for_entire_result(self):
        changing = self.text()
        _, receipts = self.legacy_result("text", changing)
        passage_receipt = receipts[-1]
        self.archive(changing, "text")
        self.assertIsNone(material.read(self.case, passage_receipt.source))
        self.stage_derivatives()

        for receipt in receipts:
            receipt.source.refresh_from_db()
            self.assertTrue(receipt.source.dirty)
            lifecycle.prepare_window(self.case, receipt.source)
            receipt.refresh_from_db()
            self.assertEqual(receipt.status, "delete")

        self.archive(changing, "text", archived=False)
        self.stage_derivatives()
        passage_receipt.source.refresh_from_db()
        self.assertTrue(passage_receipt.source.dirty)
        lifecycle.prepare_window(self.case, passage_receipt.source)
        passage_receipt.refresh_from_db()
        self.assertEqual(passage_receipt.status, "queued")

    def export(self):
        return DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic export",
            file=ContentFile(
                b"Sender,Text\nSynthetic,Contact example@example.test\n",
                name="export.csv",
            ),
        )

    def note(self, **target):
        return ImportantNote.objects.create(
            item=ImportantItem.objects.create(case=self.case, **target),
            author=self.owner,
            body="Investigator note on imported evidence.",
        )

    def source_count(self):
        counts, _ = material.source_coverage(self.case, self.index)
        return counts.total()

    def assert_export_refresh(self, document, receipts, *, removed):
        before = self.source_count()
        cutoff = timezone.now()
        locators = [
            material.read(self.case, receipt.source).locator for receipt in receipts
        ]
        self.archive(document, "document")
        # Outbound verification must fail immediately, before a worker runs.
        self.assertEqual(self.source_count(), before - removed)
        for receipt, locator in zip(receipts, locators, strict=True):
            self.assertIsNone(material.current_upload(self.case, receipt))
            self.assertIsNone(material.read(self.case, receipt.source, through=cutoff))
            if locator["surface"] in ("attachment", "original"):
                self.assertIsNotNone(
                    corpus.read_saved_window(
                        self.case, locator, 0, 1, include_archived=True
                    )
                )
        self.stage_derivatives()
        for receipt in receipts:
            receipt.source.refresh_from_db()
            self.assertTrue(receipt.source.dirty)
            lifecycle.prepare_window(self.case, receipt.source)
            receipt.refresh_from_db()
            self.assertEqual(receipt.status, "delete")
        self.archive(document, "document", archived=False)
        self.stage_derivatives()
        self.assertEqual(self.source_count(), before)
        for receipt in receipts:
            receipt.source.refresh_from_db()
            self.assertTrue(receipt.source.dirty)
            lifecycle.prepare_window(self.case, receipt.source)
            receipt.refresh_from_db()
            self.assertEqual(receipt.status, "queued")
            self.assertIsNotNone(material.current_upload(self.case, receipt))
            self.assertIsNone(material.read(self.case, receipt.source, through=cutoff))

    def imported_message(self):
        message = self.message("Contact example@example.test")
        document = self.export()
        CommunicationContext.objects.create(
            case=self.case,
            message=message,
            source_document=document,
            source_sha256=document.sha256,
            source_row=1,
            source_start=0,
            source_end=1,
            parser_version="fixture",
            timezone="UTC",
            raw_sender="Synthetic",
        )
        return document, message

    def test_document_archive_refreshes_its_imported_message_and_note(self):
        document, message = self.imported_message()
        note = self.note(evidence_kind="text-message", evidence_id=message.pk)
        self.assert_export_refresh(
            document,
            [
                self.stage_receipt("original", "text-message", message),
                self.stage_receipt("note", "", note),
            ],
            removed=3,
        )

    def count_note(self):
        turn = ChatTurn.objects.create(
            case=self.case,
            chat=EvidenceChat.objects.create(
                case=self.case, created_by=self.owner, title="Count"
            ),
            asked_by=self.owner,
            submission_id=uuid4(),
            ordinal=1,
            question="How many records mention the airport?",
            status="complete",
            plan={
                "count_revision": exact.source_revision(self.case),
                "exact_count": {"body_only": False, "query": "airport"},
            },
        )
        return self.stage_receipt("note", "", self.note(chat_turn=turn))

    def assert_withdrawn_note(self, receipt):
        receipt.source.refresh_from_db()
        self.assertTrue(receipt.source.dirty)
        self.assertIsNone(material.current_upload(self.case, receipt))
        pending = self.source_count()
        lifecycle.prepare_window(self.case, receipt.source)
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, "delete")
        self.assertEqual(self.source_count(), pending - 1)
        receipt.delete()
        self.assertEqual(self.source_count(), pending - 1)

    def test_count_note_withdraws_from_coverage_when_its_source_is_archived(self):
        original = self.text()
        receipt = self.count_note()
        self.archive(original, "text")
        self.stage_derivatives()
        self.assert_withdrawn_note(receipt)

    def test_adding_a_record_rechecks_a_count_note_but_not_an_original_note(self):
        original = self.text()
        active = self.stage_receipt(
            "note", "", self.note(evidence_kind="text", evidence_id=original.pk)
        )
        receipt = self.count_note()
        self.index.status = "ready"
        self.index.save()
        self.text()
        self.index.refresh_from_db()
        self.assertEqual(self.index.status, "queued")
        self.assert_withdrawn_note(receipt)
        self.assert_preserved(active, active.source.offset)

    def test_export_refresh_follows_analysis_reviews_and_indirect_reply_notes(self):
        document, message = self.imported_message()
        original = self.stage_receipt("original", "text-message", message)
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.owner,
            operation="entities",
            method_version="2",
            status="complete",
            inputs=snapshot_sources(
                self.case, [{"kind": "text-message", "id": message.pk}]
            ),
        )
        result = AnalysisResult.objects.create(case=self.case, run=run)
        review = AnalysisReview.objects.create(
            case=self.case,
            result=result,
            reviewed_by=self.owner,
            decision="unresolved",
            comment="Check this export.",
        )
        receipts = [self.stage_receipt("review", "", review)]
        prior = original
        for mode in ("full", ""):
            turn = ChatTurn.objects.create(
                case=self.case,
                chat=EvidenceChat.objects.create(
                    case=self.case, created_by=self.owner, title="Thread"
                ),
                asked_by=self.owner,
                submission_id=uuid4(),
                ordinal=1,
                question="Review?",
                status="complete",
                mode=mode,
                plan={"review_version": 4},
            )
            found = material.read(self.case, prior.source)
            source_row(turn, found.locator, "match" if mode else "context").save()
            prior = self.stage_receipt("note", "", self.note(chat_turn=turn))
            receipts.append(prior)
        for archived in (True, False):
            self.archive(document, "document", archived=archived)
            self.stage_derivatives()
            for receipt in receipts:
                receipt.source.refresh_from_db()
                self.assertTrue(receipt.source.dirty)
                self.assertEqual(
                    material.current_upload(self.case, receipt) is None, archived
                )
                lifecycle.prepare_window(self.case, receipt.source)
                receipt.refresh_from_db()
                self.assertEqual(receipt.status, "delete" if archived else "queued")

    def test_export_archive_withdraws_a_report_when_the_child_was_not_sampled(self):
        document, message = self.imported_message()
        selected = [{"kind": "text", "id": self.text().pk} for _ in range(64)]
        selected.append({"kind": "text-message", "id": message.pk})
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.owner,
            operation="entities",
            method_version="2",
            status="complete",
            inputs=snapshot_sources(self.case, selected),
        )
        result = AnalysisResult.objects.create(
            case=self.case,
            run=run,
            data={
                "items": [
                    {
                        "label": "Identifier candidate",
                        "text": "CASE-EXPORTED",
                        "source_ids": [run.inputs[-1]["id"]],
                    }
                ]
            },
        )
        project_result(result)
        receipt = self.stage_receipt("report", "", result)
        finding = self.stage_receipt("finding", "", result.findings.get())
        locator = material.read(self.case, receipt.source).locator
        self.assertEqual(locator["selected_count"], 65)
        self.assertNotIn(
            corpus.dependency("text-message", message.pk), locator["dependencies"]
        )
        self.assert_export_refresh(document, [receipt, finding], removed=4)

    def test_document_archive_refreshes_imported_calls_notes_and_transcripts(self):
        document = self.export()
        source = CallImportSource.objects.create(
            case=self.case, label="Synthetic line", created_by=self.owner
        )
        batch = CallHistoryImport.objects.create(
            case=self.case,
            document=document,
            source=source,
            source_sha256=document.sha256,
            source_label=source.label,
            uploaded_by=self.owner,
            requested_by=self.owner,
            timezone="UTC",
            parser_version="fixture",
            status=CallHistoryImport.Status.COMPLETED,
        )
        recipient = Person.objects.create(case=self.case, first_name="Recipient")
        receipts = []
        for number, (kind, model, field) in enumerate(
            (
                ("phone-call", PhoneCallEvidence, "phone_call"),
                ("facetime", FaceTimeEvidence, "facetime"),
            ),
            start=2,
        ):
            row = CallHistoryRow.objects.create(
                batch=batch,
                number=number,
                kind=kind,
                direction="incoming",
                occurred_at=timezone.now(),
                disposition=CallHistoryRow.Disposition.PUBLISHED,
            )
            call = model.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title="Imported call",
                import_row=row,
                occurred_at=row.occurred_at,
                sender=self.person,
                recipient=recipient,
            )
            attachment = CallEvidenceAttachment.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                transcript="Transcript text.",
                **{field: call},
            )
            note = self.note(evidence_kind=kind, evidence_id=call.pk)
            receipts.extend(
                [
                    self.stage_receipt("original", kind, call),
                    self.stage_receipt("attachment", kind, attachment),
                    self.stage_receipt("note", "", note),
                ]
            )
        self.assert_export_refresh(document, receipts, removed=7)

    def test_document_archive_refreshes_location_and_note(self):
        document = self.export()
        batch = VehicleLocationImport.objects.create(
            case=self.case,
            document=document,
            uploaded_by=self.owner,
            timezone="UTC",
            completed_at=timezone.now(),
            status="complete",
        )
        location = VehicleLocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            vehicle=Vehicle.objects.create(case=self.case, make="Synthetic"),
            title="Observation",
            address="Test Street",
            import_batch=batch,
            source_row=2,
            raw_row={"Heading": 'East "bound"', "Stop": "End of route"},
        )
        record_type = {"record_type": "vehicle-location"}
        result = exact.search(
            self.case, self.owner, 'East "bound"', filters=record_type
        )
        found, start, word = result.hits[0]
        self.assertEqual(found.text[start : start + len(word)], 'East "bound"')
        for term in ('"Heading":', '", "Stop": "', "Heading"):
            self.assertEqual(
                exact.search(
                    self.case, self.owner, term, filters=record_type
                ).occurrences,
                0,
            )
        legacy = corpus.material(
            self.case,
            "original",
            "vehicle-location",
            location,
            False,
            size=1600,
            hosted_metadata=True,
            legacy_text=True,
        )
        self.assertIn('"Heading":', legacy.text)
        self.assertIsNone(corpus.read_window(self.case, legacy.locator))
        self.assertEqual(
            corpus.read_saved_window(self.case, legacy.locator, 0, 1600)["text"],
            legacy.text,
        )
        note = self.note(evidence_kind="vehicle-location", evidence_id=location.pk)
        self.assert_export_refresh(
            document,
            [
                self.stage_receipt("original", "vehicle-location", location),
                self.stage_receipt("note", "", note),
            ],
            removed=3,
        )

    def test_export_archive_withdraws_legacy_links_absent_from_run_inputs(self):
        document, message = self.imported_message()
        sibling = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Separate source",
            file=ContentFile(b"Retained text", name="note.txt"),
        )
        result, receipts = self.legacy_result("text-message", message, original=sibling)
        choices = [f"finding:{result.findings.get(item_index=1).pk}"]
        selection = selected.resolve(self.case, choices)
        receipts.append(self.stage_receipt("report", "", result))
        copy = self.empty_report(result.run.inputs, finding=result)
        copied = self.stage_receipt("report", "", copy)
        receipts.append(copied)
        warnings = set()
        with patch.object(sibling.file.storage, "exists", side_effect=OSError) as probe:
            with self.assertRaisesMessage(
                cloudflare.HostedSearchError, "search_storage_unavailable"
            ):
                material.current_upload(self.case, copied)
            probe.assert_called_once_with(sibling.file.name)
            probe.reset_mock()
            self.withdraw_source(document, receipts)
            with self.assertRaisesMessage(ValidationError, selected.UNAVAILABLE):
                selected.resolve(self.case, choices, saved=True)
            for receipt in receipts:
                self.assertIsNone(
                    material.read(self.case, receipt.source, warnings=warnings)
                )
            probe.assert_not_called()
            self.assertFalse(warnings)
        self.restore_source(document, receipts)
        self.assertEqual(
            selected.resolve(self.case, choices).snapshot, selection.snapshot
        )

    def test_individual_archive_withdraws_legacy_report_and_copy(self):
        _, message = self.imported_message()
        result, _ = self.legacy_result("text-message", message)
        copy = self.empty_report([result.run.inputs[1] | {"result_id": str(result.pk)}])
        receipts = [self.stage_receipt("report", "", item) for item in (result, copy)]
        self.withdraw_source(message, receipts, kind="text-message")
        self.restore_source(message, receipts, kind="text-message")

    def test_export_archive_withdraws_results_copying_legacy_siblings(self):
        document, message = self.imported_message()
        result, _ = self.legacy_result("text-message", message)
        sibling = result.run.inputs[1]
        receipts = []
        for _ in range(2):
            downstream, _ = start_run(
                self.owner,
                self.case.pk,
                "entities",
                [
                    {
                        "kind": "text",
                        "id": sibling["evidence_id"],
                        "result_id": str(result.pk),
                    }
                ],
            )
            process_run(downstream.pk)
            result = downstream.result
            receipts.append(self.stage_receipt("report", "", result))
            receipts.append(self.stage_receipt("finding", "", result.findings.get()))
        self.withdraw_source(document, receipts)
        self.restore_source(document, receipts)

    def empty_report(self, inputs, *, finding=None):
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.owner,
            operation="question_synthesis" if finding else "entities",
            method_version="1",
            inputs=inputs,
            parameters={
                "question": "What was extracted?",
                "finding_refs": [{"result_id": str(finding.pk), "item_index": 1}],
            }
            if finding
            else {},
            status="empty",
        )
        report = AnalysisResult.objects.create(case=self.case, run=run, data={})
        project_result(report)
        return report

    def test_export_archive_withdraws_synthesis_citing_legacy_finding(self):
        document, message = self.imported_message()
        result, _ = self.legacy_result("text-message", message)
        report = self.empty_report(result.run.inputs, finding=result)
        copied = self.empty_report(
            [report.run.inputs[1] | {"result_id": str(report.pk)}]
        )
        receipts = [
            self.stage_receipt("report", "", saved) for saved in (report, copied)
        ]
        self.withdraw_source(document, receipts)
        self.restore_source(document, receipts)

    def test_export_archive_checks_earlier_inputs_without_findings(self):
        document, message = self.imported_message()
        inputs = snapshot_sources(
            self.case,
            [
                {"kind": "text", "id": self.text().pk},
                {"kind": "text-message", "id": message.pk},
            ],
        )
        report = self.empty_report(inputs)
        for _ in range(2):
            report = self.empty_report([inputs[0] | {"result_id": str(report.pk)}])
        receipts = [self.stage_receipt("report", "", report)]
        self.withdraw_source(document, receipts)
        self.restore_source(document, receipts)

    def test_cached_prior_results_must_exist_at_the_cutoff(self):
        parent = self.result(self.text(), self.text())
        inputs = parent.run.inputs
        reports = (
            self.empty_report([inputs[0] | {"result_id": str(parent.pk)}]),
            self.empty_report(inputs, finding=parent),
        )
        cutoff = timezone.now()
        later = cutoff + timedelta(seconds=1)
        AnalysisResult.objects.filter(pk=parent.pk).update(created_at=later)
        for report in reports:
            with self.subTest(operation=report.run.operation):
                source = HostedSearchSource(
                    surface="report", kind="", source_key=report.pk
                )
                self.assertIsNotNone(material.read(self.case, source, through=later))
                self.assertIsNone(material.read(self.case, source, through=cutoff))

    def test_copied_synthesis_rechecks_the_exact_finding_and_its_inputs(self):
        parent = self.result(self.text(), self.text())
        other = self.result(self.text(), self.text())
        inputs = parent.run.inputs
        for cited, index in ((parent, 999), (other, 1)):
            with self.subTest(index=index):
                report = self.empty_report(inputs, finding=parent)
                copied = self.empty_report([inputs[0] | {"result_id": str(report.pk)}])
                direct = self.stage_receipt("report", "", report)
                derived = self.stage_receipt("report", "", copied)
                ref = {"result_id": str(cited.pk), "item_index": index}
                AnalysisRun.objects.filter(pk=report.run_id).update(
                    parameters=report.run.parameters | {"finding_refs": [ref]}
                )
                self.assertIsNone(material.current_upload(self.case, direct))
                self.assertIsNone(material.current_upload(self.case, derived))

    def test_prior_result_checks_reject_invalid_and_excessive_links(self):
        (entry,) = snapshot_sources(self.case, [{"kind": "text", "id": self.text().pk}])
        report = self.empty_report([entry])
        for _ in range(8):
            prior = report
            report = self.empty_report([entry | {"result_id": str(prior.pk)}])
        receipt = self.stage_receipt("report", "", report)
        self.assertIsNotNone(material.current_upload(self.case, receipt))
        with self.settings(PANDECT_ANALYSIS_MAX_SOURCES=7):
            self.assertIsNone(material.current_upload(self.case, receipt))
        with self.settings(PANDECT_ANALYSIS_MAX_BYTES=1):
            self.assertIsNone(material.current_upload(self.case, receipt))

        extra = self.empty_report([entry | {"result_id": str(report.pk)}])
        source = HostedSearchSource(surface="report", kind="", source_key=extra.pk)
        self.assertIsNone(material.read(self.case, source))
        unrelated = self.result(self.text())
        for invalid in ("malformed", str(prior.pk), str(uuid4()), str(unrelated.pk)):
            with self.subTest(reference=invalid):
                AnalysisRun.objects.filter(pk=prior.run_id).update(
                    inputs=[entry | {"result_id": invalid}]
                )
                self.assertIsNone(material.current_upload(self.case, receipt))

    def test_document_archive_refreshes_its_imported_message(self):
        standalone = self.message("Message without an export.")
        self.stage_receipt("original", "text-message", standalone)
        document, message = self.imported_message()
        receipt = self.stage_receipt("original", "text-message", message)
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "entities",
            [{"kind": "text-message", "id": str(message.pk)}],
        )
        process_run(run.pk)
        receipts = [
            receipt,
            self.stage_receipt("report", "", run.result),
            self.stage_receipt("finding", "", run.result.findings.first()),
        ]
        self.withdraw_source(document, receipts)
        self.assertTrue(receipt.source.unavailable_since_indexing)
        counts, _ = material.source_coverage(self.case, self.index)
        self.assertEqual(counts["indexed"], 1)
        self.assertEqual(counts["unavailable"], 0)

        self.restore_source(document, receipts)
        counts, _ = material.source_coverage(self.case, self.index)
        self.assertEqual(counts["indexed"], 4)
        self.assertEqual(counts["unavailable"], 0)

    @patch("core.case_search.archive.REFRESH_LIMIT", 1)
    def test_export_refresh_includes_call_attachments_and_their_analysis(self):
        common = {"case": self.case, "uploaded_by": self.owner}
        document = DocumentEvidence.objects.create(
            **common,
            title="Synthetic calls",
            file=ContentFile(
                b"Call type,Date,Duration,Number,Contact,Location,Service\n"
                b"Incoming,2026-10-07 10:20:30,00:01:00,123,,,Phone\n"
                b"Incoming,2026-10-07 11:20:30,00:02:00,456,,,FaceTime Audio\n",
                name="calls.csv",
            ),
        )
        batch = call_history_jobs.retain_call_history(
            self.owner,
            self.case.pk,
            submission_id=uuid4(),
            document=document,
            source=None,
            source_label="Synthetic line",
            timezone="UTC",
        )
        process = call_history_jobs.process_call_history.call
        self.assertEqual(process(str(batch.pk), str(batch.attempt_id)), "review")
        batch.refresh_from_db()
        other = Person.objects.create(case=self.case, first_name="Other caller")
        batch = call_history_jobs.save_call_history_selection(
            self.owner,
            self.case.pk,
            batch.pk,
            reviewed_attempt=batch.attempt_id,
            source_person=self.person.pk,
            row_people={2: other.pk, 3: other.pk},
        )
        batch = call_history_jobs.confirm_call_history(
            self.owner, self.case.pk, batch.pk, reviewed_attempt=batch.attempt_id
        )
        self.assertEqual(process(str(batch.pk), str(batch.attempt_id)), "completed")
        receipts, inputs = [], []
        for model, parent in (
            (PhoneCallEvidence, "phone_call"),
            (FaceTimeEvidence, "facetime"),
        ):
            call = model.objects.get(case=self.case)
            kind = call.communication_kind
            addition = CallEvidenceAttachment.objects.create(
                **common, **{parent: call}, transcript="Contact example@example.test"
            )
            receipts.append(self.stage_receipt("original", kind, call))
            receipts.append(
                self.stage_receipt(
                    "attachment", kind, addition, queued=kind == "facetime"
                )
            )
            inputs.append(
                {"kind": kind, "id": str(call.pk), "attachment_id": str(addition.pk)}
            )
        run, _ = start_run(self.owner, self.case.pk, "entities", inputs)
        process_run(run.pk)
        receipts.append(self.stage_receipt("report", "", run.result))
        receipts.append(self.stage_receipt("finding", "", run.result.findings.first()))
        unrelated = self.stage_receipt("report", "", self.result(self.text()))
        self.withdraw_source(document, receipts)
        self.restore_source(document, receipts)
        self.assert_preserved(unrelated, material.WINDOW)

    @override_settings(PANDECT_GEOCODER_LOCAL=False)
    def test_trip_coverage_follows_the_source_export(self):
        common = {"case": self.case, "uploaded_by": self.owner}
        document = DocumentEvidence.objects.create(
            **common,
            title="Synthetic export",
            file=ContentFile(
                b"Address\n10 First Street\n20 Other Street\n", name="locations.csv"
            ),
        )
        batch = VehicleLocationImport.objects.create(
            **common, document=document, timezone="UTC"
        )
        start = timezone.now() - timedelta(hours=1)
        for index, address in enumerate(("10 First Street", "20 Other Street")):
            VehicleLocationEvidence.objects.create(
                **common,
                title="Imported observation",
                vehicle=self.vehicle,
                address=address,
                observed_at=start + timedelta(minutes=index),
                import_batch=batch,
                source_row=index + 2,
                raw_row={"Address": address},
            )
        (generation,) = prepare_case_trips(self.owner, self.case.pk)
        for _ in range(3):
            if generation.status != "queued":
                break
            process_trips(generation.pk, generation.token)
            generation.refresh_from_db()
        trip = generation.trips.get(kind="trip")
        receipt = self.stage_receipt("trip", "possible-trip", trip)

        observation = batch.observations.first()
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "normalize_addresses",
            [{"kind": "vehicle-location", "id": str(observation.pk)}],
        )
        process_run(run.pk)
        receipts = [
            receipt,
            self.stage_receipt("original", "vehicle-location", observation),
            self.stage_receipt("report", "", run.result),
        ]
        self.withdraw_source(document, receipts)
        self.assertTrue(receipt.source.unavailable_since_indexing)
        counts, _ = material.source_coverage(self.case, self.index)
        self.assertEqual(counts["unavailable"], 0)

        self.restore_source(document, receipts)
        counts, _ = material.source_coverage(self.case, self.index)
        self.assertEqual(counts["indexed"], 3)

    def screenshot_message(self, clock=None, kind=""):
        message = self.message(
            "Synthetic message from either screenshot.",
            occurred_at=timezone.now() if clock else None,
        )
        ScreenshotMessageContext.objects.create(
            case=self.case,
            message=message,
            import_id=uuid4(),
            position=0,
            app="messenger",
            method_version="1",
            time_source_kind=kind,
            time_source_id=clock.pk if clock else None,
            time_source_sha256=clock.sha256 if clock else "",
            estimated_date=None if clock else timezone.localdate(),
            time_set_by=self.owner,
            time_set_at=timezone.now(),
        )
        pictures = []
        for number in range(2):
            with BytesIO() as data:
                Image.new("RGB", (4, 4), (number, 0, 0)).save(data, format="PNG")
                picture = ImageEvidence.objects.create(
                    case=self.case,
                    uploaded_by=self.owner,
                    title=f"Synthetic screenshot {number}",
                    file=ContentFile(data.getvalue(), name=f"fixture-{number}.png"),
                )
            pictures.append(picture)
            ScreenshotMessageSource.objects.create(
                case=self.case,
                message=message,
                image=picture,
                source_sha256=picture.sha256,
                position=number,
                region=[0.125, 0.25, 0.625, 0.75],
                raw_text=message.body,
                side="right",
            )
        return message, pictures

    def test_screenshot_clock_requires_its_active_export(self):
        document, clock = self.imported_message()
        message, _ = self.screenshot_message(clock, "text-message")
        receipt = self.stage_receipt("original", "text-message", message)

        self.withdraw_source(document, [receipt])
        with self.assertNumQueries(1):
            counts, _ = material.source_coverage(self.case, self.index)
        self.assertEqual(counts["indexed"], 0)
        self.assertEqual(counts["unavailable"], 0)

        self.restore_source(document, [receipt])
        counts, _ = material.source_coverage(self.case, self.index)
        self.assertEqual(counts["indexed"], 1)

    @override_settings(PANDECT_CLOUDFLARE_AGENT=WORKER, PANDECT_AI_GATEWAY=GATEWAY)
    def test_selected_finding_requires_a_remaining_screenshot_at_dispatch(self):
        message, pictures = self.screenshot_message()
        finding = self.result(message).findings.get()
        choices = [f"finding:{finding.pk}"]
        selection = selected.resolve(self.case, choices)
        self.archive(pictures[0], "image")
        with patch("core.evidence_chat.checkpoints.enqueue_turn"):
            turn = services.submit_turn(
                self.owner,
                self.case.pk,
                "Which identifier appeared?",
                submission_id=uuid4(),
                selected_evidence=selection.snapshot,
            )
        self.archive(pictures[1], "image")
        with patch.object(hosted_agent, "build_opener") as network:
            jobs.process_turn(turn.pk, turn.delivery_token)
            network.assert_not_called()
        turn.refresh_from_db()
        self.assertEqual((turn.status, turn.error_code), ("failed", "source_changed"))
        self.archive(pictures[1], "image", archived=False)
        with self.assertRaisesMessage(ValidationError, selected.UNAVAILABLE):
            selected.resolve(self.case, choices, through=turn.created_at)
        self.assertEqual(
            selected.checked(turn, saved=True).snapshot, selection.snapshot
        )

    def test_selected_finding_requires_its_verified_clock_and_export(self):
        document, clock = self.imported_message()
        message, _ = self.screenshot_message(clock, "text-message")
        finding = self.result(message).findings.get()
        choices = [f"finding:{finding.pk}"]
        (locator,) = selected.resolve(self.case, choices).locators
        self.archive(document, "document")
        self.assertIsNone(corpus.read_window(self.case, locator))
        self.assertIsNotNone(corpus.read_saved_window(self.case, locator, 0, 100))
        self.assertIsNotNone(
            corpus.read_window(self.case, locator, include_archived=True)
        )
        with self.assertRaisesMessage(ValidationError, selected.UNAVAILABLE):
            selected.resolve(self.case, choices)
        self.archive(document, "document", archived=False)
        selected.resolve(self.case, choices)
        ScreenshotMessageContext.objects.filter(message=message).update(
            time_source_sha256="0" * 64
        )
        with self.assertRaisesMessage(ValidationError, selected.UNAVAILABLE):
            selected.resolve(self.case, choices)

    def timing_receipt(self, *messages):
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "comm_patterns",
            [{"kind": "text-message", "id": str(message.pk)} for message in messages],
        )
        process_run(run.pk)
        return self.stage_receipt("report", "", run.result)

    def test_screenshot_timing_report_requires_its_clocks_export(self):
        document, clock = self.imported_message()
        message, _ = self.screenshot_message(clock, "text-message")
        # Large timing reports expose only the first four citations.
        others = [self.message(f"Synthetic {number}") for number in range(64)]
        receipts = [self.timing_receipt(message), self.timing_receipt(*others, message)]
        self.withdraw_source(document, receipts)
        for receipt in receipts:
            self.assertIsNone(
                read_analysis_material(
                    self.case,
                    receipt.source.source_key,
                    0,
                    1600,
                    through=timezone.now(),
                )
            )
        with self.assertNumQueries(1):
            counts, _ = material.source_coverage(self.case, self.index)
        self.assertEqual(counts["indexed"], 0)
        self.assertEqual(counts["unavailable"], 0)
        self.restore_source(document, receipts)

    def test_screenshot_estimate_does_not_require_a_clock(self):
        message, pictures = self.screenshot_message()
        receipt = self.timing_receipt(message)
        self.assertIsNotNone(material.current_upload(self.case, receipt))
        self.archive(pictures[0], "image")
        self.stage_derivatives()
        self.withdraw_source(pictures[1], [receipt], kind="image")

    def test_screenshot_archive_withdraws_legacy_findings_and_copies(self):
        document, clock = self.imported_message()
        message, _ = self.screenshot_message(clock, "text-message")
        result, receipts = self.legacy_result("text-message", message)
        copied = self.empty_report(result.run.inputs, finding=result)
        receipts.append(self.stage_receipt("report", "", copied))
        self.withdraw_source(document, receipts)
        self.restore_source(document, receipts)

    def test_screenshot_report_needs_one_image_and_its_fixed_clock(self):
        clock = self.text()
        message, pictures = self.screenshot_message(clock, "text")
        receipt = self.timing_receipt(message)
        self.archive(pictures[0], "image")
        self.stage_derivatives()
        receipt.source.refresh_from_db()
        self.assertTrue(receipt.source.dirty)
        lifecycle.prepare_window(self.case, receipt.source)
        self.assert_preserved(receipt, material.WINDOW)
        for item, kind in ((pictures[1], "image"), (clock, "text")):
            with self.subTest(kind=kind):
                self.withdraw_source(item, [receipt], kind=kind)
                self.restore_source(item, [receipt], kind=kind)
        ScreenshotMessageContext.objects.filter(message=message).update(
            time_source_sha256="0" * 64
        )
        self.assertIsNone(material.current_upload(self.case, receipt))

    def test_screenshot_message_coverage_needs_one_image_and_its_time_source(self):
        clock = self.text()
        message, pictures = self.screenshot_message(clock, "text")
        receipt = self.stage_receipt("original", "text-message", message)
        offset = receipt.source.offset
        counts, _ = material.source_coverage(self.case, self.index)
        self.assertEqual(counts["indexed"], 1)

        self.archive(pictures[0], "image")
        self.stage_derivatives()

        receipt.source.refresh_from_db()
        self.assertTrue(receipt.source.dirty)
        lifecycle.prepare_window(self.case, receipt.source)
        self.assert_preserved(receipt, offset)
        self.assertEqual(receipt.source.hostedsearchitem_set.count(), 1)
        counts, _ = material.source_coverage(self.case, self.index)
        self.assertEqual(counts["indexed"], 1)

        for item, kind in ((pictures[1], "image"), (clock, "text")):
            with self.subTest(kind=kind):
                self.archive(item, kind)
                self.assertIsNone(material.read(self.case, receipt.source))
                self.stage_derivatives()
                receipt.source.refresh_from_db()
                lifecycle.prepare_window(self.case, receipt.source)
                self.assertTrue(receipt.source.unavailable_since_indexing)
                with self.assertNumQueries(1):
                    counts, _ = material.source_coverage(self.case, self.index)
                self.assertEqual(counts["unavailable"], 0)

            self.archive(item, kind, archived=False)
            self.stage_derivatives()
            receipt = self.stage_receipt("original", "text-message", message)
            counts, _ = material.source_coverage(self.case, self.index)
            self.assertEqual(counts["indexed"], 1)

    def test_archive_query_restores_jit_after_failure_and_retry(self):
        def settings():
            cursor.execute(
                "SELECT current_setting('jit'), current_setting('statement_timeout')"
            )
            return cursor.fetchone()

        def fail_after_insert(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if "WITH RECURSIVE affected" in sql:
                self.assertEqual(settings(), ("off", "7s"))
                raise IntegrityError
            return result

        for initial in ("on", "off"):
            with self.subTest(jit=initial), connection.cursor() as cursor:
                item = self.text()
                result = self.result(item)
                self.archive(item, "text")
                refresh = HostedSearchRefresh.objects.get(
                    index=self.index, source_key=item.pk
                )
                cursor.execute("SELECT set_config('jit', %s, true)", [initial])
                cursor.execute("SET LOCAL statement_timeout = '7s'")
                with (
                    connection.execute_wrapper(fail_after_insert),
                    self.assertRaises(IntegrityError),
                ):
                    archive._refresh_page(refresh, self.case)
                self.assertEqual(settings(), (initial, "7s"))
                refresh.refresh_from_db()
                self.assertFalse(refresh.analysis_prepared)
                self.assertFalse(refresh.analysis_results.exists())
                archive._refresh_page(refresh, self.case)
                self.assertEqual(settings(), (initial, "7s"))
                self.assertEqual(refresh.analysis_results.get().result_id, result.pk)

    @patch("core.case_search.archive.REFRESH_LIMIT", 1)
    def test_workers_resume_one_page_and_recheck_after_a_rapid_restore(self):
        changing, sibling = self.text(), self.text()
        result = self.result(changing, sibling)
        # A downstream run may have selected an earlier result from a different
        # retained original. Its search material is still affected by the archive.
        downstream = self.result(sibling)
        AnalysisRun.objects.filter(pk=downstream.run_id).update(
            inputs=[downstream.run.inputs[0] | {"result_id": str(result.pk)}]
        )
        reports = [
            self.stage_receipt("report", "", saved) for saved in (result, downstream)
        ]
        sources = HostedSearchSource.objects.filter(
            pk__in=[report.source_id for report in reports]
        )

        self.archive(changing, "text")
        self.assertEqual(sources.filter(dirty=True).count(), 0)
        # The report page stages just one result.
        archive.apply_refresh(self.index, self.case, self.refresh_page())
        self.assertEqual(sources.filter(dirty=True).count(), 1)
        refresh = HostedSearchRefresh.objects.get(index=self.index, superseded=False)
        self.assertIsNotNone(refresh.cursor)
        archive.apply_refresh(self.index, self.case, self.refresh_page())
        self.assertEqual(sources.filter(dirty=True).count(), 2)

        stale_page = self.refresh_page()
        self.archive(changing, "text", archived=False)
        refreshed = HostedSearchRefresh.objects.get(index=self.index, superseded=False)
        superseded = HostedSearchRefresh.objects.get(pk=refresh.pk)
        self.assertTrue(superseded.superseded)
        self.assertEqual(superseded.analysis_results.count(), 2)
        self.assertNotEqual(refreshed.pk, refresh.pk)
        archive.apply_refresh(self.index, self.case, stale_page)
        refreshed.refresh_from_db()
        self.assertEqual((refreshed.phase, refreshed.cursor), (0, None))
        self.stage_derivatives()
        self.assertFalse(HostedSearchRefresh.objects.filter(pk=refresh.pk).exists())
        for report in reports:
            report.source.refresh_from_db()
            lifecycle.prepare_window(self.case, report.source)
            self.assert_preserved(report, material.WINDOW)

    @patch("core.case_search.cloudflare.request", return_value=None)
    def test_index_delivery_reconciles_derivatives_before_other_uploads(self, request):
        changing, sibling, unrelated = self.text(), self.text(), self.text()
        original = self.stage_receipt("original", "text", changing)
        report = self.stage_receipt("report", "", self.result(changing, sibling))
        pending = self.stage_receipt("original", "text", unrelated)
        pending.status = "queued"
        pending.save(update_fields=["status"])
        self.index.status = "ready"
        self.index.save(update_fields=["status"])

        self.archive(changing, "text")
        request.side_effect = [
            reply
            for item in (original, report)
            for reply in (
                {"id": item.remote_id, "key": item.filename, "source_id": "builtin"},
                None,
                None,
            )
        ]
        for _ in range(6):
            self.index.refresh_from_db()
            lifecycle.sync_index.call(str(self.index.pk), str(self.index.token))
            if not HostedSearchItem.objects.filter(pk=report.pk).exists():
                break

        self.assertEqual(
            [call.args[1:] for call in request.call_args_list],
            [
                ("GET", f"/items/{original.remote_id}"),
                ("DELETE", f"/items/{original.remote_id}"),
                ("GET", f"/items/{original.remote_id}"),
                ("GET", f"/items/{report.remote_id}"),
                ("DELETE", f"/items/{report.remote_id}"),
                ("GET", f"/items/{report.remote_id}"),
            ],
        )
        pending.refresh_from_db()
        self.assertEqual(pending.status, "queued")
