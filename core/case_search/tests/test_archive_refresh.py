from datetime import timedelta
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image

from core.analysis.catalogue import project_result
from core.analysis.services import start_run
from core.analysis.source_selection import snapshot_sources
from core.analysis.worker import process_run
from core.case_search import archive, cloudflare, hosted, lifecycle, material
from core.case_search.index_hooks import EVIDENCE_KINDS
from core.case_search.tests.fixtures import CONFIG
from core.evidence.retention import set_evidence_archive
from core.models import (
    AnalysisFindingSource,
    AnalysisResult,
    AnalysisRun,
    ExtractedPassage,
    HostedSearchIndex,
    HostedSearchItem,
    HostedSearchRefresh,
    HostedSearchSource,
)
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from geo.models import VehicleLocationEvidence, VehicleLocationImport
from geo.trip_jobs import process_trips
from geo.trip_processing import prepare_case_trips
from image.models import ImageEvidence
from people.models import Person
from phone.models import (
    CommunicationContext,
    ScreenshotMessageContext,
    ScreenshotMessageSource,
    TextMessageEvidence,
)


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
                {"item": {"key": excluded.filename}, "text": "CASE-100"},
                {"item": {"key": original.filename}, "text": "café"},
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

    def imported_message(self):
        message = self.message("Contact example@example.test")
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic export",
            file=ContentFile(
                b"Sender,Text\nSynthetic,Contact example@example.test\n",
                name="export.csv",
            ),
        )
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
        self.stage_receipt("report", "", run.result)
        self.stage_receipt("finding", "", run.result.findings.first())

        self.archive(document, "document")
        self.assertIsNone(material.read(self.case, receipt.source))
        self.stage_derivatives()

        receipt.source.refresh_from_db()
        self.assertTrue(receipt.source.dirty)
        lifecycle.prepare_window(self.case, receipt.source)
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, "delete")
        self.assertTrue(receipt.source.unavailable_since_indexing)
        counts, _ = material.source_coverage(self.case, self.index)
        self.assertEqual(counts["indexed"], 1)
        self.assertEqual(counts["unavailable"], 0)

        self.archive(document, "document", archived=False)
        self.stage_derivatives()
        self.stage_receipt("original", "text-message", message)
        counts, _ = material.source_coverage(self.case, self.index)
        self.assertEqual(counts["indexed"], 4)
        self.assertEqual(counts["unavailable"], 0)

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

        self.archive(document, "document")
        self.stage_derivatives()
        receipt.source.refresh_from_db()
        lifecycle.prepare_window(self.case, receipt.source)
        self.assertTrue(receipt.source.unavailable_since_indexing)
        counts, _ = material.source_coverage(self.case, self.index)
        self.assertEqual(counts["unavailable"], 0)

        self.archive(document, "document", archived=False)
        self.stage_derivatives()
        self.stage_receipt("trip", "possible-trip", trip)
        counts, _ = material.source_coverage(self.case, self.index)
        self.assertEqual(counts["indexed"], 1)

    def screenshot_message(self, clock, kind):
        message = self.message(
            "Synthetic message from either screenshot.", occurred_at=timezone.now()
        )
        ScreenshotMessageContext.objects.create(
            case=self.case,
            message=message,
            import_id=uuid4(),
            position=0,
            app="messenger",
            method_version="1",
            time_source_kind=kind,
            time_source_id=clock.pk,
            time_source_sha256=clock.sha256,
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

        self.archive(document, "document")
        self.assertIsNone(
            material.read(self.case, receipt.source, through=timezone.now())
        )
        with self.assertNumQueries(1):
            counts, _ = material.source_coverage(self.case, self.index)
        self.assertEqual(counts["indexed"], 0)

        self.archive(document, "document", archived=False)
        counts, _ = material.source_coverage(self.case, self.index)
        self.assertEqual(counts["indexed"], 1)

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
        for _ in range(6):
            self.index.refresh_from_db()
            lifecycle.sync_index.call(str(self.index.pk), str(self.index.token))
            if not HostedSearchItem.objects.filter(pk=report.pk).exists():
                break

        self.assertEqual(
            [call.args[1:] for call in request.call_args_list],
            [
                ("DELETE", f"/items/{original.remote_id}"),
                ("DELETE", f"/items/{report.remote_id}"),
            ],
        )
        pending.refresh_from_db()
        self.assertEqual(pending.status, "queued")
