"""Prepare, review, and publish call history from a retained case CSV."""

from hashlib import sha256
from uuid import UUID

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import DatabaseError
from django.db.models import Count, F, Min, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.evidence.navigation import import_intake_url, intake_params, query_suffix
from core.evidence.queries import get_evidence
from core.evidence.responses import detail_url
from core.evidence.types import CALL_KINDS
from core.storage import canonical_bytes
from people.models import Person
from phone.call_history import (
    MAX_ROWS,
    import_file_limit,
    phone_match_key,
    phone_matches,
)
from phone.call_history_jobs import (
    ERROR_MESSAGES,
    MAX_ATTEMPTS,
    confirm_call_history,
    publication_choice,
    retain_call_history,
    retain_call_history_upload,
    retry_call_history,
    save_call_history_selection,
)
from phone.call_import_forms import (
    CallHistorySelectionForm,
    CallHistorySourceForm,
    CallHistoryUploadForm,
    LinkCallPersonForm,
)
from phone.import_navigation import import_back, import_origin
from phone.models import CallHistoryImport, CallHistoryRow
from phone.models import link_imported_person as save_person_link
from phone.processing import case_call_imports
from ui.live import render_live

CALL_HISTORY_REVIEW = "phone:call_history_review"
ROWS_PER_PAGE = 25
EARLIER_ROWS_PER_PAGE = 5
REVIEW_TABS = {
    "people": "Person matches",
    "rows": "Source rows",
    "overlaps": "Possible overlaps",
    "held": "Rows held for review",
}


@product_login_required
@require_http_methods(["GET", "POST"])
def call_history_upload(request, case_id):
    case = get_case(request.user, case_id, edit=True)
    if value := request.GET.get("document"):
        try:
            document_id = UUID(value)
        except ValueError:
            raise Http404("Document not found.") from None
        document = get_evidence(case, "document", document_id)
        if document.is_archived:
            raise Http404("Restore this CSV before importing calls.")
        return _review_source(request, case, document)

    is_post = request.method == "POST"
    form = CallHistoryUploadForm(
        request.POST if is_post else None,
        request.FILES if is_post else None,
        byte_limit=import_file_limit(),
    )
    status = 200
    if is_post:
        status = 400
        if getattr(request, "evidence_upload_too_large", False):
            form.add_error(None, "Choose a CSV within the displayed size limit.")
            status = 413
        elif sum(len(files) for _, files in request.FILES.lists()) > 1:
            form.add_error(None, "Choose one CSV at a time.")
        elif form.is_valid():
            data = form.cleaned_data
            try:
                document = retain_call_history_upload(
                    request.user,
                    case.pk,
                    submission_id=data["submission_id"],
                    original=data["file"],
                )
            except ValidationError as error:
                form.add_error(None, error)
            except OSError, DatabaseError:
                form.add_error(
                    None,
                    "The CSV could not be retained. Keep your file and try again.",
                )
                status = 503
            else:
                query = {"document": document.pk}
                if request.GET.get("from") == "intake":
                    query = intake_params(request)
                    query["from"] = "intake"
                    query["document"] = str(document.pk)
                return redirect(
                    reverse(
                        "phone:call_history_upload",
                        args=[case.pk],
                        query=query,
                    )
                )
    return render(
        request,
        "phone/call_history_upload.html",
        {
            **case_context(case, request.user),
            "form": form,
            "max_csv_bytes": import_file_limit(),
            "max_csv_rows": f"{MAX_ROWS:,}",
            "nav_section": "evidence",
            "back_url": import_intake_url(request, case.pk),
        },
        status=status,
    )


