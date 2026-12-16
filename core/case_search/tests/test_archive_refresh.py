from datetime import date
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image

from core.analysis.catalogue import project_result
from core.analysis.source_selection import snapshot_sources
from core.case_search import archive, cloudflare, exact, lifecycle, material
from core.case_search.tests.fixtures import CONFIG
from core.evidence.retention import set_evidence_archive
from core.evidence_chat import corpus
from core.evidence_chat.checkpoints import source_row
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
from image.models import ImageEvidence
from people.models import Person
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

    def stage_receipt(self, surface, kind, item):
        source, _ = HostedSearchSource.objects.get_or_create(
            index=self.index, surface=surface, kind=kind, source_key=item.pk
        )
        lifecycle.prepare_window(self.case, source)
        receipt = HostedSearchItem.objects.get(source=source)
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

    def message(self, body):
        recipient = Person.objects.create(
            case=self.case, first_name="Synthetic recipient"
        )
        return TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic message",
            body=body,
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
            self.case, [{"kind": "text", "id": item.pk} for item in originals]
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

    def test_archive_tracks_legacy_finding_source_for_entire_result(self):
        changing, original, sibling = self.text(), self.text(), self.text()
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
        passage_receipt = self.stage_receipt("passage", "", passage)
        receipts.append(passage_receipt)
        AnalysisFindingSource.objects.create(
            case=self.case,
            finding_id=receipts[0].source.source_key,
            source_id=uuid4(),
            kind="text",
            evidence_id=changing.pk,
            source_sha256=changing.sha256,
        )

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
                b"Sender,Text\nSynthetic,Synthetic message\n", name="export.csv"
            ),
        )

    def note(self, **target):
        return ImportantNote.objects.create(
            item=ImportantItem.objects.create(case=self.case, **target),
            author=self.owner,
            body="Investigator note on imported evidence.",
        )

    def assert_export_refresh(self, document, receipts, *, removed):
        before = material.source_count(self.case)
        cutoff = timezone.now()
        locators = [
            material.read(self.case, receipt.source).locator for receipt in receipts
        ]
        self.archive(document, "document")
        # Outbound verification must fail immediately, before a worker runs.
        self.assertEqual(material.source_count(self.case), before - removed)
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
        self.assertEqual(material.source_count(self.case), before)
        for receipt in receipts:
            receipt.source.refresh_from_db()
            self.assertTrue(receipt.source.dirty)
            lifecycle.prepare_window(self.case, receipt.source)
            receipt.refresh_from_db()
            self.assertEqual(receipt.status, "queued")
            self.assertIsNotNone(material.current_upload(self.case, receipt))
            self.assertIsNone(material.read(self.case, receipt.source, through=cutoff))

    def imported_message(self):
        message = self.message("Synthetic exported message.")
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

    def test_document_archive_refreshes_its_imported_message(self):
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
        pending = material.source_count(self.case)
        lifecycle.prepare_window(self.case, receipt.source)
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, "delete")
        self.assertEqual(material.source_count(self.case), pending - 1)
        receipt.delete()
        self.assertEqual(material.source_count(self.case), pending - 1)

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

    def test_archiving_a_screenshot_keeps_its_message_with_an_alternate_image(self):
        message = self.message("Synthetic message from either screenshot.")
        ScreenshotMessageContext.objects.create(
            case=self.case,
            message=message,
            import_id=uuid4(),
            position=0,
            app="messenger",
            method_version="1",
            estimated_date=date(2026, 1, 1),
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
        receipt = self.stage_receipt("original", "text-message", message)
        offset = receipt.source.offset

        self.archive(pictures[0], "image")
        self.stage_derivatives()

        receipt.source.refresh_from_db()
        self.assertTrue(receipt.source.dirty)
        lifecycle.prepare_window(self.case, receipt.source)
        self.assert_preserved(receipt, offset)
        self.assertEqual(receipt.source.hostedsearchitem_set.count(), 1)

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
