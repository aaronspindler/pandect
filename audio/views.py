"""Case-authorized original recording playback and timeline preparation."""

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST, require_safe

from audio.navigation import audio_reader_params
from audio.playback import playback_response
from audio.reader import recording_snapshot, saved_timeline, timeline_runs
from cases.permissions import get_case
from config.access import product_login_required
from core.analysis.errors import AnalysisError, error_message
from core.analysis.services import start_run
from core.evidence.navigation import list_params
from core.evidence.queries import get_evidence
from core.evidence.types import CALL_KINDS
from core.models import AnalysisRun, CaseAnalysisBatch
from phone.models import CallEvidenceAttachment


@product_login_required
@require_safe
def play(request, case_id, evidence_id):
    case = get_case(request.user, case_id)
    item = get_evidence(case, "audio", evidence_id)
    return playback_response(request, item)


@product_login_required
@require_safe
def play_attachment(request, case_id, kind, evidence_id, attachment_id):
    case = get_case(request.user, case_id)
    if kind not in CALL_KINDS:
        raise Http404
    item = get_evidence(case, kind, evidence_id)
    parent = "phone_call" if kind == "phone-call" else "facetime"
    attachment = get_object_or_404(
        CallEvidenceAttachment, case=case, pk=attachment_id, **{parent: item}
    )
    if not attachment.file:
        raise Http404
    return playback_response(request, item, attachment=attachment)


@product_login_required
@require_POST
@transaction.atomic
def prepare_timeline(request, case_id, kind, evidence_id):
    case = get_case(request.user, case_id, edit=True, lock=True)
    if kind != "audio" and kind not in CALL_KINDS:
        raise Http404
    item = get_evidence(case, kind, evidence_id)
    if item.is_archived:
        raise Http404
    params = audio_reader_params(request.GET)
    attachment = None
    if kind in CALL_KINDS:
        attachment = get_object_or_404(
            item.attachments.filter(case=case), pk=params.get("audio_attachment")
        )
    else:
        params.pop("audio_attachment", None)
    record = attachment if attachment is not None else item
    if not record.file:
        raise Http404
    checksum = attachment.audio_sha256 if attachment is not None else item.sha256
    snapshot = recording_snapshot(item, kind, attachment)
    runs = timeline_runs(case, snapshot)
    selection = {"kind": kind, "id": str(item.pk)}
    if attachment is not None:
        selection["attachment_id"] = str(attachment.pk)
    added = selection | {"type": "added"}
    if saved_timeline(case, runs, snapshot, checksum) is not None:
        messages.info(request, "The audio timeline is ready.")
    elif (
        runs.filter(
            status__in=(AnalysisRun.Status.QUEUED, AnalysisRun.Status.RUNNING)
        ).exists()
        or CaseAnalysisBatch.objects.filter(
            case=case, status=CaseAnalysisBatch.Status.QUEUED, scope__contains=added
        ).exists()
    ):
        messages.info(request, "Audio timeline preparation is already queued.")
    else:
        try:
            start_run(
                request.user,
                case.pk,
                "audio_metadata",
                [selection],
                parameters={"timeline_only": True},
            )
        except AnalysisError as error:
            messages.error(request, error_message(error.code))
        except ValidationError:
            messages.error(request, "Could not prepare the audio timeline.")
        else:
            messages.success(request, "Audio timeline preparation queued.")
    source_return = request.GET.get("source_return", "")
    if 0 < len(source_return) <= 8192:
        # The original reader verifies this signed return at the destination.
        params["source_return"] = source_return
    attachment_page = request.GET.get("attachment_page", "")
    if (
        attachment
        and len(attachment_page) <= 9
        and attachment_page.isascii()
        and attachment_page.isdecimal()
    ):
        params["attachment_page"] = attachment_page
    fragment = f"attachment-{attachment.pk}" if attachment else "evidence-reader"
    query = list_params(request)
    query.update(params)
    return redirect(
        reverse(
            "core:evidence:detail",
            args=[case.pk, kind, item.pk],
            query=query,
            fragment=fragment,
        )
    )
