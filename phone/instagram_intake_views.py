"""Private review forms for an extracted Instagram message conversation."""

from uuid import UUID, uuid4

from django import forms
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, OuterRef, Q, Subquery
from django.db.models.fields.json import KT
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import (
    require_http_methods,
    require_POST,
    require_safe,
)

from cases.external import external_services_allowed
from cases.permissions import case_context, get_case
from config.access import product_login_required, wants_json
from core.evidence.navigation import import_intake_url, intake_params
from people.choices import record_labels
from people.models import Person
from phone.conversations import conversation_list_page
from phone.instagram_imports import (
    MEDIA_LIMIT,
    SOURCE_LIMIT,
    InstagramImportError,
    cancel_review,
    confirm_review,
    create_review,
    get_review,
    publication_can_retry,
    publication_interrupted,
    retry_review,
    review_snapshot,
    stage_upload,
)
from phone.instagram_models import InstagramReview, InstagramStagedFile, InstagramThread
from ui.live import render_live

CREATE_PERSON = "create"


class InstagramStartForm(forms.Form):
    submission_id = forms.UUIDField(initial=uuid4, widget=forms.HiddenInput)
    thread = forms.UUIDField(required=False, widget=forms.HiddenInput)


class InstagramParticipantForm(forms.Form):
    person = forms.ChoiceField(required=False, label="Case person")
    new_name = forms.CharField(required=False, max_length=150, label="New person name")

    def __init__(self, *args, choices, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["person"].choices = choices

    def clean(self):
        data = super().clean()
        if data.get("person") == CREATE_PERSON and not data.get("new_name"):
            self.add_error("new_name", "Enter the new person's name.")
        return data

    def specification(self):
        data = self.cleaned_data
        if data["person"] == CREATE_PERSON:
            return {"name": data["new_name"]}
        return data["person"]


def _origin(request):
    if request.GET.get("from") == "conversations":
        page = conversation_list_page(request.GET.get("list_page"))
        return {"from": "conversations", "list_page": page}
    return intake_params(request)


def _back(request, case_id, thread=None):
    if thread is not None:
        return reverse(
            "phone:instagram_thread", args=(case_id, thread.pk)
        ), "Back to conversation"
    if request.GET.get("from") == "conversations":
        return (
            reverse(
                "phone:conversation_list",
                args=(case_id,),
                query={"page": conversation_list_page(request.GET.get("list_page"))},
            ),
            "Back to Conversations",
        )
    return import_intake_url(request, case_id), "Back to Add evidence"


def _url(request, name, case_id, *args, **params):
    return reverse(
        f"phone:{name}", args=(case_id, *args), query=dict(_origin(request)) | params
    )


def _links(request, review):
    return {
        key: _url(request, f"instagram_{name}", review.case_id, review.pk)
        for key, name in {
            "review_url": "review",
            "source_url": "upload_source",
            "media_url": "upload_media",
            "manifest_url": "manifest",
            "confirm_url": "confirm",
            "cancel_url": "cancel",
            "retry_url": "retry",
        }.items()
    }


def _upload_error(request, review, message, *, status=400):
    if wants_json(request):
        return JsonResponse({"error": message}, status=status)
    messages.error(request, message)
    return redirect(_url(request, "instagram_review", review.case_id, review.pk))


@product_login_required
@require_http_methods(["GET", "HEAD", "POST"])
@never_cache
def instagram_start(request, case_id):
    case = get_case(request.user, case_id, edit=True)
    data = request.POST if request.method == "POST" else None
    form = InstagramStartForm(data, initial={"thread": request.GET.get("thread")})
    thread = None
    if request.method == "POST" and form.is_valid():
        if thread_id := form.cleaned_data["thread"]:
            thread = get_object_or_404(InstagramThread, case=case, pk=thread_id)
        try:
            review = create_review(
                case,
                request.user,
                thread=thread,
                submission_id=form.cleaned_data["submission_id"],
            )
        except InstagramImportError as error:
            form.add_error(None, str(error))
        else:
            links = _links(request, review)
            if wants_json(request):
                return JsonResponse(links)
            return redirect(links["review_url"])
    elif request.method != "POST" and (thread_id := request.GET.get("thread")):
        try:
            thread_id = UUID(thread_id)
        except ValueError as exc:
            raise Http404("Instagram conversation not found.") from exc
        thread = get_object_or_404(InstagramThread, case=case, pk=thread_id)
    if wants_json(request) and form.errors:
        error = next(iter(form.errors.values()))[0]
        return JsonResponse({"error": error}, status=400)
    back_url, back_label = _back(request, case.pk, thread)
    # A draft may hold thousands of attachments. Retrieve counts and a title
    # without loading staged manifests or opening any private files.
    pages = InstagramStagedFile.objects.filter(
        review_id=OuterRef("pk"),
        case=case,
        uploaded_by=request.user,
        ready=True,
        kind=InstagramStagedFile.Kind.SOURCE,
    ).order_by("path")
    drafts = (
        InstagramReview.objects.filter(
            case=case,
            requested_by=request.user,
            state=InstagramReview.State.DRAFT,
            expires_at__gt=timezone.now(),
        )
        .filter(Q(thread__isnull=True) | Q(thread__case=case))
        .annotate(
            source_title=Subquery(pages.values(title=KT("details__title"))[:1]),
            staged=Count(
                "files",
                filter=Q(
                    files__case=case, files__uploaded_by=request.user, files__ready=True
                ),
            ),
        )
        .only("created_at", "expires_at", "thread__title")
        .select_related("thread")
        .order_by("-created_at", "pk")
    )
    if thread:
        drafts = drafts.filter(thread=thread)
    for draft in drafts:
        draft.review_url = _url(request, "instagram_review", case.pk, draft.pk)
    return render(
        request,
        "phone/instagram_start.html",
        case_context(case, request.user)
        | {
            "nav_section": "evidence",
            "form": form,
            "thread": thread,
            "drafts": drafts,
            "back_url": back_url,
            "back_label": back_label,
        },
        status=400 if form.errors else 200,
    )


def _review(request, case_id, review_id):
    case = get_case(request.user, case_id, edit=True)
    return get_review(case, request.user, review_id)


def _state(review):
    if review.state == "draft" and review.expires_at <= timezone.now():
        return "expired"
    if review.state == "queued" and publication_interrupted(review):
        return "failed"
    return review.state


def _participant_forms(review, snapshot, *, data=None):
    people = Person.objects.filter(case=review.case)
    choices = [("", "Leave unresolved"), (CREATE_PERSON, "Create a person")]
    choices.extend(record_labels(people).items())
    selected = snapshot.get("people", {})
    return {
        name: InstagramParticipantForm(
            data,
            prefix=f"participant-{index}",
            choices=choices,
            initial={"person": selected.get(name, "")},
        )
        for index, name in enumerate(snapshot["participants"])
    }


def _render_review(request, review, *, snapshot=None, participants=None, error=None):
    state = _state(review)
    snapshot = (
        (snapshot if snapshot is not None else review_snapshot(review))
        if state == "draft"
        else {}
    )
    if state == "draft" and participants is None:
        participants = _participant_forms(review, snapshot)
    attachments = snapshot.get("attachments", [])
    can_retry = publication_can_retry(review)
    target = review.thread if review.retained_sources else None
    back_url, back_label = _back(request, review.case_id, target)
    context = (
        case_context(review.case, request.user)
        | _links(request, review)
        | {
            "nav_section": "evidence",
            "back_url": back_url,
            "back_label": back_label,
            "review": review,
            "state": state,
            "snapshot": snapshot,
            "participants": participants,
            "attachment_page": Paginator(attachments, 20).get_page(
                request.GET.get("attachments_page")
            ),
            "missing_count": sum(not item["received"] for item in attachments),
            "error": error,
            "can_retry": can_retry,
            "show_external_notice": external_services_allowed(review.case)
            and (state == "draft" or can_retry),
            "source_limit": SOURCE_LIMIT,
            "media_limit": MEDIA_LIMIT,
            "start_url": _url(
                request,
                "instagram_start",
                review.case_id,
                **({"thread": target.pk} if target else {}),
            ),
        }
    )
    return render_live(
        request, "phone/instagram_review.html", context, status=400 if error else 200
    )


@product_login_required
@require_safe
@never_cache
def instagram_review(request, case_id, review_id):
    return _render_review(request, _review(request, case_id, review_id))


@product_login_required
@require_safe
@never_cache
def instagram_manifest(request, case_id, review_id):
    review = _review(request, case_id, review_id)
    state = _state(review)
    if state != "draft":
        return JsonResponse({"status": state})
    snapshot = review_snapshot(review)
    keys = ("sources", "source_digests", "attachments", "errors")
    return JsonResponse({"status": state} | {key: snapshot[key] for key in keys})


@product_login_required
@require_POST
@never_cache
def instagram_upload(request, case_id, review_id, kind):
    review = _review(request, case_id, review_id)
    upload = request.FILES.get("file")
    if getattr(request, "evidence_upload_too_large", False):
        return _upload_error(
            request, review, "The selected file exceeds the upload limit.", status=413
        )
    if not upload:
        return _upload_error(request, review, "Choose a file to upload.")
    path = request.POST.get("path") or (upload.name if kind == "source" else "")
    try:
        stage_upload(
            review.case, request.user, review.pk, path=path, kind=kind, upload=upload
        )
    except InstagramImportError as error:
        return _upload_error(request, review, str(error))
    if wants_json(request):
        return JsonResponse({"status": "staged"})
    messages.success(request, "File staged for review.")
    return redirect(_url(request, "instagram_review", case_id, review.pk))


@product_login_required
@require_POST
@never_cache
def instagram_confirm(request, case_id, review_id):
    review = _review(request, case_id, review_id)
    if _state(review) != "draft":
        return redirect(_url(request, "instagram_review", case_id, review_id))
    snapshot = review_snapshot(review)
    manifest = request.POST.get("manifest")
    participants = None
    if not manifest or manifest != snapshot["manifest"]:
        error = (
            "The staged files changed. Review the current selection before importing."
        )
    else:
        participants = _participant_forms(review, snapshot, data=request.POST)
        invalid = [form for form in participants.values() if not form.is_valid()]
        if not invalid:
            try:
                confirm_review(
                    review.case,
                    request.user,
                    review.pk,
                    manifest=manifest,
                    people={
                        label: form.specification()
                        for label, form in participants.items()
                    },
                )
            except InstagramImportError as exc:
                error = str(exc)
            else:
                return redirect(_url(request, "instagram_review", case_id, review_id))
        else:
            error = "Check the participant choices below."
    return _render_review(
        request, review, snapshot=snapshot, participants=participants, error=error
    )


@product_login_required
@require_POST
@never_cache
def instagram_cancel(request, case_id, review_id):
    review = _review(request, case_id, review_id)
    try:
        cancel_review(review.case, request.user, review_id)
    except InstagramImportError as error:
        return _upload_error(request, review, str(error))
    messages.success(
        request, "Instagram review canceled. Its staged files will be cleared."
    )
    return redirect(_back(request, case_id, review.thread)[0])


@product_login_required
@require_POST
@never_cache
def instagram_retry(request, case_id, review_id):
    review = _review(request, case_id, review_id)
    try:
        retry_review(review.case, request.user, review_id)
    except InstagramImportError as error:
        return _upload_error(request, review, str(error))
    return redirect(_url(request, "instagram_review", case_id, review_id))
