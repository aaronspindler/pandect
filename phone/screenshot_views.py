"""Private screenshot intake and incremental review of one direct chat."""

from uuid import UUID

from allauth.core import ratelimit
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import DatabaseError
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.errors import AnalysisError, error_message
from core.analysis.services import case_run
from core.evidence.navigation import import_intake_url
from core.evidence.queries import scoped_evidence
from core.models import AnalysisRun
from image.previews import marked_preview_region
from people.choices import record_labels
from people.models import Person
from phone.analysis.screenshot_messages import OPERATION, screenshot_limit
from phone.conversations import conversation_url, message_previews
from phone.import_navigation import import_back, import_origin
from phone.message_groups import message_match_choices, resolve_message_match
from phone.screenshot_forms import (
    ScreenshotGroupMatchForm,
    ScreenshotMatchForm,
    ScreenshotMessageForm,
    ScreenshotOrderForm,
    ScreenshotPeopleForm,
    ScreenshotRevisionForm,
    ScreenshotUploadForm,
)
from phone.screenshot_imports import (
    ScreenshotDuplicates,
    get_review,
    publish_ready,
    save_group_match,
    save_review,
    start_import,
)
from phone.screenshot_matches import confirmation_proof
from phone.screenshot_models import SCREENSHOT_APPS
from phone.screenshot_review import overlap_pair
from phone.transcript import transcript_messages
from ui.live import render_live

_PENDING = {AnalysisRun.Status.QUEUED, AnalysisRun.Status.RUNNING}
_REVIEWABLE = {
    AnalysisRun.Status.COMPLETE,
    AnalysisRun.Status.PARTIAL,
    AnalysisRun.Status.EMPTY,
    AnalysisRun.Status.UNSUPPORTED,
}
_ROW_STATES = {
    "held": "Needs review",
    "ready": "Ready",
    "published": "Saved",
    "matched": "Matched",
    "excluded": "Excluded",
}
_MATCH_STATES = {"match": "Same message", "separate": "Separate messages"}
_IMAGE_STATES = {
    "complete": "Processed",
    "partial": "Some text may be missing",
    "empty": "No message text found",
    "unsupported": "Unsupported screenshot",
}
_IMAGE_REASONS = {
    "group_chat": "This image appears to show a group chat.",
    "unsupported_image_format": "Choose a JPEG or PNG screenshot.",
    "animated_image": "Choose a still screenshot.",
    "malformed_input": "This image could not be read.",
    "image_pixel_limit": "This screenshot exceeds the image size limit.",
    "prepared_image_limit": "The preview of this screenshot exceeds the size limit.",
}


def _review_url(case, run, **query):
    return reverse("phone:screenshot_review", args=(case.pk, run.pk), query=query)


def _list_params(request):
    params = import_origin(request)
    if (state := request.GET.get("state")) in _ROW_STATES:
        params["state"] = state
    page = request.GET.get("page", "")
    if page.isascii() and page.isdecimal() and len(page) <= 3:
        params["page"] = int(page)
    return params


def _return_url(request, case, run, row):
    params = _list_params(request)
    if row and params:
        return (
            _review_url(case, run, **params, reviewed=row["id"])
            + f"#review-{row['id']}"
        )
    return _review_url(case, run, **params)


