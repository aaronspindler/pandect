"""Accept evidence submissions and present duplicate review and recovery."""

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import (
    require_http_methods,
    require_safe,
)

from cases.permissions import case_context, get_case
from config.access import product_login_required, wants_json
from core.evidence.capacity import EvidenceCapacityError
from core.evidence.citation_navigation import citation_link
from core.evidence.form_registry import evidence_form
from core.evidence.forms import SOURCE_FIELDS
from core.evidence.navigation import intake_params, list_params
from core.evidence.responses import (
    SAVE_UNCONFIRMED,
    error_response,
)
from core.evidence.retention import (
    SubmissionConflict,
    SubmissionUnavailable,
    submit_evidence,
)
from core.evidence.types import (
    CALL_KINDS,
    COMMUNICATION_KINDS,
    FILE_KINDS,
    KIND_LABELS,
    KINDS,
    READER_TEMPLATES,
)
from geo.map_navigation import trip_intake_params
from socialmedia import captures
from socialmedia.navigation import scan_params
from socialmedia.sherlock_jobs import safe_profile_url


def _detail_url(request, case, kind, item, trips_url):
    url = reverse(
        "core:evidence:detail",
        args=[case.pk, kind, item.pk],
        query=list_params(request),
    )
    if trips_url:
        url = citation_link(url, trips_url, case.pk, "Back to Trips")
    return url


def _created_response(request, case, kind, item, *, created, trips_url):
    url = _detail_url(request, case, kind, item, trips_url)
    if wants_json(request):
        return JsonResponse(
            {"type": kind, "id": str(item.pk), "detail_url": url},
            status=201 if created else 200,
        )
    messages.success(
        request, "Evidence added." if created else "This evidence was already saved."
    )
    return redirect(url)


def _duplicate_context(case, item, review):
    matches = [
        match
        | {
            "id": str(match["id"]),
            "label": KIND_LABELS[match["kind"]],
            "url": reverse(
                "core:evidence:detail", args=(case.pk, match["kind"], match["id"])
            ),
        }
        for match in review.matches[:10]
    ]
    return {
        "matches": matches,
        "has_more": len(review.matches) > 10,
        "all_matches_url": reverse(
            "core:evidence:list", args=(case.pk,), query={"checksum": item.sha256}
        ),
        "confirmation": review.confirmation,
    }


def _intake_navigation(request, case):
    params = intake_params(request)
    if "from_evidence" in params:
        cancel_url = reverse(
            "core:evidence:detail",
            args=[case.pk, params["from_kind"], params["from_evidence"]],
            query=list_params(request),
            fragment="evidence-reader",
        )
    else:
        cancel_url = reverse("core:evidence:list", args=[case.pk], query=params)
    return {
        "cancel_url": cancel_url,
        "intake_url": reverse("core:evidence:create", args=[case.pk], query=params),
        "intake_params": params,
    }


def _add_files(request, case):
    form = evidence_form("document")(
        kind="document", instance=KINDS["document"](case=case, uploaded_by=request.user)
    )
    context = case_context(case, request.user) | {
        **_intake_navigation(request, case),
        "shared_fields": [form[name] for name in SOURCE_FIELDS],
        "max_batch_files": settings.PANDECT_MAX_BATCH_FILES,
        "max_file_bytes": settings.PANDECT_MAX_FILE_BYTES,
        "manual_kinds": [
            (kind, label)
            for kind, label in KIND_LABELS.items()
            if kind not in (*FILE_KINDS, "text")
        ],
        "nav_section": "evidence",
    }
    return render(request, "core/evidence/bulk_form.html", context)


@product_login_required
@require_safe
def bulk_create(request, case_id):
    case = get_case(request.user, case_id, edit=True)
    return redirect("core:evidence:create", case_id=case.pk)