def _review_source(request, case, document):
    default_timezone = request.user.timezone or "America/Toronto"
    is_post = request.method == "POST"
    form = CallHistorySourceForm(
        request.POST if is_post else None, case=case, default_timezone=default_timezone
    )
    status = 200
    if is_post:
        status = 400
        if getattr(request, "evidence_upload_too_large", False):
            form.add_error(None, "Choose a source for the retained CSV.")
            status = 413
        elif request.FILES:
            form.add_error(None, "Choose a source for the retained CSV.")
        elif form.is_valid():
            data = form.cleaned_data
            try:
                batch = retain_call_history(
                    request.user,
                    case.pk,
                    submission_id=data["submission_id"],
                    document=document,
                    source=data["source"],
                    source_label=data["source_label"],
                    timezone=data["timezone"],
                )
            except ValidationError as error:
                form.add_error(None, error)
            except OSError, DatabaseError:
                form.add_error(None, "The CSV review could not be prepared. Try again.")
                status = 503
            else:
                return redirect(
                    reverse(
                        CALL_HISTORY_REVIEW,
                        args=(case.pk, batch.pk),
                        query=import_origin(request, uploading=True),
                    )
                )
    from_intake = request.GET.get("from") == "intake"
    return render(
        request,
        "phone/call_history_source.html",
        {
            **case_context(case, request.user),
            "form": form,
            "source_document": document,
            "default_timezone": default_timezone,
            "nav_section": "evidence",
            "back_url": import_intake_url(request, case.pk)
            if from_intake
            else reverse(
                "core:evidence:detail", args=[case.pk, "document", document.pk]
            ),
            "back_label": "Back to Add evidence"
            if from_intake
            else "Back to source CSV",
        },
        status=status,
    )


def _review_url(request, batch, view, page):
    parameters = import_origin(request) | {"view": view, "page": page}
    if view == "rows":
        for field in ("row", "group", "earlier_page"):
            if value := _row_number(request.GET.get(field, "")):
                parameters[field] = value
    return reverse(
        CALL_HISTORY_REVIEW,
        args=(batch.case_id, batch.pk),
        query=parameters,
        fragment="call-review-choices",
    )


def _row_number(value):
    if value.isascii() and value.isdecimal() and len(value) <= 9:
        return int(value)
    return None


def _review_people(request, rows, people):
    matches = phone_matches(people)
    groups = list(
        rows.filter(issue="")
        .exclude(identifier="")
        .values("identifier")
        .annotate(call_count=Count("pk"), group_row=Min("number"))
        .order_by("-call_count", "identifier")
    )
    for group in groups:
        key = phone_match_key(group["identifier"])
        group["automatic_person"] = matches.get(key)
        group["ambiguous"] = key in matches and matches[key] is None
        group["field_name"] = f"group_{group['group_row']}"
    groups.sort(key=lambda group: group["automatic_person"] is None)
    page = Paginator(groups, ROWS_PER_PAGE).get_page(request.GET.get("page"))
    submitted_names = {name for name in request.POST if name.startswith("group_")}
    if not submitted_names:
        return page, list(page)
    if len(submitted_names) > ROWS_PER_PAGE:
        return page, None
    # Person edits can reorder the page while its original form is open.
    submitted_groups = [
        group for group in groups if group["field_name"] in submitted_names
    ]
    if len(submitted_groups) != len(submitted_names):
        return page, None
    return page, submitted_groups


def _match_summary(groups, selection):
    saved = selection.get("group_people", {})
    remaining = {}
    counts = {"linked": 0, "unlinked": 0, "ambiguous": 0, "unmatched": 0}
    for group in groups:
        identifier = group["identifier"]
        if identifier in saved:
            counts["linked" if saved[identifier] else "unlinked"] += 1
        elif group["automatic_person"]:
            remaining[identifier] = group["automatic_person"]
        else:
            counts["ambiguous" if group["ambiguous"] else "unmatched"] += 1
    counts["suggested"] = len(remaining)
    counts["revision"] = sha256(canonical_bytes(remaining)).hexdigest()
    return counts, remaining