@product_login_required
@require_http_methods(["GET", "POST"])
def screenshot_upload(request, case_id):
    case = get_case(request.user, case_id, edit=True)
    submitted = request.method == "POST"
    form = ScreenshotUploadForm(
        request.POST if submitted else None, request.FILES if submitted else None
    )
    status = 200
    duplicates = []
    if submitted:
        if limited := ratelimit.consume_or_429(
            request, action="screenshot_import", key=str(case.pk)
        ):
            return limited
        status = 400
        if getattr(request, "screenshot_upload_too_many_files", False):
            form.add_error("files", f"Choose up to {screenshot_limit()} screenshots.")
        elif getattr(request, "evidence_upload_too_large", False):
            form.add_error("files", "Choose screenshots within the displayed limits.")
        elif set(request.FILES) - {"files"}:
            form.add_error("files", "Choose images through the Screenshots field.")
        elif form.is_valid():
            try:
                run = start_import(
                    request.user,
                    case.pk,
                    form.cleaned_data["files"],
                    form.cleaned_data["app"],
                    form.cleaned_data["submission_id"],
                    decisions={
                        key.removeprefix("duplicate_"): (
                            value,
                            request.POST.get(
                                f"confirmation_{key.removeprefix('duplicate_')}", ""
                            ),
                        )
                        for key, value in request.POST.items()
                        if key.startswith("duplicate_")
                    },
                )
            except ScreenshotDuplicates as error:
                duplicates = error.duplicates
                form.add_error(None, error.messages)
                status = 409
            except ValidationError as error:
                form.add_error(None, error.messages)
                status = 409
            except AnalysisError as error:
                form.add_error(None, error_message(error.code))
                status = 409
            except DatabaseError, OSError:
                form.add_error(
                    None,
                    "Select the same screenshots and retry this import.",
                )
                status = 503
            else:
                return redirect(
                    _review_url(case, run, **import_origin(request, uploading=True))
                )
    return render(
        request,
        "phone/screenshot_upload.html",
        case_context(case, request.user)
        | {
            "form": form,
            "duplicates": duplicates,
            "nav_section": "evidence",
            "back_url": import_intake_url(request, case.pk),
            **import_back(request, case.pk),
        },
        status=status,
    )


def _marked_region(case, row, field="region"):
    if region := row.get(field):
        return marked_preview_region(
            reverse("core:evidence:preview", args=(case.pk, "image", row["image"].pk)),
            region,
        )
    return None


def _matching(value, choices, name):
    if not value:
        return None
    for item in choices:
        if item["id"] == value:
            return item
    raise Http404(f"{name} not found in this review.")


def _actions(request, case, review, row, match):
    action = request.POST.get("action", "") if request.method == "POST" else ""
    revision = {"initial": {"revision": review["revision"]}}

    def data(name):
        return request.POST if action == name else None

    forms = {
        "people": ScreenshotPeopleForm(
            data("people"), case=case, review=review, auto_id="people_%s", **revision
        ),
        "order": ScreenshotOrderForm(
            data("order"), images=review["images"], auto_id="order_%s", **revision
        ),
        "publish": ScreenshotRevisionForm(
            data("publish"), auto_id="publish_%s", **revision
        ),
    }
    if row and not row.get("message_id"):
        labels = record_labels(
            Person.objects.filter(
                case=case, pk__in=[pk for pk in review["people"].values() if pk]
            )
        )
        people = {
            side: labels[pk] for side, pk in review["people"].items() if pk in labels
        }
        forms["message"] = ScreenshotMessageForm(
            data("message"),
            case=case,
            host=request.get_host(),
            row=row,
            people=people,
            initial=revision["initial"].copy(),
        )
    if row and (
        row.get("group_candidate") or action in {"group_match", "clear_group_match"}
    ):
        forms["group_match"] = ScreenshotGroupMatchForm(
            data("group_match"), auto_id="group_match_%s", **revision
        )
        if (
            row.get("group_match")
            or row.get("group_match_pending")
            or action == "clear_group_match"
        ):
            forms["clear_group_match"] = ScreenshotRevisionForm(
                data("clear_group_match"), auto_id="clear_group_match_%s", **revision
            )
    if match:
        forms["match"] = ScreenshotMatchForm(
            data("match"), initial=revision["initial"] | {"decision": match["decision"]}
        )
    return action, forms


