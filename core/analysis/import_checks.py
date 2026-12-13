"""Deliberate, bounded local checks over server-owned completed import rows."""

from uuid import UUID, uuid5

from django.core.exceptions import ValidationError
from django.http import Http404

from core.analysis.batch_progress import preparation_error_code
from core.analysis.errors import AnalysisError, error_message
from core.analysis.services import start_run
from core.analysis.source_limits import text_groups
from core.analysis.source_resolution import resolve_inputs
from core.evidence.queries import scoped_evidence
from core.models import AnalysisRun
from geo.models import VehicleLocationImport


def imported_sources(case, scope):
    try:
        identifier = UUID(str(scope["id"]))
    except KeyError, ValueError, TypeError:
        raise Http404("Import not found.") from None
    if scope.get("type") == "vehicle":
        try:
            batch = VehicleLocationImport.objects.get(
                pk=identifier,
                case=case,
                document__case=case,
                status="complete",
                completed_at__isnull=False,
            )
        except VehicleLocationImport.DoesNotExist:
            raise Http404("Completed import not found.") from None
        return "vehicle-location", scoped_evidence(case, "vehicle-location").filter(
            import_batch=batch
        )
    if scope.get("type") == "messages":
        if "message_ids" in scope:
            # Screenshot approval pins exact message IDs and their import provenance.
            # A surviving message can outlive the multi-image extraction run.
            return "text-message", scoped_evidence(case, "text-message").filter(
                pk__in=scope["message_ids"],
                screenshot_context__case=case,
                screenshot_context__import_id=identifier,
            )
        try:
            run = AnalysisRun.objects.get(
                pk=identifier,
                case=case,
                operation__in=("conversation_import", "imessage_import"),
                status__in=("complete", "partial"),
                result__case=case,
            )
        except AnalysisRun.DoesNotExist:
            raise Http404("Completed import not found.") from None
        if (
            run.operation == "imessage_import"
            and run.parameters.get("phase") != "import"
        ):
            raise Http404("Completed import not found.")
        sources = resolve_inputs(run, case, require_current_review=False)
        if len(sources) != 1:
            raise Http404("Import source unavailable.")
        if (
            run.operation == "imessage_import"
            and run.result.data.get("import_publication_version") == 2
        ):
            return "text-message", scoped_evidence(case, "text-message").filter(
                source_contexts__case=case,
                source_contexts__import_run=run,
                source_contexts__source_document=sources[0].item,
                source_contexts__source_sha256=sources[0].item.sha256,
                source_contexts__linked_existing=False,
            )
        if run.result.data.get("import_publication_version") != 1:
            raise AnalysisError("import_membership_unknown")
        published_rows = [
            item.get("values", {}).get("source_row")
            for item in run.result.data.get("items", [])
            if item.get("values", {}).get("import_disposition") == "created"
        ]
        published_ids = [
            item["values"]["message_id"]
            for item in run.result.data.get("items", [])
            if item.get("values", {}).get("import_disposition") == "created"
        ]
        return "text-message", scoped_evidence(case, "text-message").filter(
            pk__in=published_ids,
            communication_context__case=case,
            communication_context__source_document=sources[0].item,
            communication_context__source_sha256=sources[0].item.sha256,
            communication_context__source_row__in=published_rows,
        )
    raise Http404("Import not found.")


def prepare_import_checks(batch, case, rows):
    kind, queryset = imported_sources(case, batch.scope)
    sources = {
        item.pk: item for item in queryset.filter(pk__in=[row[0] for row in rows])
    }
    entries = []
    for pk, _ in rows:
        item = sources.get(pk)
        if item is None:
            batch.record_preparation_error(
                error_message("source_unavailable"), kind=kind, evidence_id=str(pk)
            )
            continue
        entries.append(({"kind": kind, "id": str(pk)}, len(getattr(item, "body", ""))))
    for group in text_groups(entries):
        operations = (
            (("entities", {}), ("text_topics", {"include_summary": False}))
            if kind == "text-message"
            else (("location_quality", {}), ("normalize_addresses", {}))
        )
        for operation, parameters in operations:
            try:
                _, created = start_run(
                    batch.requested_by,
                    case.pk,
                    operation,
                    group,
                    parameters=parameters,
                    submission_id=uuid5(batch.pk, f"{operation}:{group[0]['id']}"),
                    batch=batch,
                    prepared=True,
                )
            except (AnalysisError, ValidationError, Http404) as error:
                # No partially submitted group is described as complete.
                raise AnalysisError(preparation_error_code(error)) from None
            batch.queued_runs += created