def _publication_counts(rows, selection):
    counts = {"linked": 0, "unlinked": 0, "skipped": 0}
    ready = (
        rows.filter(issue="")
        .order_by()
        .values_list("number", "identifier", ~Q(overlap_candidates=[]))
    )
    for number, identifier, overlap in ready.iterator():
        keep, person = publication_choice(selection, number, identifier, overlap)
        if not keep:
            counts["skipped"] += 1
        else:
            counts["linked" if person else "unlinked"] += 1
    return counts


def _review_rows(request, rows, view):
    if view == "held":
        source = rows.exclude(issue="")
    elif view == "overlaps":
        source = rows.exclude(overlap_candidates=[])
    else:
        source = rows
        if group := _row_number(request.GET.get("group", "")):
            identifier = (
                rows.filter(number=group, issue="")
                .values_list("identifier", flat=True)
                .first()
            )
            source = (
                source.filter(identifier=identifier, issue="")
                if identifier
                else source.none()
            )
        if number := _row_number(request.GET.get("row", "")):
            source = source.filter(number=number)
    return Paginator(source, ROWS_PER_PAGE).get_page(request.GET.get("page"))


def _row_details(request, rows, batch, case, form):
    focus_row = len(rows) == 1 and request.GET.get("row") == str(rows[0].number)
    earlier_pages = {
        row.number: Paginator(row.overlap_candidates, EARLIER_ROWS_PER_PAGE).get_page(
            request.GET.get("earlier_page") if focus_row else 1
        )
        for row in rows
        if row.overlap_candidates
    }
    candidate_ids = {
        key for earlier_page in earlier_pages.values() for key in earlier_page
    }
    candidates = (
        CallHistoryRow.objects.filter(
            pk__in=candidate_ids,
            batch__case=case,
            batch__source=batch.source,
            batch__document__case=case,
            batch__source_sha256=F("batch__document__sha256"),
            issue="",
        )
        .filter(
            Q(batch=batch)
            | Q(
                batch__status=CallHistoryImport.Status.COMPLETED,
                disposition=CallHistoryRow.Disposition.PUBLISHED,
            )
        )
        .select_related("batch__document")
        .only("number", "batch_id", "batch__document__original_filename")
    )
    by_id = {str(candidate.pk): candidate for candidate in candidates}
    fingerprints = {row.fingerprint for row in rows if row.overlap_candidates}
    incoming_counts = {
        value["fingerprint"]: value["count"]
        for value in batch.rows.filter(fingerprint__in=fingerprints, issue="")
        .order_by()
        .values("fingerprint")
        .annotate(count=Count("pk"))
    }
    return [
        {
            "row": row,
            "candidates": [
                by_id[key] for key in earlier_pages.get(row.number, ()) if key in by_id
            ],
            "earlier_page": earlier_pages.get(row.number),
            "focus_row": focus_row,
            "incoming_count": incoming_counts.get(row.fingerprint, 0),
            "person_field": form[f"person_{row.number}"]
            if form and f"person_{row.number}" in form.fields
            else None,
            "overlap_field": form[f"overlap_{row.number}"]
            if form and f"overlap_{row.number}" in form.fields
            else None,
        }
        for row in rows
    ]