@product_login_required
@require_http_methods(["GET", "POST"])
def create(request, case_id):
    try:
        case = get_case(request.user, case_id, edit=True)
    except PermissionDenied:
        if wants_json(request):
            return error_response(
                request,
                "permission_denied",
                "You no longer have permission to add evidence.",
                403,
            )
        raise
    except Http404:
        if wants_json(request):
            return error_response(
                request, "not_found", "This case is unavailable.", 404
            )
        raise
    if request.method == "GET" and "kind" not in request.GET:
        return _add_files(request, case)
    kind = (
        request.POST.get("kind", "document")
        if request.method == "POST"
        else request.GET.get("kind", "document")
    )
    if kind not in KINDS:
        return error_response(
            request, "invalid_type", "Choose a supported evidence type."
        )
    selector = request.GET.get("public_source")
    if selector == "telegram" and kind != "document":
        raise Http404
    if selector is not None and kind not in captures.KINDS:
        raise Http404
    hit = captures.lead(case, selector) if selector is not None else None
    trip_filters = (
        trip_intake_params(case, request.GET) if kind == "vehicle-location" else None
    )
    trips_url = (
        ""
        if trip_filters is None
        else reverse(
            "geo:case_map", args=(case.pk,), query=trip_filters, fragment="trip-list"
        )
    )
    status = 200
    duplicates = None
    saved_submission = None
    if request.method == "POST":
        if getattr(request, "evidence_upload_too_large", False):
            return error_response(
                request,
                "file_too_large",
                "Choose a smaller public channel export, up to 512 KiB."
                if selector == "telegram"
                else "The file exceeds the configured upload limit.",
                413,
            )
        if sum(len(request.FILES.getlist(key)) for key in request.FILES) > 1:
            return error_response(request, "too_many_files", "Send one file at a time.")
        try:
            submission = submit_evidence(
                request.user,
                case_id,
                kind,
                request.POST,
                request.FILES,
                public_source=selector,
            )
        except PermissionDenied:
            if not wants_json(request):
                raise
            return error_response(
                request,
                "permission_denied",
                "You no longer have permission to add evidence.",
                403,
            )
        except Http404:
            if not wants_json(request):
                raise
            return error_response(
                request, "not_found", "This case is unavailable.", 404
            )
        except SubmissionConflict as exc:
            return error_response(request, "submission_conflict", str(exc), 409)
        except EvidenceCapacityError as exc:
            return error_response(request, "evidence_capacity", exc.messages[0], 409)
        except SubmissionUnavailable as exc:
            code, message = (
                (
                    "storage_unavailable",
                    "The original could not be saved. Keep your file and try again.",
                )
                if exc.storage
                else ("save_unconfirmed", SAVE_UNCONFIRMED)
            )
            if wants_json(request) or exc.form is None:
                return error_response(request, code, message, 503)
            form = exc.form
            case = form.instance.case
            form.add_error(None, message)
            status = 503
        else:
            form = submission.form
            case = form.instance.case
            if submission.conflict:
                status = 409
                saved_submission = {
                    "code": "submission_conflict",
                    "message": submission.conflict,
                    "type": kind,
                    "id": str(submission.item.pk),
                    "detail_url": _detail_url(
                        request, case, kind, submission.item, trips_url
                    ),
                }
                if wants_json(request):
                    return JsonResponse(saved_submission, status=status)
            elif submission.item is not None:
                if selector == "telegram" and not wants_json(request):
                    messages.success(
                        request,
                        "Export retained. Choose a post to review."
                        if submission.created
                        else "This export was already retained.",
                    )
                    return redirect(
                        "core:evidence:telegram", case.pk, submission.item.pk
                    )
                if hit and not wants_json(request):
                    messages.success(
                        request,
                        "Public material saved. The profile decision is unchanged."
                        if submission.created
                        else "This public material was already saved.",
                    )
                    return redirect(captures.review_url(request, hit))
                return _created_response(
                    request,
                    case,
                    kind,
                    submission.item,
                    created=submission.created,
                    trips_url=trips_url,
                )
            elif submission.duplicates:
                duplicates = _duplicate_context(
                    case, form.instance, submission.duplicates
                )
                if wants_json(request):
                    return JsonResponse(
                        {"code": "duplicate_evidence", **duplicates}, status=409
                    )
                status = 409
            elif wants_json(request):
                upload = request.FILES.get("file")
                status = (
                    413
                    if "file" in form.errors
                    and upload
                    and upload.size > settings.PANDECT_MAX_FILE_BYTES
                    else 400
                )
                return error_response(
                    request,
                    "validation_error",
                    "Review the highlighted fields.",
                    status,
                    form.errors.get_json_data(),
                )
            else:
                status = 400
    else:
        initial = {}
        if hit:
            initial.update(
                title=f"{hit.site} · {hit.candidate.username}",
                source=hit.site,
                source_url=safe_profile_url(hit.candidate.profile_url),
            )
        if kind == "vehicle-location":
            initial["vehicle"] = (trip_filters or {}).get(
                "vehicle_id"
            ) or request.GET.get("vehicle")
        elif kind == "person-location":
            initial["person"] = request.GET.get("person")
        form = evidence_form(kind)(
            kind=kind,
            instance=KINDS[kind](case=case, uploaded_by=request.user),
            initial=initial,
            public_source=selector,
        )
    context = case_context(case, request.user) | {
        **_intake_navigation(request, case),
        "form": form,
        "duplicates": duplicates,
        "saved_submission": saved_submission,
        "kind": kind,
        "kind_label": KIND_LABELS[kind],
        "reader_template": READER_TEMPLATES[kind],
        "kind_choices": KIND_LABELS.items(),
        "is_file": kind in FILE_KINDS,
        "is_communication": kind in COMMUNICATION_KINDS,
        "is_call": kind in CALL_KINDS,
        "has_people": (
            form.fields["person"].queryset.exists()
            if kind == "person-location"
            else kind not in COMMUNICATION_KINDS
            or form.fields["sender"].queryset.exists()
        ),
        "has_vehicles": kind != "vehicle-location"
        or form.fields["vehicle"].queryset.exists(),
        "nav_section": "evidence",
    }
    if selector is not None:
        params = (
            scan_params(request, review_filters=True)
            if hit
            else context["intake_params"]
        )
        context.update(
            public_material=True,
            telegram_intake=selector == "telegram",
            audit_enabled=settings.PANDECT_REQUEST_ACTIVITY_ENABLED,
            hit=hit,
            intake_params={**params, "public_source": selector},
            kind_choices=captures.KINDS.items(),
        )
        if hit:
            back = captures.review_url(request, hit)
            context.update(
                intake_url=back,
                cancel_url=back,
                intake_back_label="Back to Sherlock results",
            )
    if trips_url:
        context.update(
            cancel_url=trips_url,
            intake_url=trips_url,
            intake_back_label="Back to Trips",
        )
    return render(request, "core/evidence/form.html", context, status=status)
