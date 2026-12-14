"""Retain case CSVs, then review and publish them through background jobs."""

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F, Min
from django.forms import CheckboxInput
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.evidence.queries import scoped_evidence
from geo.device_associations import device_dispute, device_summary
from geo.import_forms import (
    DeviceAssociationForm,
    VehicleImportReviewForm,
    VehicleImportUploadForm,
)
from geo.map_navigation import (
    import_trips_return_query,
    trip_intake_params,
    vehicle_import_back,
    vehicle_import_origin,
)
from geo.processing import case_imports
from geo.vehicle_import_jobs import (
    ERROR_MESSAGES,
    ImportSubmissionConflict,
    enqueue_completion,
    enqueue_preparation,
    retain_import,
    retry_import,
)
from geo.vehicle_imports import MAX_BYTES, MAX_GROUPS, MAX_ROWS
from people.choices import record_labels
from ui.live import render_live


def _import_back(case, trips_params, origin):
    if trips_params is not None:
        return reverse(
            "geo:case_map", args=(case.pk,), query=trips_params, fragment="trip-list"
        ), "Back to Trips"
    if origin:
        return vehicle_import_back(case, origin)
    return reverse("core:evidence:list", args=(case.pk,)), "Back to evidence"


@product_login_required
@require_http_methods(["GET", "POST"])
def vehicle_import_upload(request, case_id):
    case = get_case(request.user, case_id, edit=True)
    trips_params = trip_intake_params(case, request.GET)
    origin = vehicle_import_origin(case, request.GET)
    vehicle_hint = (trips_params or {}).get("vehicle_id") or origin.get("vehicle")
    if vehicle_hint:
        vehicle_hint = case.vehicles.filter(pk=vehicle_hint).first()
    form = VehicleImportUploadForm(
        request.POST if request.method == "POST" else None,
        request.FILES if request.method == "POST" else None,
        case=case,
        initial={"vehicle": vehicle_hint},
    )
    status = 200
    if request.method == "POST":
        status = 400
        if getattr(request, "evidence_upload_too_large", False):
            form.add_error(None, "Choose a CSV within the displayed import size limit.")
        elif form.is_valid():
            try:
                batch, created = retain_import(
                    request.user,
                    case_id,
                    submission_id=form.cleaned_data["submission_id"],
                    original=form.cleaned_data["file"],
                    timezone=form.cleaned_data["timezone"],
                    vehicle=form.cleaned_data["vehicle"],
                    source=form.cleaned_data["source"],
                )
            except ImportSubmissionConflict as error:
                form.add_error(None, error)
                status = 409
            except OSError, ValidationError:
                form.add_error(
                    None,
                    "The CSV could not be retained. Select it again and retry; "
                    "no observations were imported.",
                )
                status = 503
            else:
                if created:
                    messages.success(
                        request,
                        "CSV retained. Its review is being prepared in the background.",
                    )
                return redirect(
                    reverse(
                        "geo:vehicle_import_review",
                        args=(case.pk, batch.pk),
                        query=import_trips_return_query(trips_params) or origin,
                    )
                )
    back_url, back_label = _import_back(case, trips_params, origin)
    return render(
        request,
        "geo/import_upload.html",
        {
            **case_context(case, request.user),
            "form": form,
            "back_url": back_url,
            "back_label": back_label,
            "nav_section": "evidence",
            "max_csv_bytes": min(MAX_BYTES, settings.PANDECT_MAX_FILE_BYTES),
            "max_csv_rows": f"{MAX_ROWS:,}",
            "max_csv_groups": MAX_GROUPS,
        },
        status=status,
    )