def _review_page(request, case, batch, *, can_edit):
    status_values = CallHistoryImport.Status
    processing = batch.status in {status_values.PREPARING, status_values.PUBLISHING}
    failed = batch.status in {
        status_values.PREPARE_FAILED,
        status_values.PUBLISH_FAILED,
    }
    completed = batch.status == status_values.COMPLETED
    review_ready = (
        batch.status == status_values.REVIEW and not batch.document.is_archived
    )
    view = request.GET.get("view", "rows" if completed else "people")
    confirming = view == "confirm" and review_ready and can_edit
    if (view not in REVIEW_TABS and not confirming) or (completed and view == "people"):
        view = "rows"
    rows = batch.rows.order_by("number")
    counts = rows.aggregate(
        total=Count("pk"),
        held=Count("pk", filter=~Q(issue="")),
        overlaps=Count("pk", filter=~Q(overlap_candidates=[]) & Q(issue="")),
        published=Count("pk", filter=Q(disposition="published")),
        skipped=Count("pk", filter=Q(disposition="skipped")),
    )
    counts["ready"] = counts["total"] - counts["held"]
    overlaps_need_confirmation = (
        counts["overlaps"] > 0 and "overlap_keep" not in batch.selection
    )
    page_rows_query = (
        rows.select_related("phonecallevidence", "facetimeevidence")
        if completed
        else rows
    )
    can_choose = review_ready and can_edit
    people = (
        list(Person.objects.filter(case=case))
        if (can_choose and view in {"people", "rows"})
        or (review_ready and view == "people")
        else ()
    )
    page_obj = None
    groups = []
    groups_changed = False
    summary = None
    remaining = {}
    if confirming:
        counts.update(_publication_counts(rows, batch.selection))
    elif review_ready and view == "people":
        page_obj, groups = _review_people(request, rows, people)
        summary, remaining = _match_summary(
            page_obj.paginator.object_list, batch.selection
        )
        if groups is None:
            groups_changed = True
            groups = list(page_obj)
    elif review_ready or completed:
        page_obj = _review_rows(request, page_rows_query, view)
    action = request.POST.get("action")
    matches_changed = (action == "apply" or "matches_revision" in request.POST) and (
        not summary or request.POST.get("matches_revision") != summary["revision"]
    )
    choice_error = ""
    if matches_changed:
        choice_error = (
            "Phone matches changed. Review the refreshed choices to continue."
        )
    elif groups_changed:
        choice_error = (
            "Person matches changed. Review the refreshed choices to continue."
        )
    if matches_changed and summary:
        # Discard old prefills so they cannot become manual choices on resubmission.
        groups = list(page_obj)
    page_rows = list(page_obj) if page_obj and view != "people" else []
    form = None
    if can_choose and not confirming:
        form = CallHistorySelectionForm(
            request.POST if request.method == "POST" and not choice_error else None,
            batch=batch,
            view=view,
            groups=groups,
            rows=page_rows,
            people=people,
        )
    automatic_groups = []
    unmatched_groups = []
    for group in groups:
        section = automatic_groups if group["automatic_person"] else unmatched_groups
        section.append((group, form[group["field_name"]] if form else None))
    return (
        {
            "view": view,
            "tabs": REVIEW_TABS,
            "form": form,
            "page_obj": page_obj,
            "match_summary": summary,
            "confirming": confirming,
            "automatic_groups": automatic_groups,
            "unmatched_groups": unmatched_groups,
            "counts": counts,
            "overlaps_need_confirmation": overlaps_need_confirmation,
            "can_publish": counts["ready"]
            and (not overlaps_need_confirmation or view == "overlaps"),
            "review_ready": review_ready,
            "processing": processing,
            "can_retry": (
                can_edit
                and not batch.document.is_archived
                and batch.attempts < MAX_ATTEMPTS
            ),
            "failed": failed,
            "completed": completed,
        },
        page_rows,
        remaining,
        choice_error,
    )


