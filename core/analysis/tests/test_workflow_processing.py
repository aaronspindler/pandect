"""Preparation, readiness and deliberate import checks remain case scoped."""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.core.files.base import ContentFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from core.analysis.batch_submission import start_case_analysis
from core.analysis.bulk import prepare_case_analysis_batch
from core.analysis.forms import analysis_form
from core.analysis.import_checks import imported_sources
from core.analysis.operations import OPERATIONS
from core.analysis.reprocessing import start_reprocessing
from core.analysis.services import start_run
from core.analysis.source_selection import snapshot_sources
from core.analysis.sources import selection
from core.analysis.worker import process_run
from core.case_search import cloudflare
from core.case_search.tests.fixtures import CONFIG
from core.models import (
    AnalysisResult,
    AnalysisRun,
    CaseAnalysisBatch,
    HostedSearchIndex,
    HostedSearchItem,
    HostedSearchRecheck,
    HostedSearchSource,
)
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from geo.models import (
    VehicleLocationEvidence,
    VehicleLocationImport,
    VehicleTripGeneration,
    VehicleTripState,
)
from geo.trip_processing import METHOD_VERSION
from phone.models import InstagramReview, InstagramThread
from text.models import TextEvidence


class WorkflowProcessingTests(EvidenceViewTestMixin, TestCase):
    def document(self):
        return DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Retained export",
            file=ContentFile(b"Contact synthetic@example.test", name="export.txt"),
        )

    def test_batch_completion_tracks_followups_separately_from_preparation(self):
        self.document()
        batch, _ = start_reprocessing(
            self.users["owner"], self.case.pk, submission_id=uuid4(), kinds=["document"]
        )
        while batch.status == "queued":
            prepare_case_analysis_batch(batch.pk)
            batch.refresh_from_db()
        self.assertEqual(batch.status, "complete")
        self.assertEqual(batch.runs.count(), 1)
        run = batch.runs.get()
        self.assertEqual(run.status, "queued")
        process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, "complete", run.error_code)
        self.assertEqual(batch.runs.count(), 3)
        self.assertEqual(batch.runs.filter(status="queued").count(), 2)
        self.login("viewer")
        response = self.client.get(
            reverse("core:analysis:processing", args=[self.case.pk]),
            {"batch": batch.pk},
        )
        self.assertContains(response, "Checks queued")
        self.assertEqual(
            set(response.context["pending_work"]["checks"]["page"]),
            set(batch.runs.filter(status="queued")),
        )
        self.assertEqual(
            response.context["running_work"]["checks"]["page"].paginator.count, 0
        )
        self.assertEqual(response.context["page_obj"].paginator.count, 3)
        self.assertContains(response, 'id="in-progress-heading"')
        self.assertContains(response, "Extract document text")
        self.login("outsider")
        self.assertEqual(
            self.client.get(
                reverse("core:analysis:processing", args=[self.case.pk])
            ).status_code,
            404,
        )

    def test_preparation_retains_bounded_safe_failure_details(self):
        document = self.document()
        document.file.storage.delete(document.file.name)
        batch, _ = start_reprocessing(
            self.users["owner"], self.case.pk, submission_id=uuid4(), kinds=["document"]
        )
        prepare_case_analysis_batch(batch.pk)
        batch.refresh_from_db()
        self.assertEqual(batch.unavailable_sources, 1)
        self.assertEqual(batch.preparation_errors[0]["evidence_id"], str(document.pk))
        self.assertNotIn(document.file.name, batch.preparation_errors[0]["message"])

    def test_editor_retry_and_extraction_followups_keep_parent_batch(self):
        self.document()
        batch, _ = start_reprocessing(
            self.users["owner"], self.case.pk, submission_id=uuid4(), kinds=["document"]
        )
        prepare_case_analysis_batch(batch.pk)
        prior = batch.runs.get()
        AnalysisRun.objects.filter(pk=prior.pk).update(
            status="failed", error_code="preparation_failed"
        )
        self.login("editor")
        response = self.client.post(
            reverse("core:analysis:retry", args=[self.case.pk, prior.pk]),
            {"submission_id": uuid4()},
        )
        self.assertEqual(response.status_code, 302)
        retried = AnalysisRun.objects.get(previous_run=prior)
        self.assertEqual(retried.batch_id, batch.pk)
        self.assertEqual(retried.requested_by, self.users["editor"])
        process_run(retried.pk)
        retried.refresh_from_db()
        self.assertEqual(retried.status, "complete", retried.error_code)
        followups = AnalysisRun.objects.filter(previous_run=retried)
        self.assertEqual(followups.count(), 2)
        self.assertTrue(all(run.batch_id == batch.pk for run in followups))

    def test_readiness_requires_exact_extraction_without_parsing_on_get(self):
        document = self.document()
        with patch(
            "core.analysis.gateway.build_opener",
            side_effect=AssertionError("No request"),
        ):
            form = analysis_form(case=self.case, operation="entities")
        original = f"document:{document.pk}"
        self.assertEqual(form.readiness[original]["label"], "Needs extraction")
        self.login("owner")
        url = reverse("core:analysis:create", args=[self.case.pk])
        response = self.client.get(url, {"operation": "entities"})
        self.assertContains(response, "Prepare source")
        self.assertNotContains(response, 'type="checkbox" name="sources"')
        self.assertContains(response, 'type="submit" disabled>Start analysis')
        response = self.client.post(
            url,
            {"operation": "entities", "submission_id": uuid4(), "sources": [original]},
        )
        self.assertContains(response, "No sources were dropped")
        self.assertContains(response, f'name="remove_source" value="{original}"')
        self.assertContains(
            response, f'type="hidden" name="sources" value="{original}"'
        )
        bound = analysis_form(
            {
                "operation": "entities",
                "submission_id": str(uuid4()),
                "sources": [original],
            },
            case=self.case,
            operation="entities",
        )
        self.assertFalse(bound.is_valid())
        self.assertIn("No sources were dropped", str(bound.errors))
        run, _ = start_run(
            self.users["owner"], self.case.pk, "native_text", [selection(original)]
        )
        process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, "complete", run.error_code)
        form = analysis_form(case=self.case, operation="entities")
        extracted = f"document:{document.pk}:-:{run.result.pk}"
        self.assertEqual(form.readiness[extracted]["label"], "Ready")

    def test_import_checks_batch_rows_and_reject_foreign_or_incomplete_imports(self):
        document = self.document()
        imported = VehicleLocationImport.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            document=document,
            timezone="UTC",
            status="complete",
            completed_at=timezone.now(),
        )
        for index in range(28):
            VehicleLocationEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                vehicle=self.vehicle,
                title=f"Imported {index}",
                address=f"{index} Harbour Road",
                import_batch=imported,
                source_row=index + 2,
                raw_row={"Asset": "Synthetic", "Address": f"{index} Harbour Road"},
            )
        scope = {"type": "vehicle", "id": str(imported.pk)}
        self.assertEqual(imported_sources(self.case, scope)[1].count(), 28)
        batch, _ = start_case_analysis(
            self.users["owner"], self.case.pk, submission_id=uuid4(), scope=scope
        )
        prepare_case_analysis_batch(batch.pk)
        batch.refresh_from_db()
        self.assertEqual(batch.processed_sources, 28)
        self.assertEqual(batch.queued_runs, 2)
        self.assertEqual(AnalysisRun.objects.filter(batch=batch).count(), 2)
        self.assertTrue(all(len(run.inputs) == 28 for run in batch.runs.all()))
        self.assertFalse(batch.runs.filter(external_processing=True).exists())
        again, created = start_case_analysis(
            self.users["owner"],
            self.case.pk,
            submission_id=batch.submission_id,
            scope=scope,
        )
        self.assertEqual(again.pk, batch.pk)
        self.assertFalse(created)
        self.login("viewer")
        self.assertEqual(
            self.client.post(
                reverse(
                    "core:analysis:import_checks",
                    args=[self.case.pk, "vehicle", imported.pk],
                ),
                {"submission_id": str(uuid4())},
            ).status_code,
            403,
        )

    def processing_url(self):
        return reverse("core:analysis:processing", args=[self.case.pk])

    def test_retry_all_failed_requires_current_edit_access_and_post(self):
        self.retained_run(self.document(), status="failed")
        url = reverse("core:analysis:retry_failed", args=[self.case.pk])
        submission = {"submission_id": str(uuid4())}
        for role, expected in (("viewer", 403), ("outsider", 404)):
            with self.subTest(role=role):
                self.login(role)
                self.assertEqual(
                    self.client.post(url, submission).status_code, expected
                )
        self.login("editor")
        self.assertEqual(self.client.get(url).status_code, 405)
        CaseMembership.objects.get(case=self.case, user=self.users["editor"]).delete()
        self.assertEqual(self.client.post(url, submission).status_code, 404)
        self.assertFalse(CaseAnalysisBatch.objects.filter(case=self.case).exists())

    def test_processing_reads_failed_check_status_once_when_retry_is_available(self):
        self.login("owner")
        with CaptureQueriesContext(connection) as idle_queries:
            response = self.client.get(self.processing_url())
        self.assertNotContains(response, "Review failed checks")

        self.retained_run(self.document(), status="failed")
        with CaptureQueriesContext(connection) as failed_queries:
            response = self.client.get(self.processing_url())
        self.assertContains(response, "Review failed checks")
        self.assertContains(response, "Retry eligible failed checks")

        def failed_check_lookups(queries):
            return sum(
                query["sql"].startswith(
                    'SELECT DISTINCT "core_analysisrun"."operation"'
                )
                and '"core_analysisrun"."status" = \'failed\'' in query["sql"]
                for query in queries
            )

        self.assertEqual(failed_check_lookups(idle_queries), 0)
        self.assertEqual(failed_check_lookups(failed_queries), 1)

    def test_acknowledged_failure_remains_in_history_without_prompting_attention(self):
        self.retained_run(
            self.document(),
            status="failed",
            failure_acknowledged_at=timezone.now(),
            failure_acknowledged_by=self.case.owner,
        )
        for role in ("owner", "viewer"):
            with self.subTest(role=role):
                self.login(role)
                response = self.client.get(self.processing_url(), {"status": "failed"})
                self.assertNotContains(response, "Review failed checks")
                self.assertNotContains(response, "Retry eligible failed checks")
                self.assertContains(response, "1 matching check")
                self.assertEqual(response.context["page_obj"].paginator.count, 1)
                self.assertEqual(response.context["failed_count"], 0)
                self.assertContains(response, "Browse failed attempts")

    def test_selected_batches_name_the_method_and_saved_execution(self):
        batch = CaseAnalysisBatch.objects.create(
            case=self.case,
            requested_by=self.case.owner,
            scope={"type": "selected_analysis", "operation": "text_topics"},
            status="complete",
        )
        source = self.document()
        self.retained_run(
            source, batch=batch, operation="text_topics", external_processing=True
        )
        self.login("viewer")
        response = self.client.get(self.processing_url(), {"batch": batch.pk})
        self.assertContains(
            response, OPERATIONS["text_topics"].label + " · External checks"
        )
        self.retained_run(
            source, batch=batch, operation="text_topics", external_processing=False
        )
        self.assertContains(
            self.client.get(self.processing_url()), "Local and external checks"
        )

    def retained_run(self, source, *, kind="document", **overrides):
        values = {
            "case": source.case,
            "requested_by": source.case.owner,
            "operation": "native_text" if kind == "document" else "entities",
            "method_version": "synthetic-test.v1",
            "inputs": snapshot_sources(source.case, [{"kind": kind, "id": source.pk}]),
            "status": "complete",
        }
        return AnalysisRun.objects.create(**(values | overrides))

    def vehicle_import(self, *, status="complete", case=None, title="Retained CSV"):
        case = case or self.case
        document = DocumentEvidence.objects.create(
            case=case,
            uploaded_by=case.owner,
            title=title,
            file=ContentFile(b"Synthetic retained CSV", name="locations.csv"),
        )
        return VehicleLocationImport.objects.create(
            case=case,
            uploaded_by=case.owner,
            document=document,
            timezone="America/Toronto",
            status=status,
        )

    def test_closed_history_skips_rows_and_queries_on_initial_and_live_requests(self):
        self.login("editor")
        source = self.document()
        for _ in range(25):
            self.retained_run(source, status="complete")
        self.retained_run(source, status="partial")
        self.retained_run(source, status="unsupported")
        for headers in ({}, {"X-Pandect-Live": "1"}):
            with self.subTest(headers=headers):
                with CaptureQueriesContext(connection) as closed:
                    current = self.client.get(self.processing_url(), headers=headers)
                self.assertNotContains(current, 'id="processing-history"')
                self.assertNotContains(current, 'id="processing-other-history"')
                self.assertContains(current, "1 partial check")
                self.assertContains(current, "1 unsupported check")
                with CaptureQueriesContext(connection) as opened:
                    history = self.client.get(
                        self.processing_url(),
                        {"history": "1", "page": "2"},
                        headers=headers,
                    )
                self.assertContains(history, 'id="processing-history" open')
                self.assertContains(history, "Page 2 of 2")
                self.assertLess(len(closed), len(opened))
                self.assertLess(len(current.content), len(history.content))

    def test_private_instagram_staging_follows_requester_and_current_role(self):
        review = InstagramReview.objects.create(
            case=self.case,
            requested_by=self.users["editor"],
            expires_at=timezone.now() + timedelta(hours=2),
        )
        jump = reverse("phone:instagram_review", args=[self.case.pk, review.pk])
        home = reverse("core:analysis:index", args=[self.case.pk])
        for role in ("owner", "viewer"):
            self.login(role)
            response = self.client.get(self.processing_url())
            self.assertEqual(response.context["pending_reviews"], 0)
            self.assertNotContains(response, jump)
            self.assertNotContains(self.client.get(home), jump)
        self.login("editor")
        self.assertContains(self.client.get(home), jump)
        response = self.client.get(self.processing_url())
        self.assertContains(response, jump)
        self.assertEqual(response.context["pending_reviews"], 1)
        for state in ("failed", "queued"):
            InstagramReview.objects.filter(pk=review.pk).update(state=state)
            response = self.client.get(
                self.processing_url(), headers={"X-Pandect-Live": "1"}
            )
            self.assertContains(response, jump)
            self.assertEqual(response.context["failed_count"], 1)
        InstagramReview.objects.filter(pk=review.pk).update(expires_at=timezone.now())
        self.assertNotContains(self.client.get(self.processing_url()), jump)
        thread = InstagramThread.objects.create(
            case=self.case, title="Synthetic", thread_path="fixture"
        )
        InstagramReview.objects.filter(pk=review.pk).update(
            state="complete", thread=thread
        )
        self.assertContains(
            self.client.get(self.processing_url()),
            reverse("phone:instagram_thread", args=[self.case.pk, thread.pk]),
        )

    def test_home_surfaces_failed_imports_without_a_failed_check(self):
        self.login("editor")
        self.vehicle_import(status="failed")
        home = self.client.get(reverse("core:analysis:index", args=[self.case.pk]))
        self.assertContains(home, self.processing_url() + "#needs-attention-heading")

    def test_archived_imports_stay_in_history_without_action_links(self):
        self.login("editor")
        imports = [self.vehicle_import(status=state) for state in ("failed", "review")]
        DocumentEvidence.objects.filter(
            pk__in=[row.document_id for row in imports]
        ).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.case.owner,
        )
        home = self.client.get(reverse("core:analysis:index", args=[self.case.pk]))
        self.assertFalse(home.context["needs_review"])
        self.assertFalse(home.context["needs_recovery"])
        response = self.client.get(self.processing_url(), {"history": "1"})
        self.assertEqual(response.context["pending_reviews"], 0)
        self.assertEqual(response.context["failed_count"], 0)
        self.assertTrue(response.context["failure_history"])
        self.assertCountEqual(response.context["import_history"], imports)

    def test_live_refresh_follows_both_queues_independently_of_history(self):
        self.login("viewer")
        batch = self.vehicle_import(status="queued")
        for status, waiting, running in (
            ("queued", 1, 0),
            ("running", 0, 1),
            ("complete", 0, 0),
        ):
            with self.subTest(status=status):
                VehicleLocationImport.objects.filter(pk=batch.pk).update(status=status)
                response = self.client.get(self.processing_url(), {"outcome": "failed"})
                self.assertEqual(response.context["waiting_count"], waiting)
                self.assertEqual(response.context["running_count"], running)
                self.assertEqual(
                    response.context["live_pending"], bool(waiting or running)
                )
                for key, count in (
                    ("pending_work", waiting),
                    ("running_work", running),
                ):
                    self.assertEqual(
                        len(response.context[key]["imports"]["page"]), count
                    )

    def test_case_tools_omits_superseded_preparation_failures(self):
        self.login("editor")
        tools = reverse("core:analysis:index", args=[self.case.pk])
        link = self.processing_url() + "#needs-attention-heading"
        for status in ("failed", "complete"):
            CaseAnalysisBatch.objects.create(
                case=self.case, requested_by=self.case.owner, status=status
            )
            self.assertContains(
                self.client.get(tools), link, count=int(status == "failed")
            )
            self.assertEqual(
                self.client.get(self.processing_url()).context["failed_count"],
                int(status == "failed"),
            )

    def test_case_tools_links_current_decisions_for_editors_only(self):
        tools = reverse("core:analysis:index", args=[self.case.pk])
        self.vehicle_import(status="review")
        self.retained_run(self.document(), status="failed")
        self.login("editor")
        response = self.client.get(tools)
        self.assertContains(response, self.processing_url() + "#review-heading")
        self.assertContains(
            response, self.processing_url() + "#needs-attention-heading"
        )
        self.login("viewer")
        response = self.client.get(tools)
        self.assertNotContains(response, self.processing_url() + "#review-heading")
        self.assertNotContains(
            response, self.processing_url() + "#needs-attention-heading"
        )

    def test_history_filters_and_page_do_not_hide_current_work(self):
        document = self.document()
        complete = [self.retained_run(document) for _ in range(26)]
        self.retained_run(document, status="failed")
        current_source = self.text()
        current = self.retained_run(current_source, status="running", kind="text")
        batch = CaseAnalysisBatch.objects.create(
            case=self.case, requested_by=self.users["owner"]
        )
        imported = self.vehicle_import(status="queued")
        foreign_document = DocumentEvidence.objects.create(
            case=self.other_case,
            uploaded_by=self.users["outsider"],
            title="Foreign source must stay private",
            file=ContentFile(b"Private CSV", name="foreign.csv"),
        )
        self.retained_run(foreign_document, status="running")
        self.retained_run(foreign_document)
        self.login("viewer")
        response = self.client.get(
            self.processing_url(), {"kind": "document", "status": "complete", "page": 2}
        )
        self.assertEqual(response.context["page_obj"].paginator.count, 26)
        self.assertEqual(
            [run.pk for run in response.context["page_obj"]], [complete[0].pk]
        )
        self.assertEqual(response.context["analysis_run_total"], 26)
        self.assertEqual(
            {
                item["label"]: item["count"]
                for item in response.context["processing_summary"]
            },
            {
                "Needs review": 0,
                "Waiting": 2,
                "Processing": 1,
                "Finished": 26,
                "Failed": 1,
            },
        )
        self.assertEqual(
            response.context["analysis_run_counts"],
            [{"label": "Extract document text", "count": 26}],
        )
        self.assertEqual(
            [run.pk for run in response.context["running_work"]["checks"]["page"]],
            [current.pk],
        )
        self.assertEqual(
            [row.pk for row in response.context["active_batches"]], [batch.pk]
        )
        self.assertContains(
            response,
            f"?kind=document&amp;status=complete&amp;batch={batch.pk}#processing-history",
        )
        self.assertEqual(
            [row.pk for row in response.context["pending_work"]["imports"]["page"]],
            [imported.pk],
        )
        self.assertContains(
            response,
            reverse("core:analysis:detail", args=[self.case.pk, complete[0].pk])
            + "?kind=document&amp;status=complete&amp;history_page=2",
        )
        self.assertNotContains(response, "Foreign source must stay private")
        self.assertIn("private", response["Cache-Control"])
        self.assertIn("no-store", response["Cache-Control"])
        self.assertNotContains(response, "Run local checks")
        self.assertNotContains(response, "Analyze evidence")

    def test_analysis_counts_include_saved_outcomes_across_methods_and_batches(self):
        document = self.document()
        batch = CaseAnalysisBatch.objects.create(
            case=self.case, requested_by=self.users["owner"]
        )
        original = self.retained_run(document, attempts=3)
        rerun = self.retained_run(
            document,
            status="partial",
            method_version="synthetic-test.v2",
            previous_run=original,
            batch=batch,
        )
        for status in ("complete", "empty", "insufficient", "unsupported"):
            self.retained_run(document, operation="entities", status=status)
        self.retained_run(document, operation="ocr")
        self.retained_run(document, operation="ocr", status="empty")
        for status in ("queued", "running", "failed", "cancelled"):
            self.retained_run(document, status=status)
        for operation in ("imessage_import", "conversation_import", "retired_method"):
            self.retained_run(document, operation=operation)

        self.login("viewer")
        query = {"batch": batch.pk, "kind": "document", "status": "partial"}
        for headers in ({}, {"X-Pandect-Live": "1"}):
            with self.subTest(headers=headers):
                response = self.client.get(
                    self.processing_url(), query, headers=headers
                )
                self.assertContains(response, 'id="processing-analysis-runs"')
                self.assertContains(response, "Analysis run counts")
                self.assertEqual(
                    [run.pk for run in response.context["page_obj"]], [rerun.pk]
                )
                self.assertEqual(response.context["analysis_run_total"], 8)
                self.assertContains(response, 'id="processing-summary-live"')
                self.assertEqual(
                    {
                        item["label"]: item["count"]
                        for item in response.context["processing_summary"]
                    },
                    {
                        "Needs review": 0,
                        "Waiting": 2,
                        "Processing": 1,
                        "Finished": 11,
                        "Failed": 1,
                    },
                )
                self.assertEqual(
                    response.context["analysis_run_counts"],
                    [
                        {"label": "Extract identifiers and dates", "count": 4},
                        {"label": "Extract document text", "count": 2},
                        {"label": "Read text in images", "count": 2},
                    ],
                )

    @override_settings(PANDECT_CLOUDFLARE_SEARCH=CONFIG)
    def test_processing_overview_counts_distinct_work_across_sections(self):
        owner = self.users["owner"]
        for status in ("pending", "running", "review", "complete", "failed"):
            self.vehicle_import(status=status)
        state = VehicleTripState.objects.create(case=self.case, vehicle=self.vehicle)
        for status, addresses in (
            ("queued", "pending"),
            ("complete", "queued"),
            ("complete", "running"),
            ("complete", "failed"),
            ("complete", "complete"),
            ("complete", "disabled"),
            ("superseded", "pending"),
        ):
            VehicleTripGeneration.objects.create(
                case=self.case,
                vehicle=self.vehicle,
                state=state,
                revision=state.revision,
                method_version=METHOD_VERSION,
                requested_by=owner,
                status=status,
                geocode_status=addresses,
            )
        self.case.external_ai_enabled = True
        self.case.save(update_fields=["external_ai_enabled"])
        HostedSearchIndex.objects.create(
            case_key=self.case.pk,
            revision=self.case.external_ai_revision,
            account=CONFIG["account"],
            namespace=CONFIG["namespace"],
            status="ready",
        )
        self.login("viewer")
        response = self.client.get(self.processing_url())
        self.assertEqual(
            {
                item["label"]: item["count"]
                for item in response.context["processing_summary"]
            },
            {
                "Needs review": 2,
                "Waiting": 2,
                "Processing": 2,
                "Finished": 4,
                "Failed": 1,
            },
        )

    def test_processing_outcome_history_matches_the_state_across_work_types(self):
        source = self.document()
        queued, running, completed, failed, _ = [
            self.retained_run(source, status=status)
            for status in ("queued", "running", "partial", "failed", "cancelled")
        ]
        completed_import = self.vehicle_import(status="complete")
        failed_import = self.vehicle_import(status="failed")
        self.vehicle_import(status="review")
        self.vehicle_import(status="failed", case=self.other_case, title="Foreign CSV")

        self.login("viewer")
        for outcome, run, imported, heading in (
            ("completed", completed, completed_import, "Completed work history"),
            ("failed", failed, failed_import, "Failed work history"),
        ):
            with self.subTest(outcome=outcome):
                response = self.client.get(self.processing_url(), {"outcome": outcome})
                self.assertContains(response, heading)
                self.assertEqual(list(response.context["page_obj"]), [run])
                self.assertEqual(list(response.context["import_history"]), [imported])
                self.assertEqual(
                    list(response.context["pending_work"]["checks"]["page"]), [queued]
                )
                self.assertEqual(
                    list(response.context["running_work"]["checks"]["page"]), [running]
                )
                totals = {
                    state["label"]: state["count"]
                    for state in response.context["processing_summary"]
                }
                self.assertEqual(
                    totals,
                    {
                        "Needs review": 1,
                        "Waiting": 1,
                        "Processing": 1,
                        "Finished": 2,
                        "Failed": 2,
                    },
                )
                self.assertNotContains(response, "Foreign CSV")
                detail_url = reverse(
                    "core:analysis:detail", args=[self.case.pk, run.pk]
                )
                self.assertContains(response, f"{detail_url}?outcome={outcome}")
                detail = self.client.get(detail_url, {"outcome": outcome})
                self.assertEqual(
                    detail.context["back_to_analysis"],
                    f"{self.processing_url()}?outcome={outcome}#processing-history",
                )

    @override_settings(PANDECT_CLOUDFLARE_SEARCH=CONFIG)
    def test_search_index_progress_is_case_scoped(self):
        indexed_source = self.text()
        self.text()
        self.text(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.case.owner,
        )
        TextEvidence.objects.create(
            case=self.other_case,
            uploaded_by=self.other_case.owner,
            title="Other case evidence",
            body="Separate case material",
        )
        self.case.external_ai_enabled = True
        self.case.save(update_fields=["external_ai_enabled"])
        index = HostedSearchIndex.objects.create(
            case_key=self.case.pk,
            revision=self.case.external_ai_revision,
            provisioned=True,
            **cloudflare.destination(),
        )
        checked_at = timezone.now()

        def add_passages(destination, statuses, receipt_time, source_key=None):
            source = HostedSearchSource.objects.create(
                index=destination,
                surface="original",
                kind="text",
                source_key=source_key or uuid4(),
            )
            HostedSearchItem.objects.bulk_create(
                HostedSearchItem(
                    source=source,
                    status=status,
                    start=start,
                    length=1,
                    available_at=checked_at,
                    event_start=checked_at,
                    event_end=checked_at,
                    checked_at=receipt_time,
                )
                for start, status in enumerate(statuses)
            )

        add_passages(
            index,
            ("queued", "recover", "poll", "check", "completed", "error"),
            checked_at,
            indexed_source.pk,
        )
        newer = checked_at + timedelta(minutes=1)
        add_passages(index, ("delete",), newer)
        for case_key, retired in ((self.case.pk, True), (self.other_case.pk, False)):
            stale = HostedSearchIndex.objects.create(
                case_key=case_key, revision=uuid4(), retired=retired
            )
            add_passages(
                stale, ("queued", "poll", "check", "completed", "error"), newer
            )

        expected = {
            "sources_in_scope": 4,
            "documents": 0,
            "coverage": {"pending": 3, "partial": 1},
            "awaiting_upload": 2,
            "indexing": 1,
            "rechecking": 1,
            "passages": 2,
            "failed": 1,
            "pending_removal": 1,
            "checked_at": checked_at,
            "preparing": True,
        }
        self.login("viewer")
        for headers in ({}, {"X-Pandect-Live": "1"}):
            with self.subTest(headers=headers):
                response = self.client.get(self.processing_url(), headers=headers)
                progress = response.context["search_index"]
                self.assertEqual({key: progress[key] for key in expected}, expected)
                self.assertTrue(response.context["live_pending"])
                self.assertContains(response, 'id="case-search-index-progress"')
                self.assertContains(
                    response,
                    "<p><strong>4</strong> sources in scope for indexing</p>",
                    html=True,
                )
                if not headers:
                    self.assertContains(response, "Cloudflare AI Search indexing")
                for label in ("Awaiting upload", "Indexing at Cloudflare", "Indexed"):
                    self.assertContains(response, label)
                self.assertNotContains(response, "Nudge indexing")
                self.assertNotContains(response, "Recheck and resync index")
                self.assertContains(response, "1 passage awaiting removal")

        for role in ("owner", "editor"):
            self.login(role)
            for headers in ({}, {"X-Pandect-Live": "1"}):
                with self.subTest(role=role, headers=headers):
                    response = self.client.get(self.processing_url(), headers=headers)
                    self.assertContains(response, "Nudge indexing")
                    self.assertContains(response, "Recheck and resync index")
                    self.assertContains(response, f'name="token" value="{index.token}"')

        HostedSearchIndex.objects.filter(pk=index.pk).update(
            status="failed", error_code="search_unavailable"
        )
        recheck = HostedSearchRecheck.objects.create(index=index, page=1)
        self.login("viewer")
        self.assertNotContains(
            self.client.get(self.processing_url()), "Resume indexing"
        )
        for role in ("owner", "editor"):
            self.login(role)
            response = self.client.get(self.processing_url())
            self.assertContains(
                self.client.get(reverse("core:analysis:index", args=[self.case.pk])),
                self.processing_url() + "#needs-attention-heading",
            )
            self.assertContains(response, "Resume indexing")
            self.assertNotContains(response, "Nudge indexing")
            self.assertNotContains(response, "Recheck and resync index")
            self.assertContains(response, "Full index recheck interrupted.")
            self.assertContains(
                response, "The last Cloudflare indexing request did not complete."
            )
        HostedSearchIndex.objects.filter(pk=index.pk).update(
            status="ready", error_code=""
        )
        recheck.page, recheck.rechecked_at = None, checked_at
        recheck.save()
        response = self.client.get(self.processing_url())
        self.assertContains(response, "Last full recheck completed")
        self.assertContains(response, "Recheck and resync index")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        self.login("viewer")
        revoked = self.client.get(self.processing_url(), HTTP_X_PANDECT_LIVE="1")
        self.assertNotContains(
            revoked, 'id="case-search-index-progress"', status_code=404
        )

    @override_settings(PANDECT_CLOUDFLARE_SEARCH=CONFIG)
    def test_search_recheck_requires_current_edit_access_and_matching_index(self):
        self.case.external_ai_enabled = True
        self.case.external_analysis_approval = {
            "hosted_search": cloudflare.destination()
        }
        self.case.save(
            update_fields=["external_ai_enabled", "external_analysis_approval"]
        )
        index = HostedSearchIndex.objects.create(
            case_key=self.case.pk,
            revision=self.case.external_ai_revision,
            account=CONFIG["account"],
            namespace=CONFIG["namespace"],
        )
        url = reverse("core:search:recheck", args=[self.case.pk])
        payload = {"index": index.pk}
        for role, status in (("viewer", 403), ("outsider", 404)):
            self.login(role)
            self.assertEqual(self.client.post(url, payload).status_code, status)

        self.login("editor")
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url).status_code, 400)
        redirect = self.processing_url() + "#case-search-index"
        other = HostedSearchIndex.objects.create(
            case_key=self.other_case.pk, revision=self.other_case.external_ai_revision
        )
        self.assertRedirects(self.client.post(url, {"index": other.pk}), redirect)
        with self.settings(PANDECT_CLOUDFLARE_SEARCH=CONFIG | {"namespace": "other"}):
            self.assertRedirects(self.client.post(url, payload), redirect)
        self.assertFalse(HostedSearchRecheck.objects.filter(index=index).exists())
        self.assertRedirects(self.client.post(url, payload), redirect)
        self.assertEqual(HostedSearchRecheck.objects.get(index=index).page, 0)
        self.assertFalse(HostedSearchRecheck.objects.filter(index=other).exists())
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        self.assertEqual(self.client.post(url, payload).status_code, 404)

    @override_settings(PANDECT_CLOUDFLARE_SEARCH=CONFIG)
    def test_search_nudge_checks_current_access_delivery_and_destination(self):
        self.case.external_ai_enabled = True
        self.case.external_analysis_approval = {
            "hosted_search": cloudflare.destination()
        }
        self.case.save(
            update_fields=["external_ai_enabled", "external_analysis_approval"]
        )
        index = HostedSearchIndex.objects.create(
            case_key=self.case.pk,
            revision=self.case.external_ai_revision,
            account=CONFIG["account"],
            namespace=CONFIG["namespace"],
        )
        other_index = HostedSearchIndex.objects.create(
            case_key=self.other_case.pk, revision=self.other_case.external_ai_revision
        )
        url = reverse("core:search:nudge", args=[self.case.pk])
        redirect = self.processing_url()
        token = index.token
        payload = {"token": token}

        for role, expected in (("viewer", 403), ("outsider", 404)):
            with self.subTest(role=role):
                self.login(role)
                self.assertEqual(self.client.post(url, payload).status_code, expected)

        self.login("owner")
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertRedirects(
            self.client.post(url, {"token": other_index.token}), redirect
        )
        with self.settings(
            PANDECT_CLOUDFLARE_SEARCH=CONFIG | {"namespace": "different"}
        ):
            self.assertRedirects(self.client.post(url, payload), redirect)
        index.refresh_from_db()
        self.assertEqual(index.token, token)

        self.login("editor")
        self.assertRedirects(self.client.post(url, payload), redirect)
        index.refresh_from_db()
        self.assertNotEqual(index.token, token)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        self.assertEqual(self.client.post(url, {"token": index.token}).status_code, 404)

    def test_message_preparation_progress_uses_the_case_batch_scope(self):
        batch = CaseAnalysisBatch.objects.create(
            case=self.case,
            requested_by=self.case.owner,
            scope={"type": "messages", "source_count": 10_001},
            processed_sources=25,
            queued_runs=7,
        )
        CaseAnalysisBatch.objects.create(
            case=self.case,
            requested_by=self.case.owner,
            scope={"type": "messages"},
            processed_sources=1,
            queued_runs=1,
        )
        CaseAnalysisBatch.objects.create(
            case=self.other_case,
            requested_by=self.other_case.owner,
            scope={"type": "messages", "source_count": 60_000},
        )
        self.login("viewer")
        query = {"batch": batch.pk}
        response = self.client.get(self.processing_url(), query)
        self.assertContains(
            response,
            "25 of 10,001 imported messages prepared · 7 checks created",
            count=2,
        )
        self.assertContains(response, "1 imported message prepared · 1 check created")
        self.assertNotContains(response, "60,000 imported messages")

        CaseAnalysisBatch.objects.filter(pk=batch.pk).update(processed_sources=50)
        live = self.client.get(
            self.processing_url(), query, headers={"X-Pandect-Live": "1"}
        )
        self.assertContains(live, "50 of 10,001 imported messages prepared", count=2)

    def test_processing_current_work_and_import_history_are_bounded_independently(self):
        document = self.document()
        for _ in range(12):
            self.retained_run(document, status="queued")
        imports = [self.vehicle_import() for _ in range(26)]
        current_import = self.vehicle_import(status="running", title="CSV in progress")
        self.login("editor")
        response = self.client.get(
            self.processing_url(), {"active_page": 2, "imports_page": 2}
        )
        queued = response.context["pending_work"]["checks"]["page"]
        self.assertEqual(len(queued), 2)
        self.assertEqual(queued.paginator.count, 12)
        self.assertEqual(len(response.context["import_history"]), 1)
        self.assertEqual(response.context["import_history"].paginator.count, 26)
        self.assertEqual(
            {row.pk for row in response.context["import_history"]},
            {imports[0].pk},
        )
        self.assertEqual(
            [row.pk for row in response.context["running_work"]["imports"]["page"]],
            [current_import.pk],
        )
        self.assertContains(
            response,
            reverse(
                "geo:vehicle_import_review", args=[self.case.pk, current_import.pk]
            ),
        )
        self.assertContains(response, 'id="import-history" open')
        self.assertContains(response, "Run checks again")

    def test_processing_rechecks_access_and_rejects_foreign_batches_and_import_sources(
        self,
    ):
        foreign_import = self.vehicle_import(
            status="running", case=self.other_case, title="Foreign CSV"
        )
        invalid_import = self.vehicle_import(status="running", title="Mismatched CSV")
        DocumentEvidence.objects.filter(pk=invalid_import.document_id).update(
            case=self.other_case
        )
        foreign_batch = CaseAnalysisBatch.objects.create(
            case=self.other_case, requested_by=self.users["outsider"]
        )
        self.login("viewer")
        response = self.client.get(self.processing_url())
        self.assertNotContains(response, foreign_import.document.title)
        self.assertNotContains(response, invalid_import.document.title)
        self.assertContains(response, "Nothing is being processed right now.")
        for value in (foreign_batch.pk, "invalid"):
            self.assertEqual(
                self.client.get(self.processing_url(), {"batch": value}).status_code,
                404,
            )
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        for role in ("viewer", "outsider"):
            self.login(role)
            for headers in ({}, {"X-Pandect-Live": "1"}):
                with self.subTest(role=role, headers=headers):
                    response = self.client.get(self.processing_url(), headers=headers)
                    self.assertNotContains(
                        response, 'id="processing-analysis-runs"', status_code=404
                    )

    def test_processing_get_is_read_only_and_validates_history_filters(self):
        source = self.document()
        queued = self.retained_run(source, status="queued")
        self.login("owner")
        before = (AnalysisRun.objects.count(), CaseAnalysisBatch.objects.count())
        response = self.client.get(
            self.processing_url(),
            {"history": "1", "kind": "untrusted", "status": "invented"},
        )
        self.assertEqual(response.context["history_filters"], {})
        self.assertEqual(response.context["page_obj"].paginator.count, 0)
        self.assertEqual(
            response.context["pending_work"]["checks"]["page"].paginator.count, 1
        )
        filtered = self.client.get(self.processing_url(), {"status": "queued"})
        self.assertEqual(list(filtered.context["page_obj"]), [queued])
        self.assertEqual(
            list(filtered.context["pending_work"]["checks"]["page"]), [queued]
        )
        self.assertContains(response, 'aria-label="Filter processing history"')
        self.assertContains(
            response,
            "No finished checks yet. Use Status to find queued or running checks.",
        )
        self.assertEqual(
            (AnalysisRun.objects.count(), CaseAnalysisBatch.objects.count()), before
        )
        self.assertContains(response, "Run checks again")
        fragment = self.client.get(
            self.processing_url(), {"history": "1"}, HTTP_X_PANDECT_LIVE="1"
        )
        for result in (response, fragment):
            self.assertContains(result, 'id="processing-analysis-runs"')
            self.assertNotContains(result, "Analysis run counts")
            self.assertEqual(result.context["analysis_run_total"], 0)
        self.login("editor")
        response = self.client.get(self.processing_url())
        self.assertContains(response, "Run checks again")
        self.assertContains(response, "Analyze evidence")

    def test_vehicle_imports_awaiting_action_do_not_count_as_active_work(self):
        ready = self.vehicle_import(status="review", title="Locations ready for review")
        pending = self.vehicle_import(status="pending", title="Saved CSV to prepare")
        self.login("editor")
        response = self.client.get(self.processing_url())
        self.assertEqual(
            {item.pk for item in response.context["import_reviews"]},
            {pending.pk, ready.pk},
        )
        self.assertContains(response, "Awaiting preparation")
        self.assertContains(response, "Ready to review")
        self.assertLess(
            response.content.index(b'id="processing-summary"'),
            response.content.index(b'id="pending-heading"'),
        )
        self.assertFalse(response.context["pending_work"]["imports"]["page"])
        self.assertFalse(response.context["running_work"]["imports"]["page"])
        self.assertFalse(response.context["live_pending"])
        activity = self.client.get(reverse("cases:activity", args=[self.case.pk]))
        self.assertFalse(activity.json()["active"])
        self.assertContains(
            response,
            reverse("geo:vehicle_import_review", args=[self.case.pk, pending.pk]),
        )
        filtered = self.client.get(self.processing_url(), {"imports": "review"})
        self.assertEqual(
            {item.pk for item in filtered.context["import_history"]},
            {pending.pk, ready.pk},
        )
        self.assertContains(
            filtered, 'href="#import-history">View pending vehicle imports'
        )
        VehicleLocationImport.objects.filter(pk__in=[pending.pk, ready.pk]).update(
            status="complete", phase="publish"
        )
        filtered = self.client.get(self.processing_url(), {"imports": "review"})
        self.assertNotContains(filtered, "View pending vehicle imports")
        self.assertContains(
            filtered, "No vehicle imports are waiting for preparation or review."
        )
        self.assertContains(
            self.client.get(self.processing_url()), "Vehicle locations imported"
        )

    def test_failed_section_links_current_stopped_preparation_and_imports(self):
        owner = self.users["owner"]
        stopped = CaseAnalysisBatch.objects.create(
            case=self.case, requested_by=owner, status="failed"
        )
        older = CaseAnalysisBatch.objects.create(
            case=self.case,
            requested_by=owner,
            status="failed",
            scope={
                "type": "reprocess",
                "mode": "local",
                "kinds": ["text"],
                "executions": {},
            },
        )
        CaseAnalysisBatch.objects.create(
            case=self.case,
            requested_by=owner,
            status="complete",
            scope=older.scope | {"executions": {"model": "reviewed route"}},
        )
        stopped_import = self.vehicle_import(status="failed", title="Stopped locations")
        state = VehicleTripState.objects.create(
            case=self.case, vehicle=self.vehicle, revision=2
        )
        obsolete_trip = VehicleTripGeneration.objects.create(
            case=self.case,
            vehicle=self.vehicle,
            state=state,
            revision=1,
            method_version=METHOD_VERSION,
            requested_by=owner,
            status="failed",
        )
        stopped_trip = VehicleTripGeneration.objects.create(
            case=self.case,
            vehicle=self.vehicle,
            state=state,
            revision=2,
            method_version=METHOD_VERSION,
            requested_by=owner,
            status="failed",
        )
        self.login("editor")
        response = self.client.get(self.processing_url(), HTTP_X_PANDECT_LIVE="1")
        self.assertEqual(
            [item.pk for item in response.context["failed_batches"]], [stopped.pk]
        )
        self.assertEqual(
            [item.pk for item in response.context["failed_imports"]],
            [stopped_import.pk],
        )
        self.assertEqual(
            [item.pk for item in response.context["failed_trips"]], [stopped_trip.pk]
        )
        self.assertNotIn(obsolete_trip, response.context["failed_trips"])
        self.assertContains(response, f'href="?batch={stopped.pk}#processing-history"')
        self.assertContains(response, "Review failure")
        self.assertContains(response, "Retry trip processing")
        self.assertContains(
            response,
            f'value="trips/{stopped_trip.pk}/2/failed/{stopped_trip.attempts}/{stopped_trip.token}"',
        )
        self.assertNotContains(response, f'value="trips/{obsolete_trip.pk}/')
        selected = self.client.get(self.processing_url(), {"batch": stopped.pk})
        self.assertContains(selected, "Review local check actions")
        self.login("viewer")
        readonly = self.client.get(self.processing_url(), {"batch": stopped.pk})
        self.assertNotContains(readonly, "Retry trip processing")
        self.assertNotContains(readonly, "Review local check actions")

    def test_newer_session_summary_attempt_supersedes_only_the_same_selection(self):
        owner = self.users["owner"]
        people = sorted([str(self.person.pk), str(uuid4())])
        scope = {
            "type": "instance_summaries",
            "people": people,
            "instances": [str(uuid4()), str(uuid4())],
            "backend": "local",
        }
        stopped = CaseAnalysisBatch.objects.create(
            case=self.case, requested_by=owner, status="failed", scope=scope
        )
        other = CaseAnalysisBatch.objects.create(
            case=self.case,
            requested_by=owner,
            status="failed",
            scope=scope | {"people": sorted([str(self.person.pk), str(uuid4())])},
        )
        newer = CaseAnalysisBatch.objects.create(
            case=self.case,
            requested_by=owner,
            status="complete",
            scope=scope | {"instances": scope["instances"][1:], "backend": "gateway"},
        )

        self.login("viewer")
        response = self.client.get(self.processing_url())
        self.assertEqual(
            [item.pk for item in response.context["failed_batches"]],
            [other.pk, stopped.pk],
        )
        history = self.client.get(self.processing_url(), {"history": "1"})
        self.assertEqual(
            [item.pk for item in history.context["batches"]],
            [newer.pk, other.pk, stopped.pk],
        )
        CaseAnalysisBatch.objects.create(
            case=self.case,
            requested_by=owner,
            status="complete",
            scope=scope | {"backend": "gateway"},
        )
        response = self.client.get(self.processing_url())
        self.assertEqual(
            [item.pk for item in response.context["failed_batches"]], [other.pk]
        )

    def test_pending_message_reviews_exclude_old_formats_and_keep_the_page(self):
        document = self.document()
        method = OPERATIONS["imessage_import"]
        previews = [
            self.retained_run(
                document,
                operation="imessage_import",
                method_version=version,
                parameters={"phase": "preview"},
            )
            for version in ["1", *([method.version] * 26)]
        ]
        AnalysisResult.objects.bulk_create(
            [
                AnalysisResult(
                    case=self.case, run=run, data={"metrics": {"ready_rows": 1}}
                )
                for run in previews
            ]
        )
        legacy, first, *_ = previews
        self.login("viewer")
        overview = self.client.get(self.processing_url())
        history = self.client.get(self.processing_url(), {"history": "1"})
        self.assertEqual([run.pk for run in history.context["page_obj"]], [legacy.pk])
        totals = {
            state["label"]: state["count"]
            for state in overview.context["processing_summary"]
        }
        self.assertEqual((totals["Needs review"], totals["Finished"]), (26, 1))
        pending = self.client.get(
            self.processing_url(), {"reviews": "messages", "page": 2}
        )
        self.assertEqual([run.pk for run in pending.context["page_obj"]], [first.pk])
        query = {"reviews": "messages", "history_page": 2}
        processing = reverse("core:analysis:detail", args=[self.case.pk, first.pk])
        self.assertContains(
            pending, processing + "?reviews=messages&amp;history_page=2"
        )
        self.assertRedirects(
            self.client.get(processing, query),
            reverse(
                "phone:imessage_review", args=[self.case.pk, first.pk], query=query
            ),
            fetch_redirect_response=False,
        )

    def test_result_returns_to_its_own_batch_and_preserves_the_status_filter(self):
        document = self.document()
        batch = CaseAnalysisBatch.objects.create(
            case=self.case, requested_by=self.users["owner"]
        )
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(document.pk)}],
            batch=batch,
        )
        self.login("viewer")
        processing = self.processing_url()
        detail = reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        response = self.client.get(processing, {"batch": batch.pk, "status": "queued"})
        self.assertContains(response, f"{detail}?status=queued&amp;batch={batch.pk}")
        result = self.client.get(detail, {"batch": batch.pk, "status": "queued"})
        self.assertContains(result, "Back to batch checks")
        self.assertEqual(
            result.context["back_to_analysis"],
            f"{processing}?status=queued&batch={batch.pk}#processing-history",
        )
        unrelated = self.client.get(detail, {"batch": uuid4()})
        self.assertEqual(unrelated.context["back_to_analysis"], processing)

    def test_history_opens_the_saved_result_and_returns_to_evidence(self):
        document = self.document()
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(document.pk)}],
        )
        process_run(run.pk)
        self.login("viewer")
        processing = self.processing_url()
        overview = self.client.get(processing)
        self.assertContains(overview, "Browse findings")
        self.assertNotContains(overview, 'id="processing-history" open')
        history = self.client.get(processing, {"history": "1"})
        self.assertContains(history, 'id="processing-history" open')
        self.assertContains(history, "Saved result")
        detail = reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        self.assertContains(history, f'href="{detail}?history=1"')
        result = self.client.get(detail, {"history": "1"})
        self.assertEqual(result.context["result"].pk, run.result.pk)
        self.assertEqual(
            result.context["back_to_analysis"],
            f"{processing}?history=1#processing-history",
        )
        evidence = reverse(
            "core:evidence:detail", args=[self.case.pk, "document", document.pk]
        )
        self.assertContains(result, f'href="{evidence}#evidence-findings-heading"')