def _duplicate_sources(case, batch, rows):
    """Find the first retained match and earliest CSV occurrence for this page."""
    fingerprints = {row.fingerprint for row in rows if row.duplicate}
    if not fingerprints:
        return
    earliest = dict(
        batch.rows.filter(fingerprint__in=fingerprints)
        .order_by()
        .values("fingerprint")
        .annotate(first=Min("number"))
        .values_list("fingerprint", "first")
    )
    matches = (
        scoped_evidence(case, "vehicle-location")
        .filter(
            import_batch__timezone=batch.timezone,
            raw_fingerprint__in=fingerprints,
        )
        .order_by("raw_fingerprint", "created_at", "pk")
        .distinct("raw_fingerprint")
    )
    first = {
        item.raw_fingerprint: item
        for item in matches.only(
            "pk", "raw_fingerprint", "source_row", "vehicle_id", "is_archived"
        )
    }
    labels = record_labels(case.vehicles.defer("notes")) if first else {}
    for row in rows:
        if not row.duplicate:
            continue
        if match := first.get(row.fingerprint):
            row.match = match
            row.vehicle_label = labels.get(str(match.vehicle_id))
        if (number := earliest.get(row.fingerprint)) and number < row.number:
            row.earlier_number = number


def _draft_key(batch):
    return f"vehicle_import_review_draft:{batch.pk}"


def _review_form(request, case, batch, *, can_edit):
    initial = {"confirm_duplicates": batch.duplicates_confirmed}
    if request.method == "GET":
        initial.update(request.session.pop(_draft_key(batch), {}))
    if (
        can_edit
        and batch.status == "review"
        and not batch.completed_at
        and not batch.document.is_archived
    ):
        return VehicleImportReviewForm(
            request.POST if request.method == "POST" else None,
            case=case,
            groups=batch.groups,
            duplicates=batch.duplicate_count > 0,
            default_vehicle=batch.selected_vehicle_id,
            vehicle_mapping=batch.vehicle_mapping,
            initial=initial,
        )
    return None


def _save_draft(request, batch, form, trips_query, focus_row):
    action = request.POST.get("action")
    # Temporarily carry unfinished choices through preview or creation.
    # Confirmation still requires reviewing and submitting the import.
    draft = {}
    for index in range(len(batch.groups)):
        name = f"vehicle_{index}"
        value = form[name].value()
        draft[name] = value if form.fields[name].valid_value(value) else ""
    if "confirm_duplicates" in form.fields:
        draft["confirm_duplicates"] = form["confirm_duplicates"].value()
    request.session[_draft_key(batch)] = draft
    if action == "browse_rows":
        preview = trips_query.copy()
        anchor = "import-source-rows"
        if request.GET.get("rows") == "duplicates":
            preview["rows"] = "duplicates"
        page = request.GET.get("page", "")
        if page.isdecimal() and len(page) <= 6:
            preview["page"] = page
        elif focus_row:
            preview["source_row"] = focus_row
            anchor = f"source-row-{focus_row}"
        return redirect(
            reverse(
                "geo:vehicle_import_review",
                args=(batch.case_id, batch.pk),
                query=preview,
                fragment=anchor,
            )
        )
    return redirect(
        reverse(
            "vehicle:create_for_import",
            args=(batch.case_id, batch.pk),
            query=trips_query,
        )
    )


def _review_choices(request, batch, form):
    if form and form.is_valid() and not batch.invalid_count:
        mapping = {
            str(index): form.cleaned_data[f"vehicle_{index}"]
            for index in range(len(batch.groups))
        }
        return mapping, form.cleaned_data.get("confirm_duplicates", False)
    elif form is None and (batch.completed_at or batch.phase == "publish"):
        # A late submission may reference a vehicle since removed. The
        # locked service compares it to the saved choices.
        checkbox = CheckboxInput()
        if checkbox.value_from_datadict(request.POST, {}, "confirm"):
            mapping = {
                str(index): request.POST.get(f"vehicle_{index}")
                for index in range(len(batch.groups))
            }
            return mapping, checkbox.value_from_datadict(
                request.POST, {}, "confirm_duplicates"
            )
    return None