def _submit_review(request, batch, review, remaining, choice_error):
    review_url = reverse(
        CALL_HISTORY_REVIEW,
        args=(batch.case_id, batch.pk),
        query=import_origin(request),
    )
    action = request.POST.get("action")
    form = review["form"]
    if batch.document.is_archived:
        raise ValidationError("Restore this CSV before continuing the import.")
    if batch.status == CallHistoryImport.Status.COMPLETED or (
        batch.status == CallHistoryImport.Status.PUBLISHING
        and action in {"publish", "confirm"}
    ):
        return redirect(review_url)
    if action == "retry":
        retry_call_history(
            request.user,
            batch.case_id,
            batch.pk,
            expected_attempt=request.POST.get("expected_attempt"),
        )
        return redirect(review_url)
    if review["confirming"] and action == "confirm":
        confirm_call_history(
            request.user,
            batch.case_id,
            batch.pk,
            reviewed_attempt=request.POST.get("reviewed_attempt"),
        )
        return redirect(review_url)
    if not form or action not in {"save", "publish", "apply"}:
        raise ValidationError("Refresh this import to see the available actions.")
    if choice_error:
        raise ValidationError(choice_error)
    if not form.is_valid():
        return None
    view = review["view"]
    page_number = review["page_obj"].number if review["page_obj"] else 1
    reviewed_attempt = form.cleaned_data["reviewed_attempt"]
    if action == "publish" and not review["counts"]["ready"]:
        raise ValidationError("This CSV has no calls ready to publish.")
    if (
        action == "publish"
        and review["overlaps_need_confirmation"]
        and view != "overlaps"
    ):
        raise ValidationError(
            "Choose how to handle possible overlaps before publishing."
        )
    choices = form.choices()
    if action == "apply":
        # The current page can include corrections and explicit blanks.
        choices["group_people"] = remaining | choices["group_people"]
    save_call_history_selection(
        request.user,
        batch.case_id,
        batch.pk,
        reviewed_attempt=reviewed_attempt,
        suggestions=remaining,
        **choices,
    )
    if action == "publish":
        return redirect(_review_url(request, batch, "confirm", 1))
    messages.success(request, "Review choices saved.")
    return redirect(_review_url(request, batch, view, page_number))


@product_login_required
@require_http_methods(["GET", "POST"])
def call_history_review(request, case_id, import_id):
    is_post = request.method == "POST"
    case = get_case(request.user, case_id, edit=is_post)
    batch = get_object_or_404(
        case_call_imports(case).select_related("document", "source"),
        pk=import_id,
    )
    context = case_context(case, request.user)
    review, page_rows, remaining, choice_error = _review_page(
        request, case, batch, can_edit=context["can_edit"]
    )
    error_message = ""
    status = 200
    if is_post:
        status = 400
        try:
            response = _submit_review(request, batch, review, remaining, choice_error)
            if response is not None:
                return response
        except ValidationError as error:
            error_message = " ".join(error.messages)
    return render_live(
        request,
        "phone/call_history_review.html",
        {
            **context,
            **import_back(request, case.pk),
            "batch": batch,
            **review,
            "rows": _row_details(request, page_rows, batch, case, review["form"])
            if page_rows
            else (),
            "error_message": error_message,
            "processing_error": ERROR_MESSAGES.get(batch.error),
            "nav_section": "evidence",
        },
        status=status,
    )


@product_login_required
@require_http_methods(["GET", "POST"])
def link_imported_person(request, case_id, kind, evidence_id):
    if kind not in CALL_KINDS:
        raise Http404("Call not found.")
    case = get_case(request.user, case_id, edit=True)
    item = get_evidence(case, kind, evidence_id)
    if not item.import_row_id:
        raise Http404("Imported call not found.")
    is_post = request.method == "POST"
    reader_url = detail_url(case, kind, item) + query_suffix(request)
    form = LinkCallPersonForm(
        request.POST if is_post else None,
        case=case,
        item=item,
    )
    status = 200
    if item.is_archived or not form.fields["role"].choices:
        status = 409
        form = None
    elif is_post:
        status = 400
        if form.is_valid():
            try:
                save_person_link(item, actor=request.user, **form.cleaned_data)
            except ValidationError as error:
                form.add_error(None, error)
            else:
                messages.success(request, "Person linked to the call.")
                return redirect(reader_url)
    return render(
        request,
        "phone/link_call_person.html",
        {
            **case_context(case, request.user),
            "item": item,
            "form": form,
            "reader_url": reader_url,
            "nav_section": "evidence",
        },
        status=status,
    )
