"""Compare a roster and a report for one retained image, entirely in the case."""

import hashlib
import json
from datetime import timedelta
from time import monotonic
from uuid import UUID

from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Length
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.http import require_http_methods

from cases.permissions import case_context, get_case, get_case_for_verified_user
from config.access import product_login_required
from core.analysis.errors import AnalysisError
from core.evidence.citation_navigation import citation_link
from core.evidence.queries import active_at_cutoff, scoped_evidence
from core.parsers import MAX_BYTES, preview_slot
from core.storage import verify_file_contents
from core.usage_budget import reserve_request
from ui.navigation import list_params

from .assignment_forms import prepare, review_forms
from .assignments import MAX_TEXT, assess, cutoff, event_window
from .models import AssignmentReview


def _image(case, pk):
    return get_object_or_404(scoped_evidence(case, "image"), pk=pk, is_archived=False)


def _check_image(event, actor):
    if event.byte_size > MAX_BYTES:
        return "Assignment review supports images up to 16 MiB."
    if not reserve_request(
        "assignment-checks",
        actor.pk,
        event.case_id,
        installation_limit=144,
        account_limit=36,
        case_limit=72,
        window=timedelta(minutes=1),
    ):
        return "Too many assignment checks. Try again in a minute."
    try:
        with preview_slot(actor.pk, event.case_id):
            verify_file_contents(event, event.case_id, deadline=monotonic() + 5)
    except AnalysisError as error:
        if error.code == "preview_busy":
            return "Image verification is busy. Try again shortly."
        return "The original image could not be verified."
    return ""


def _texts(case):
    return (
        scoped_evidence(case, "text")
        .filter(is_archived=False)
        .alias(characters=Length("body"))
    )


def _selected(case, pk):
    try:
        item = get_object_or_404(
            _texts(case).select_related("uploaded_by"),
            pk=UUID(str(pk)),
            characters__lte=MAX_TEXT,
        )
    except ValueError:
        raise Http404 from None
    if hashlib.sha256(item.body.encode()).hexdigest() != item.sha256:
        raise Http404
    return item


def _history(case, event):
    return AssignmentReview.objects.filter(
        case=case, event=event, schedule__case=case, report__case=case
    ).select_related("reviewed_by")


def _picker(request, case, event, context):
    query = list_params(request, "history")
    records = (
        _texts(case)
        .only("id", "title", "source", "created_at")
        .order_by("-created_at", "id")
    )
    if value := query.get("q"):
        records = records.filter(Q(title__icontains=value) | Q(source__icontains=value))
    schedule = request.GET.get("schedule")
    report = request.GET.get("report")
    for key, pk in (("schedule", schedule), ("report", report)):
        if pk:
            context[key] = _selected(case, pk)
            query[key] = str(context[key].pk)
    context.update(
        too_large=event.byte_size > MAX_BYTES,
        page=Paginator(records.annotate(size=Length("body")), 10).get_page(
            query.get("page")
        ),
        history=Paginator(
            _history(case, event)
            .defer("snapshot")
            .select_related("reviewed_by", "schedule", "report")
            .defer("schedule__body", "report__body"),
            10,
        ).get_page(query.get("history")),
        query=query,
        maximum=MAX_TEXT,
    )
    return render(request, "image/assignment_picker.html", context)


def _links(request, case, groups):
    for group in groups:
        for line in group["lines"]:
            anchor = f"{group['key']}-{line['number']}"
            url = reverse(
                "core:evidence:detail",
                args=[case.pk, "text", group["source"].pk],
                query={"passage": f"{line['start']}-{line['end']}"},
                fragment="cited-passage",
            )
            line["anchor"] = anchor
            # Unsaved comparisons open originals in a new tab. A GET cannot
            # reconstruct the draft or the line anchors on its POST preview.
            line["url"] = url
            if request.method == "GET":
                line["url"] = citation_link(
                    url, request.path + "#" + anchor, case.pk, "Back to assignments"
                )


def _answers(review):
    accounts = assess(review)
    through = cutoff(review.snapshot["clock"]["through"])
    if through:
        for kind, items in (
            ("image", [review.event_id]),
            ("text", [review.schedule_id, review.report_id]),
        ):
            if active_at_cutoff(
                scoped_evidence(review.case, kind), kind, through
            ).filter(pk__in=items).count() != len(items):
                raise ValidationError(
                    "Choose records active at the cutoff with no later restoration."
                )
    return accounts