def _submit_review(request, batch, form, trips_query, focus_row):
    review_url = reverse(
        "geo:vehicle_import_review", args=(batch.case_id, batch.pk), query=trips_query
    )
    if batch.document.is_archived and not batch.completed_at:
        raise ValidationError(ERROR_MESSAGES["source_archived"])
    action = request.POST.get("action")
    if action == "prepare":
        prepared = enqueue_preparation(request.user, batch.case_id, batch.pk)
        messages.success(
            request,
            "This import was already completed."
            if prepared.completed_at
            else "The review is being prepared in the background.",
        )
        return redirect(review_url)
    if action == "retry":
        retried = retry_import(
            request.user,
            batch.case_id,
            batch.pk,
            expected_attempt=request.POST.get("expected_attempt"),
        )
        if retried.status in {"review", "failed"}:
            return redirect(review_url)
        messages.success(
            request,
            "This import was already completed."
            if retried.completed_at
            else "The import has been queued for another attempt.",
        )
        return redirect(review_url)
    if action in ("add_vehicle", "browse_rows") and form and not batch.invalid_count:
        return _save_draft(request, batch, form, trips_query, focus_row)
    if action or not (choices := _review_choices(request, batch, form)):
        return None
    mapping, duplicates = choices
    confirmed = enqueue_completion(
        request.user,
        batch.case_id,
        batch.pk,
        mapping,
        confirm_duplicates=duplicates,
    )
    messages.success(
        request,
        "This import was already completed."
        if confirmed.completed_at
        else "Vehicle location confirmation saved. See the status below.",
    )
    return redirect(review_url)


def _review_rows(request, case, batch, focus_row):
    rows_page = None
    observations_page = None
    trips_url = ""
    invalid = (
        batch.status == "review" and not batch.completed_at and batch.invalid_count
    )
    correction_only = bool(invalid and request.GET.get("rows") != "all")
    duplicates_only = bool(
        batch.duplicate_count
        and not invalid
        and request.GET.get("rows") == "duplicates"
    )
    if batch.completed_at:
        observations = (
            batch.observations.filter(case=case, vehicle__case_id=F("case_id"))
            .select_related("vehicle")
            .order_by("source_row")
        )
        observations_page = Paginator(observations, 50).get_page(
            request.GET.get("page")
        )
        if observations_page:
            vehicle_id = observations_page[0].vehicle_id
            one_vehicle = not observations.exclude(vehicle_id=vehicle_id).exists()
            trips_url = reverse(
                "geo:case_map",
                args=(case.pk,),
                query={"vehicle_id": vehicle_id} if one_vehicle else None,
            )
    elif batch.status == "review" and not batch.document.is_archived:
        rows = batch.rows.order_by("number")
        if correction_only:
            rows = rows.exclude(errors=[])
        if duplicates_only:
            rows = rows.filter(duplicate=True)
        pages = Paginator(rows, 50)
        number = request.GET.get("page")
        if focus_row and not number:
            # Blank CSV records retain their numbers but take no preview space.
            number = rows.filter(number__lt=focus_row).count() // pages.per_page + 1
        rows_page = pages.get_page(number)
        _duplicate_sources(case, batch, rows_page)
    skipped_count = batch.duplicate_count if not batch.duplicates_confirmed else 0
    return {
        "trips_url": trips_url,
        "rows": rows_page,
        "focus_row": focus_row,
        "invalid": bool(invalid),
        "correction_only": correction_only,
        "duplicates_only": duplicates_only,
        "observations": observations_page,
        "imported_count": batch.row_count - skipped_count,
        "skipped_count": skipped_count,
        "nonduplicate_count": batch.row_count - batch.duplicate_count,
        "page_obj": observations_page or rows_page,
    }