def _save_action(request, case, review, row, match, action, form):
    run = review["run"]
    if not form.is_valid():
        return 400, None
    values = form.cleaned_data
    try:
        if action == "publish":
            publish_ready(
                request.user,
                case.pk,
                run.pk,
                values["revision"],
                review=review,
                approved=request.POST.getlist("approved"),
            )
        elif action in {"group_match", "clear_group_match"}:
            save_group_match(
                request.user,
                case.pk,
                run.pk,
                values["revision"],
                row["id"],
                target_id=values.get("target"),
                proof=values.get("proof", ""),
            )
        else:
            if action == "message":
                changes = {"rows": {row["id"]: values["message"]}}
            elif action == "match":
                changes = {"matches": {match["id"]: values["decision"]}}
            else:
                changes = {action: values[action]}
            save_review(
                request.user,
                case.pk,
                run.pk,
                values["revision"],
                **changes,
            )
    except ValidationError as error:
        form.add_error(None, error.messages)
        return 409, None
    except AnalysisError as error:
        form.add_error(None, error_message(error.code))
        return 409, None
    except DatabaseError:
        form.add_error(None, "The review could not be saved. Retry these selections.")
        return 503, None
    messages.success(
        request,
        {
            "people": "Participants saved.",
            "order": "Screenshot order confirmed.",
            "message": "Message review saved.",
            "match": "Overlap decision saved.",
            "group_match": "Conversation match confirmed.",
            "clear_group_match": "Conversation match cleared.",
            "publish": "Ready messages are available in Conversations.",
        }[action],
    )
    return 200, redirect(_return_url(request, case, run, row))


def _group_match_context(request, case, review, row, forms):
    if not row or not (candidate := row.get("group_candidate")):
        return {}
    run = review["run"]
    direction = (candidate["sender"], candidate["recipient"])
    if identifier := request.GET.get("target"):
        try:
            target_id = UUID(identifier)
        except ValueError:
            return {"group_target_unavailable": True}
        target = resolve_message_match(case, *direction, target_id)
        if target is None:
            return {"group_target_unavailable": True}
        if not forms["group_match"].is_bound:
            forms["group_match"].initial.update(
                target=target_id,
                proof=confirmation_proof(run, review["revision"], candidate, target),
            )
        return {
            "group_target": target,
            "group_candidate_sources": [
                source for source in review["rows"] if source["id"] in candidate["rows"]
            ],
        }

    query = request.GET.get("match_query", "").strip()[:256]
    choices = message_match_choices(case, *direction)
    if query:
        choices = choices.filter(body__icontains=query)
    choices = transcript_messages(message_previews(choices), case).order_by(
        "-created_at", "pk"
    )
    page = Paginator(choices, 20).get_page(request.GET.get("match_page"))
    for message in page.object_list:
        message.compare_url = (
            _review_url(
                case, run, **_list_params(request), message=row["id"], target=message.pk
            )
            + "#existing-message-match"
        )
    return {"group_match_page": page, "group_match_query": query}


