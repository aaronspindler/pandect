"""Prepare screenshot review from active images already retained in a case."""

from uuid import UUID, uuid4, uuid5

from allauth.core import ratelimit
from django import forms
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import DatabaseError, transaction
from django.http import QueryDict
from django.shortcuts import redirect, render
from django.template.defaultfilters import filesizeformat
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from cases.external import external_services_allowed
from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.errors import AnalysisError, error_message
from core.analysis.execution import case_grant_revision, snapshot_execution
from core.analysis.services import start_run
from core.analysis.source_selection import selection_uuid
from core.evidence.queries import scoped_evidence
from core.evidence.uploads import screenshot_batch_limit, screenshot_file_limit
from core.models import AnalysisRun
from phone.analysis.screenshot_messages import OPERATION, screenshot_limit
from phone.screenshot_imports import screenshot_publications
from phone.screenshot_models import SCREENSHOT_APPS, ScreenshotImportReview

INVALID_SELECTION = (
    "Choose active screenshots from this case within the per-image limit."
)


class RetainedScreenshotForm(forms.Form):
    submission_id = forms.UUIDField(initial=uuid4, widget=forms.HiddenInput)
    app = forms.ChoiceField(
        choices=(("", "Choose a messaging app"), *SCREENSHOT_APPS),
        label="Messaging app",
    )


def _selection(values):
    if len(values) > screenshot_limit():
        raise ValidationError(f"Choose up to {screenshot_limit()} screenshots.")
    ids = [selection_uuid(value) for value in values]
    if len(set(ids)) != len(ids):
        raise ValidationError("Choose each screenshot only once.")
    return ids


def _available_images(case):
    return scoped_evidence(case, "image").filter(
        is_archived=False, byte_size__lte=screenshot_file_limit()
    )


def _retained_images(case, ids, *, required=True):
    images = {
        str(image.pk): image for image in _available_images(case).filter(pk__in=ids)
    }
    if required and len(images) != len(ids):
        raise ValidationError(INVALID_SELECTION)
    return [images[key] for key in ids if key in images]


@transaction.atomic
def start_retained_review(actor, case_id, image_ids, app, submission_id):
    """Return a preparation run or the existing publications for an all-owned set."""
    case = get_case(actor, case_id, edit=True, lock=True)
    ids = _selection(image_ids)
    if not ids:
        raise ValidationError("Choose one or more screenshots.")
    if app not in dict(SCREENSHOT_APPS):
        raise ValidationError("Choose a supported messaging app.")
    images = _retained_images(case, ids)
    versions = [(str(image.pk), image.sha256) for image in images]
    if len({checksum for _, checksum in versions}) != len(versions):
        raise ValidationError("Choose screenshots with different original bytes.")
    if sum(image.byte_size for image in images) > screenshot_batch_limit():
        raise ValidationError("The selected screenshots exceed the total size limit.")

    submission_id = uuid5(UUID(selection_uuid(submission_id)), "retained-screenshots")
    existing = AnalysisRun.objects.filter(
        case=case, requested_by=actor, submission_id=submission_id, operation=OPERATION
    ).first()
    if existing:
        if (
            existing.parameters.get("app") != app
            or [(entry["evidence_id"], entry["sha256"]) for entry in existing.inputs]
            != versions
        ):
            raise ValidationError(
                "This preparation was submitted with different screenshots or app. "
                "Start a new selection to make changes."
            )
        return existing, {}

    publications = screenshot_publications(case.pk, ids)
    if len(publications) == len(ids):
        return None, publications

    parameters = {"app": app}
    execution = snapshot_execution(OPERATION, parameters, case=case)
    grant = case_grant_revision(case, OPERATION, execution)
    if not grant:
        raise AnalysisError(
            "gateway_not_configured"
            if external_services_allowed(case)
            else "external_processing_disabled"
        )
    run, _ = start_run(
        actor,
        case.pk,
        OPERATION,
        [{"kind": "image", "id": image_id} for image_id in ids],
        parameters=parameters,
        submission_id=submission_id,
        approved_execution=execution,
        external_grant_revision=grant,
    )
    return run, {}


def _picker_query(ids, query, page=None, app=""):
    params = QueryDict(mutable=True)
    params.setlist("image", ids)
    if query:
        params["q"] = query
    if page:
        params["page"] = page
    if app:
        params["app"] = app
    return params