@product_login_required
@require_http_methods(["GET", "POST"])
def vehicle_import_review(request, case_id, import_id):
    case = get_case(request.user, case_id, edit=request.method == "POST")
    batch = get_object_or_404(
        case_imports(case).select_related(
            "document", "uploaded_by", "selected_vehicle", "requested_by"
        ),
        pk=import_id,
    )
    context = case_context(case, request.user)
    trips_params = trip_intake_params(case, request.GET, encoded=True)
    origin = vehicle_import_origin(case, request.GET)
    trips_query = import_trips_return_query(trips_params) or origin
    focus_row = request.GET.get("source_row", "")
    focus_row = (
        int(focus_row) if focus_row.isdecimal() and len(focus_row) <= 9 else None
    )
    form = _review_form(request, case, batch, can_edit=context["can_edit"])
    status = 200
    error_message = ""
    if request.method == "POST":
        status = 400
        try:
            response = _submit_review(request, batch, form, trips_query, focus_row)
            if response is not None:
                return response
            if not form:
                error_message = (
                    "This import is not ready to confirm. Refresh its status."
                )
            elif batch.invalid_count:
                form.add_error(
                    None,
                    "Correct the invalid rows and upload a new CSV. "
                    "This source remains retained.",
                )
        except ValidationError as error:
            error_message = " ".join(error.messages)
            batch.refresh_from_db()
            if batch.status != "review":
                form = None
    back_url, back_label = _import_back(case, trips_params, origin)
    return render_live(
        request,
        "geo/import_review.html",
        {
            **context,
            "batch": batch,
            "form": form,
            "back_url": back_url,
            "back_label": back_label,
            "upload_url": reverse(
                "geo:vehicle_import_upload",
                args=(case.pk,),
                query={"from": "trips"} | trips_params
                if trips_params is not None
                else origin,
            ),
            **_review_rows(request, case, batch, focus_row),
            **(device_summary(case, batch, request.GET) if batch.completed_at else {}),
            "error_message": error_message,
            "processing_error": ERROR_MESSAGES.get(
                batch.error_code,
                "The import could not finish. Review the source and try again.",
            ),
            "progress": min(100, batch.processed_rows * 100 // batch.row_count)
            if batch.row_count and batch.phase != "publish"
            else None,
            "can_retry": context["can_edit"]
            and not batch.document.is_archived
            and batch.attempts < 3,
            "nav_section": "evidence",
        },
        status=status,
    )


@product_login_required
@require_http_methods(["GET", "POST"])
@transaction.atomic
def device_association(request, case_id, import_id, group, other_id):
    submitted = request.method == "POST"
    case = get_case(request.user, case_id, edit=submitted, lock=submitted)
    dispute = device_dispute(
        case, import_id, group, other_id, request.GET, request.user
    )
    context = case_context(case, request.user)
    query = request.GET.copy()
    query.pop("source_rows", None)
    query.pop("other_rows", None)
    query.pop("history", None)
    back_url = reverse(
        "geo:vehicle_import_review",
        args=(case.pk, import_id),
        query=query,
        fragment=f"dispute-{group}-{other_id}",
    )
    status = 200
    form = None
    if context["can_edit"] and not dispute["archived"]:
        form = DeviceAssociationForm(
            request.POST if submitted else None,
            initial={"revision": dispute["revision"]},
        )
    if submitted:
        if not form:
            status = 409
        elif not form.is_valid():
            status = 400
        elif form.cleaned_data["revision"] != dispute["revision"]:
            status = 409
            form.add_error(
                None,
                "This comparison changed. Check the current "
                "assignments and decision before saving again.",
            )
            form.data = form.data.copy()
            form.data["revision"] = dispute["revision"]
        else:
            review = dispute["review"]
            review.decision = form.cleaned_data["decision"]
            review.save()
            messages.success(request, "Device association review saved.")
            return redirect(
                reverse(
                    "geo:device_association",
                    args=(case.pk, import_id, group, other_id),
                    query=query,
                    fragment="decision",
                )
            )
    return render(
        request,
        "geo/device_association.html",
        context
        | dispute
        | {"form": form, "back_url": back_url, "nav_section": "evidence"},
        status=status,
    )