def _review_context(request, case, review, row, match):
    run = review["run"]
    origin = import_origin(request)
    list_params = _list_params(request)
    list_params.setdefault("page", 1)
    status_filter = list_params.get("state", "")
    rows = review["rows"]
    message_ids = [
        candidate["message_id"] for candidate in rows if candidate["message_id"]
    ]
    conversation = None
    if message_ids:
        active_messages = {
            str(pk): message
            for pk, message in (
                scoped_evidence(case, "text-message")
                .filter(is_archived=False)
                .in_bulk(message_ids)
            ).items()
        }
        selector = next(
            (active_messages[key] for key in message_ids if key in active_messages),
            None,
        )
        if selector is not None:
            conversation = conversation_url(case, selector, open_details=False)
    for candidate in rows:
        candidate["state_label"] = _ROW_STATES.get(candidate["state"], "Needs review")
        candidate["review_url"] = _review_url(
            case, run, **list_params, message=candidate["id"]
        )
    manual_pairs = []
    if row:
        order = [entry["image"].pk for entry in review["images"]]
        index = order.index(row["image"].pk)
        if (
            review["confirmed_order"]
            and not row["message_id"]
            and not row["excluded"]
            and index + 1 < len(order)
        ):
            manual_pairs = [
                {"id": f"{row['id']}|{other['id']}", "row": other}
                for other in rows
                if other["image"].pk == order[index + 1]
                and not other["message_id"]
                and not other["excluded"]
            ]
        row["marked_preview"] = _marked_region(case, row)
        row["marked_time"] = _marked_region(case, row, "time_region")
    overlap_rows = (match["first"], match["second"]) if match else ()
    if overlap_rows:
        for candidate in overlap_rows:
            candidate["marked_preview"] = _marked_region(case, candidate)
    for entry in review["images"]:
        entry["status_label"] = _IMAGE_STATES.get(entry["status"], "")
        entry["reason_label"] = _IMAGE_REASONS.get(entry.get("reason"), "")
    for suggestion in review["suggestions"]:
        suggestion["label"] = _MATCH_STATES.get(
            suggestion["decision"], "Needs confirmation"
        )
        suggestion["review_url"] = _review_url(
            case, run, **list_params, overlap=suggestion["id"]
        )
    if status_filter in _ROW_STATES:
        rows = [candidate for candidate in rows if candidate["state"] == status_filter]
    page = Paginator(rows, 25).get_page(list_params["page"])
    reviewed = next(
        (item for item in review["rows"] if item["id"] == request.GET.get("reviewed")),
        None,
    )
    return {
        "review_list_params": list_params,
        "review_url": _return_url(request, case, run, row),
        "ready_url": _review_url(case, run, **origin, state="ready")
        + "#screenshot-messages",
        "outside_view": reviewed if reviewed and reviewed not in page else None,
        "overlap_rows": overlap_rows,
        "manual_pairs": manual_pairs,
        "status_links": [
            {
                "label": "All messages",
                "url": _review_url(case, run, **origin),
                "current": status_filter not in _ROW_STATES,
            },
            *(
                {
                    "label": label,
                    "url": _review_url(case, run, **origin, state=key),
                    "current": status_filter == key,
                }
                for key, label in _ROW_STATES.items()
                if review["counts"].get(key)
            ),
        ],
        "rows_page": page,
        "conversation_url": conversation,
    }


@product_login_required
@require_http_methods(["GET", "POST"])
def screenshot_review(request, case_id, run_id):
    case = get_case(request.user, case_id, edit=True)
    run = case_run(case, run_id)
    if run.operation != OPERATION:
        raise Http404("Screenshot import not found.")
    context = case_context(case, request.user) | {
        "nav_section": "processing",
        "run": run,
        **import_back(request, case.pk),
        "review_url": _review_url(case, run, **import_origin(request)),
        "pending": run.status in _PENDING,
        "app_label": dict(SCREENSHOT_APPS).get(run.parameters.get("app"), ""),
        "failure_message": error_message(run.error_code) if run.error_code else "",
        "processing_url": reverse(
            "core:analysis:detail", args=(case.pk, run.pk), query={"processing": "1"}
        ),
    }
    status = 200
    if run.status in _REVIEWABLE:
        try:
            review = get_review(request.user, case.pk, run.pk)
        except AnalysisError as error:
            context["source_error"] = error_message(error.code)
            status = 409
        else:
            row = _matching(request.GET.get("message"), review["rows"], "Message")
            match = None
            if pair_id := request.GET.get("overlap"):
                match = next(
                    (pair for pair in review["suggestions"] if pair["id"] == pair_id),
                    None,
                )
                if not match and review["confirmed_order"]:
                    match = overlap_pair(
                        {row["id"]: row for row in review["rows"]},
                        [str(entry["image"].pk) for entry in review["images"]],
                        pair_id,
                    )
                if not match:
                    raise Http404("Overlap not found in this review.")
            action, forms = _actions(request, case, review, row, match)
            if request.method == "POST":
                if action not in forms:
                    return HttpResponseBadRequest("Choose a review action.")
                status, response = _save_action(
                    request, case, review, row, match, action, forms[action]
                )
                if response is not None:
                    return response
            if review["rows"] and not review["counts"]["published"]:
                for entry, field in zip(
                    review["images"], forms["order"].visible_fields(), strict=True
                ):
                    entry["order_field"] = field
            context.update(review=review, selected=row, overlap=match, forms=forms)
            context.update(_review_context(request, case, review, row, match))
            context.update(_group_match_context(request, case, review, row, forms))
    elif request.method == "POST":
        status = 409
    return render_live(request, "phone/screenshot_review.html", context, status=status)