def _updated_order(ids, action, value):
    key = selection_uuid(value)
    if action == "add":
        return _selection([*ids, key])
    if key not in ids or action not in {"remove", "up", "down"}:
        raise ValidationError("Choose an action for a selected screenshot.")
    if action == "remove":
        return [value for value in ids if value != key]
    index = ids.index(key)
    next_index = index + (-1 if action == "up" else 1)
    if 0 <= next_index < len(ids):
        ids = ids.copy()
        ids[index], ids[next_index] = ids[next_index], ids[index]
    return ids


def _previous_results(case, images, publications):
    reviews = set(
        ScreenshotImportReview.objects.filter(
            run_id__in={owner for owner, _ in publications.values()},
            run__case=case,
            run__operation=OPERATION,
        ).values_list("run_id", flat=True)
    )
    for image in images:
        owner, message = publications[str(image.pk)]
        yield {
            "image": image,
            "published_review": owner if owner in reviews else None,
            "published_message_id": message,
            "published_elsewhere": True,
        }


@product_login_required
@require_http_methods(["GET", "POST"])
def screenshot_import_retained(request, case_id):
    case = get_case(request.user, case_id, edit=True)
    submitted = request.method == "POST"
    values = request.POST if submitted else request.GET
    action, _, target = values.get("picker_action", "").partition(":")
    preparing = submitted and action == "prepare"
    app = values.get("app", "")
    if app not in dict(SCREENSHOT_APPS):
        app = ""
    query = request.GET.get("q", "").strip()[:200]
    page = request.GET.get("page", "")
    if len(page) > 9 or not (page.isascii() and page.isdecimal()):
        page = ""
    form = RetainedScreenshotForm(
        request.POST if preparing else None, initial={"app": app}
    )
    status = 200
    selected = []
    ids = []
    publications = {}
    errors = []
    try:
        ids = _selection(values.getlist("image"))
        selected = _retained_images(case, ids, required=False)
        if len(selected) != len(ids):
            ids = [str(image.pk) for image in selected]
            raise ValidationError(INVALID_SELECTION)
        if submitted and not preparing:
            updated = _updated_order(ids, action, target)
            _retained_images(case, updated)
            return redirect(
                reverse(
                    "phone:screenshot_import_retained",
                    args=[case.pk],
                    query=_picker_query(updated, query, page, app),
                    fragment=(
                        "selected-screenshots"
                        if action == "remove"
                        else f"selected-screenshot-{selection_uuid(target)}"
                    ),
                )
            )
        if preparing:
            if limited := ratelimit.consume_or_429(
                request, action="screenshot_import", key=str(case.pk)
            ):
                return limited
            if not form.is_valid():
                status = 400
            else:
                run, publications = start_retained_review(
                    request.user,
                    case.pk,
                    ids,
                    form.cleaned_data["app"],
                    form.cleaned_data["submission_id"],
                )
                if run is not None:
                    return redirect("phone:screenshot_review", case.pk, run.pk)
    except ValidationError as error:
        errors = error.messages
        status = 409
    except AnalysisError as error:
        errors = [error_message(error.code)]
        status = 409
    except DatabaseError, OSError:
        errors = ["Retry this screenshot selection in a moment."]
        status = 503

    options = _available_images(case).exclude(pk__in=ids).order_by("-created_at", "-pk")
    if query:
        options = options.filter(title__icontains=query)
    return render(
        request,
        "phone/screenshot_retained.html",
        case_context(case, request.user)
        | {
            "nav_section": "images",
            "form": form,
            "selection_errors": errors,
            "selection": selected,
            "query": query,
            "picker_action_url": reverse(
                "phone:screenshot_import_retained",
                args=[case.pk],
                query=_picker_query([], query, page),
            ),
            "picker_query": _picker_query(ids, query, app=app),
            "available": Paginator(options, 20).get_page(page),
            "limit": screenshot_limit(),
            "per_image": filesizeformat(screenshot_file_limit()),
            "batch_limit": filesizeformat(screenshot_batch_limit()),
            "publication_review": {
                "images": list(_previous_results(case, selected, publications))
            }
            if publications
            else {},
        },
        status=status,
    )
