"""Retain an original recording and its reported conversation message together."""

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import DatabaseError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from audio.models import AudioEvidence
from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.automatic import start_added_evidence_analysis
from core.analysis.errors import AnalysisError
from core.evidence.capacity import EvidenceCapacityError
from core.storage import file_integrity, retain_uploaded_originals, staged_file_upload
from people.models import Person
from phone.conversations import conversation_list_page, conversation_url, message_url
from phone.daily_tasks import wake_case_daily_analysis
from phone.forms import VoiceNoteForm
from phone.models import TextMessageEvidence


class VoiceNoteConflict(Exception):
    pass


def _retain_voice_note(actor, case_id, sender, recipient, occurred_at, original, token):
    recording = AudioEvidence(file=original, title=original.name, uploaded_by=actor)
    with (
        staged_file_upload(original, limit=settings.PANDECT_MAX_FILE_BYTES),
        retain_uploaded_originals() as originals,
    ):
        case = get_case(actor, case_id, edit=True, lock=True)
        previous = (
            TextMessageEvidence.objects.filter(
                case=case, uploaded_by=actor, submission_id=token
            )
            .select_related("voice_note")
            .first()
        )
        if previous is not None:
            if (
                previous.sender_id != sender.pk
                or previous.recipient_id != recipient.pk
                or previous.occurred_at != occurred_at
                or previous.voice_note_id is None
                or previous.voice_note.case_id != case.pk
                or any(
                    getattr(previous.voice_note, field) != value
                    for field, value in file_integrity(recording.file).items()
                )
            ):
                raise VoiceNoteConflict
            return previous, False

        recording.case = case
        recording.save()
        originals.append(recording.file)
        note = TextMessageEvidence.objects.create(
            case=case,
            uploaded_by=actor,
            submission_id=token,
            title="Voice note",
            sender=sender,
            recipient=recipient,
            occurred_at=occurred_at,
            voice_note=recording,
        )
        start_added_evidence_analysis(actor, case.pk, "audio", recording.pk)
        wake_case_daily_analysis(case.pk)
        return note, True


@product_login_required
@require_http_methods(["GET", "POST"])
def add_voice_note(request, case_id, first_person_id, second_person_id):
    case = get_case(request.user, case_id, edit=True)
    if first_person_id == second_person_id:
        raise Http404("Choose a conversation between two people.")
    first_id, second_id = sorted((first_person_id, second_person_id))
    first = get_object_or_404(Person, case=case, pk=first_id)
    second = get_object_or_404(Person, case=case, pk=second_id)
    list_page = conversation_list_page(request.GET.get("list_page"))
    back_url = reverse(
        "phone:conversation_detail",
        args=(case.pk, first.pk, second.pk),
        query={"list_page": list_page} if list_page > 1 else {},
    )
    status = 200
    if request.method == "POST":
        files = request.FILES
        form = VoiceNoteForm(request.POST, files, first=first, second=second)
        if getattr(request, "evidence_upload_too_large", False):
            form.add_error("file", "This file exceeds the configured upload limit.")
            status = 413
        elif sum(len(files.getlist(key)) for key in files) > 1:
            form.add_error("file", "Upload one recording at a time.")
            status = 400
        elif form.is_valid():
            data = form.cleaned_data
            sender, recipient = (
                (first, second) if data["sender"] == str(first.pk) else (second, first)
            )
            try:
                note, created = _retain_voice_note(
                    request.user,
                    case.pk,
                    sender,
                    recipient,
                    data["occurred_at"],
                    data["file"],
                    data["submission_id"],
                )
            except VoiceNoteConflict:
                form.add_error(
                    None,
                    "This submission was already used. "
                    "Reopen the form to add another voice note.",
                )
                status = 409
            except EvidenceCapacityError as error:
                form.add_error("file", error)
                status = 409
            except OSError, AnalysisError, ValidationError, DatabaseError:
                form.add_error(
                    None,
                    "The voice note could not be confirmed. "
                    "Keep the original file and try again.",
                )
                status = 503
            else:
                messages.success(
                    request,
                    "Voice note added."
                    if created
                    else "This voice note was already saved.",
                )
                return redirect(
                    message_url(case, note)
                    if note.is_archived
                    else conversation_url(case, note, list_page=list_page)
                )
        else:
            status = 400
    else:
        form = VoiceNoteForm(first=first, second=second)
    return render(
        request,
        "phone/voice_note_form.html",
        case_context(case, request.user)
        | {
            "first_person": first,
            "second_person": second,
            "form": form,
            "back_url": back_url,
            "nav_section": "analysis",
        },
        status=status,
    )