def _confirmed(request, review, context):
    """The case lock covers the revision check and both history writes."""
    latest = (
        _history(review.case, review.event)
        .filter(kind=review.kind, resource=review.resource)
        .first()
    )
    if latest and latest.created_at >= timezone.now():
        raise ValidationError(
            "Check the system clock. The last review must precede this one."
        )
    current = latest if latest and latest.current else None
    version = salted_hmac(
        "assignment-review",
        json.dumps(
            [
                str(request.user.pk),
                str(review.case_id),
                review.kind,
                review.resource,
                review.snapshot,
                [
                    [str(item.edited_at), str(item.archive_changed_at)]
                    for item in (review.event, review.schedule, review.report)
                ],
                str(current.pk) if current else None,
            ],
            sort_keys=True,
        ),
        algorithm="sha256",
    ).hexdigest()
    context.update(revision=version, current=current)
    if "save" not in request.POST:
        return False
    if not constant_time_compare(request.POST["save"], version):
        context["conflict"] = (
            "The sources, readings or latest review changed. "
            "Check the comparison again before saving."
        )
        return False
    # A model validation failure returns to the form. Roll back both writes
    # before the view catches it while still holding the outer case lock.
    with transaction.atomic():
        if current:
            AssignmentReview.objects.filter(case=review.case, pk=current.pk).update(
                current=False
            )
        review.save()
    return True


def _selection(request, case, event, review_id):
    if review_id:
        review = get_object_or_404(_history(case, event), pk=review_id)
        schedule, report = review.schedule_id, review.report_id
    else:
        review = AssignmentReview(case=case, event=event, reviewed_by=request.user)
        schedule, report = request.GET.get("schedule"), request.GET.get("report")
    review.schedule = _selected(case, schedule)
    review.report = _selected(case, report)
    if review.schedule_id == review.report_id:
        raise Http404
    return review


def _compose(request, review, context):
    try:
        form, groups = review_forms(
            request.POST if request.method == "POST" else None, review
        )
    except ValidationError as error:
        context["problem"] = error.messages[0]
        return 400
    context.update(form=form, groups=groups)
    if context.get("problem"):
        # A failed image check can redisplay the draft, never an answer.
        return 409
    if not form.is_bound:
        return 200
    if not prepare(review, form, groups):
        return 400
    try:
        accounts = _answers(review)
        if _confirmed(request, review, context):
            return 302
    except ValidationError as error:
        form.add_error(None, error)
        return 400
    context.update(review=review, accounts=accounts)
    return 409 if context.get("conflict") else 200


@product_login_required
@require_http_methods(["GET", "POST"])
def assignments(request, case_id, event_id, review_id=None):
    submit = request.method == "POST"
    if submit and review_id:
        return HttpResponseNotAllowed(["GET"])
    picking = not review_id and not (
        request.GET.get("schedule") and request.GET.get("report")
    )
    if picking and submit:
        raise Http404
    case = get_case(request.user, case_id, edit=not (review_id or picking))
    event = _image(case, event_id)
    context = {
        "event": event,
        "index": reverse("core:evidence:assignments", args=[case_id, event_id]),
        "original": reverse("core:evidence:detail", args=[case_id, "image", event_id]),
    }
    if picking:
        return _picker(request, case, event, context | case_context(case, request.user))
    review = _selection(request, case, event, review_id)
    # Verify outside the lock, then reload access and the exact active records.
    # Even a failed check must not return a page after revocation.
    problem = _check_image(event, request.user) if review_id or submit else ""
    with transaction.atomic():
        if submit or review_id:
            case = get_case_for_verified_user(
                request.user.pk, case_id, edit=submit, lock=submit
            )
            fresh = _image(case, event_id)
            if (fresh.sha256, fresh.byte_size, fresh.file.name) != (
                event.sha256,
                event.byte_size,
                event.file.name,
            ):
                raise Http404
            review = _selection(request, case, fresh, review_id)
        context.update(case_context(case, request.user), event=review.event)
        context["problem"] = problem
        if not review_id:
            status = _compose(request, review, context)
            if status == 302:
                return redirect(
                    "core:evidence:assignment_review", case.pk, event_id, review.pk
                )
        elif problem:
            status = 409
        else:
            try:
                context["accounts"] = _answers(review)
            except ValidationError:
                context["problem"] = (
                    "This review depends on a changed or unavailable record."
                )
                status = 409
            else:
                context.update(saved=review, review=review)
                status = 200
    if review_id:
        context["original"] = citation_link(
            context["original"],
            request.path + "#event-original",
            case.pk,
            "Back to assignments",
        )
    if accounts := context.get("accounts"):
        _links(request, case, accounts)
        clock = review.snapshot["clock"]
        start, _ = event_window(clock["at"], clock["until"], clock["event_offset"])
        try:
            context["day"] = timezone.localdate(start).isoformat()
        except OverflowError:
            pass
    return render(request, "image/assignment_review.html", context, status=status)
