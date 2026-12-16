from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from core.analysis.catalogue import project_result
from core.analysis.source_selection import snapshot_sources
from core.case_search import cloudflare, lifecycle, material
from core.case_search.indexing import result_published
from core.case_search.tests.fixtures import CONFIG
from core.models import (
    AnalysisResult,
    AnalysisRun,
    ExtractedPassage,
    HostedSearchIndex,
    HostedSearchItem,
    HostedSearchRecheck,
    HostedSearchSource,
)
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence


@override_settings(PANDECT_CLOUDFLARE_SEARCH=CONFIG)
class SearchRefreshRecoveryTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.case.external_ai_enabled = True
        self.case.external_analysis_approval = {
            "hosted_search": cloudflare.destination()
        }
        self.case.save(
            update_fields=["external_ai_enabled", "external_analysis_approval"]
        )
        self.index = HostedSearchIndex.objects.create(
            case_key=self.case.pk,
            revision=self.case.external_ai_revision,
            account=CONFIG["account"],
            namespace=CONFIG["namespace"],
            provisioned=True,
        )

    def staged_item(self, evidence):
        source = HostedSearchSource.objects.get(
            index=self.index, source_key=evidence.pk
        )
        lifecycle.prepare_window(self.case, source)
        return HostedSearchItem.objects.get(source=source)

    @patch("core.case_search.cloudflare.request")
    def test_poll_timeout_starts_with_remote_attempt(self, request):
        item = self.staged_item(self.text())
        item.available_at = timezone.now() - timedelta(days=2)
        item.save(update_fields=["available_at"])
        response = {"key": item.filename, "id": "new-upload", "status": "running"}
        request.return_value = response
        lifecycle.send_passages(self.index, [item])
        self.assertEqual(item.status, "poll")
        self.assertGreater(item.attempt_started_at, item.available_at)
        self.assertEqual(
            request.call_args.kwargs["file"][2]["pub"],
            str(item.available_at.timestamp()),
        )
        attempted_at = item.attempt_started_at
        with patch.object(
            lifecycle.timezone,
            "now",
            return_value=attempted_at + timedelta(days=1, seconds=1),
        ):
            lifecycle.receipt(self.index, item, response)
        item.refresh_from_db()
        self.assertEqual(item.status, "error")
        self.assertEqual(item.attempt_started_at, attempted_at)

    @patch("core.case_search.cloudflare.request")
    def test_resume_preserves_completed_items_and_recovers_existing_upload(
        self, request
    ):
        completed = self.staged_item(self.text())
        failed = self.staged_item(self.text())
        uncertain = self.staged_item(self.text())
        for item, status, remote_id in (
            (completed, "completed", "existing-completed"),
            (failed, "error", "existing-error"),
            (uncertain, "recover", ""),
        ):
            item.status, item.remote_id = status, remote_id
            item.available_at = timezone.now() - timedelta(hours=1)
            item.attempt_started_at = item.available_at
            item.save(
                update_fields=[
                    "status",
                    "remote_id",
                    "available_at",
                    "attempt_started_at",
                ]
            )
        failed_availability = failed.available_at
        self.index.status, self.index.error_code = "failed", "search_item_failed"
        self.index.phase, self.index.cursor, self.index.failures = 3, uuid4(), 4
        self.index.save()
        token, cursor = self.index.token, self.index.cursor
        preserved_sources = list(
            HostedSearchSource.objects.filter(index=self.index)
            .order_by("pk")
            .values_list("pk", "dirty", "offset")
        )

        url = reverse("core:search:retry", args=[self.case.pk])
        for role, expected in (("viewer", 403), ("outsider", 404)):
            with self.subTest(role=role):
                self.login(role)
                self.assertEqual(self.client.post(url).status_code, expected)
        self.index.refresh_from_db()
        self.assertEqual(self.index.token, token)

        self.login("editor")
        self.assertEqual(self.client.post(url).status_code, 302)
        self.index.refresh_from_db()
        self.assertNotEqual(self.index.token, token)
        self.assertEqual(
            (self.index.status, self.index.error_code, self.index.failures),
            ("queued", "", 0),
        )
        self.assertEqual(
            (self.index.provisioned, self.index.phase, self.index.cursor),
            (True, 3, cursor),
        )
        self.assertEqual(
            list(
                HostedSearchSource.objects.filter(index=self.index)
                .order_by("pk")
                .values_list("pk", "dirty", "offset")
            ),
            preserved_sources,
        )
        completed.refresh_from_db()
        failed.refresh_from_db()
        uncertain.refresh_from_db()
        self.assertEqual(
            (completed.status, completed.remote_id), ("completed", "existing-completed")
        )
        self.assertEqual(
            (failed.status, failed.remote_id), ("repair", "existing-error")
        )
        self.assertEqual(failed.available_at, failed_availability)
        self.assertIsNone(failed.attempt_started_at)
        self.assertEqual(uncertain.status, "recover")
        request.assert_not_called()
        self.assertEqual(HostedSearchRecheck.objects.get(index=self.index).page, 1)
        key, text, metadata = material.current_upload(self.case, uncertain)
        request.side_effect = [
            [
                {
                    "key": key,
                    "id": "recovered-upload",
                    "status": "completed",
                    "chunks_count": 1,
                    "file_size": len(text.encode()),
                    "metadata": metadata,
                }
            ],
            text.encode(),
        ]
        self.assertIsNone(lifecycle.upload_file(self.index, uncertain))
        self.assertEqual(
            [call.args[1:] for call in request.call_args_list],
            [
                ("GET", "/items?source=builtin&key=" + key),
                ("GET", "/items/recovered-upload/download"),
            ],
        )
        uncertain.refresh_from_db()
        self.assertEqual(
            (uncertain.status, uncertain.remote_id), ("completed", "recovered-upload")
        )

        new_token = self.index.token
        self.assertEqual(self.client.post(url).status_code, 302)
        self.index.refresh_from_db()
        self.assertEqual(self.index.token, new_token)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        self.assertEqual(self.client.post(url).status_code, 404)

    def test_new_extraction_only_stages_its_own_passages(self):
        original = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic extraction input",
            file=SimpleUploadedFile("note.txt", b"Synthetic document for extraction"),
        )
        inputs = snapshot_sources(self.case, [{"kind": "document", "id": original.pk}])
        passages = []
        for text in ("Earlier retained text", "New retained text"):
            run = AnalysisRun.objects.create(
                case=self.case,
                requested_by=self.users["owner"],
                operation="native_text",
                method_version="1",
                inputs=inputs,
                status="complete",
            )
            result = AnalysisResult.objects.create(case=self.case, run=run)
            passage = ExtractedPassage.objects.create(
                case=self.case,
                result=result,
                kind="document",
                evidence_id=original.pk,
                evidence_sha256=original.sha256,
                text=text,
            )
            passages.append(passage)
            result_published(result)
            if len(passages) == 1:
                previous_item = self.staged_item(passage)
                previous_item.status, previous_item.remote_id = (
                    "completed",
                    "earlier-passage",
                )
                previous_item.save(update_fields=["status", "remote_id"])

        earlier, new = passages
        self.assertEqual(
            earlier.result.run.equivalence_key, new.result.run.equivalence_key
        )
        previous_item.refresh_from_db()
        self.assertEqual(
            (previous_item.status, previous_item.remote_id),
            ("completed", "earlier-passage"),
        )
        self.assertEqual(
            (previous_item.source.dirty, previous_item.source.offset),
            (False, material.WINDOW),
        )
        self.assertTrue(
            HostedSearchSource.objects.filter(
                index=self.index, surface="passage", source_key=new.pk, dirty=True
            ).exists()
        )

    def test_superseded_finding_without_an_item_is_left_at_its_saved_position(self):
        original = self.text()
        inputs = snapshot_sources(self.case, [{"kind": "text", "id": original.pk}])
        run_fields = {
            "case": self.case,
            "requested_by": self.users["owner"],
            "operation": "entities",
            "method_version": "2",
            "inputs": inputs,
        }
        prior = AnalysisResult.objects.create(
            case=self.case,
            run=AnalysisRun.objects.create(**run_fields, status="complete"),
            data={
                "items": [
                    {
                        "label": "Identifier candidate",
                        "text": "CASE-100",
                        "source_ids": [inputs[0]["id"]],
                    }
                ]
            },
        )
        project_result(prior)
        result_published(prior)
        source = HostedSearchSource.objects.get(
            index=self.index, surface="finding", source_key=prior.findings.get().pk
        )
        source.dirty, source.offset = False, material.WINDOW
        source.save(update_fields=["dirty", "offset"])
        replacement = AnalysisResult.objects.create(
            case=self.case,
            run=AnalysisRun.objects.create(**run_fields, status="empty"),
        )
        result_published(replacement)
        source.refresh_from_db()
        self.assertEqual((source.dirty, source.offset), (False, material.WINDOW))
