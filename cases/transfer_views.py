"""Owner-facing case export and importer-facing case intake."""

from datetime import timedelta
from urllib.parse import urlencode

from django.apps import apps
from django.contrib import messages
from django.core import signing
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import (
    require_http_methods,
    require_POST,
    require_safe,
)

from config.access import product_login_required
from core.evidence.uploads import transfer_chunk_headers, transfer_chunk_limit
from ui.live import render_live

from . import transfer
from .permissions import case_context, get_case
from .responses import render_case
from .transfer_forms import (
    AcknowledgeExportForm,
    ConfirmImportForm,
    PrepareExportForm,
    UnlockPackageForm,
    UploadPackageForm,
)
from .transfer_models import CaseTransfer
from .views import _case_list_query

INVENTORY_SALT = "pandect.case-transfer.export-inventory"
INVENTORY_LABELS = {
    "active_evidence": "Active evidence",
    "archived_evidence": "Archived evidence",
    "people": "People",
    "vehicles": "Vehicles",
    "findings": "Findings",
    "notes": "Notes",
    "chats": "Evidence Chat threads",
    "records": "Total records",
    "files": "Files",
    "phone.messageimportfile": "Files used only by unfinished message imports",
    "phone.instagramstagedfile": "Files staged for Instagram reviews",
}
SUMMARY_ORDER = (
    "active_evidence",
    "archived_evidence",
    "people",
    "vehicles",
    "findings",
    "notes",
    "chats",
    "files",
    "records",
)
IMPORT_TITLES = {
    "awaiting_upload": "Upload case package",
    "awaiting_code": "Unlock package",
    "ready": "Review import",
    "complete": "Case imported",
}


def _require_enabled():
    if not transfer.enabled():
        raise Http404("Case transfer is unavailable.")


def _url(request, name, **kwargs):
    return reverse(f"cases:{name}", kwargs=kwargs, query=_case_list_query(request))


def _status_url(request, job):
    return _url(request, "transfer_status", job_id=job.pk)


def _import_context(request):
    return {
        "back_url": _url(request, "case_list"),
        "receiving_host": request.get_host(),
        "max_package_bytes": transfer.upload_limit(),
    }


def _inventory_rows(inventory):
    def label_for(key):
        if label := INVENTORY_LABELS.get(key):
            return label
        try:
            name = apps.get_model(key)._meta.verbose_name_plural
        except LookupError, ValueError:
            return key
        return str(name).capitalize()

    summary = inventory.get("summary", {})
    return {
        "summary": [
            (label_for(key), summary[key])
            for key in dict.fromkeys((*SUMMARY_ORDER, *summary))
            if key in summary
            and (summary[key] or key in {"active_evidence", "archived_evidence"})
        ],
        "omissions": [
            (label_for(key), count)
            for key, count in inventory.get("omissions", {}).items()
            if count
        ],
    }


@product_login_required
@require_http_methods(["GET", "POST"])
@sensitive_variables("recovery_code")
def start_export(request, case_id):
    _require_enabled()
    case = get_case(request.user, case_id, owner=True)
    inventory = transfer.export_preview(case)
    omissions = inventory["omissions"]
    comparison = {"case_id": str(case.pk), "omissions": omissions}
    inventory_token = signing.dumps(comparison, salt=INVENTORY_SALT)
    form = PrepareExportForm(
        request.POST if request.method == "POST" else None,
        needs_acknowledgment=any(omissions.values()),
        initial={"inventory": inventory_token},
    )
    response_status = 200
    if request.method == "POST":
        if form.is_valid():
            try:
                reviewed = signing.loads(
                    form.cleaned_data["inventory"],
                    salt=INVENTORY_SALT,
                    max_age=timedelta(minutes=30),
                )
            except signing.BadSignature:
                reviewed = None
            if reviewed != comparison:
                form.add_error(
                    None,
                    "The export inventory changed. Review the current counts.",
                )
                form.data = form.data.copy()
                form.data["inventory"] = inventory_token
                response_status = 409
            else:
                try:
                    job, recovery_code = transfer.start_export(
                        request.user, case, omissions
                    )
                except transfer.TransferError as error:
                    form.add_error(None, str(error))
                    response_status = 409
                else:
                    return render_case(
                        request,
                        "cases/transfer_recovery.html",
                        case,
                        recovery_code=recovery_code,
                        status_url=_status_url(request, job),
                    )
        else:
            response_status = 400
    return render_case(
        request,
        "cases/transfer_export.html",
        case,
        form=form,
        inventory=_inventory_rows(inventory),
        has_omissions=any(omissions.values()),
        recent_jobs=transfer.recent_jobs(request.user, "export", case=case),
        transfer_query=urlencode(_case_list_query(request)),
        status=response_status,
    )


@product_login_required
@require_http_methods(["GET", "POST"])
def start_import(request):
    _require_enabled()
    context = _import_context(request)
    response_status = 200
    if request.method == "POST":
        try:
            job = transfer.start_import(request.user)
        except transfer.TransferError as error:
            context["transfer_error"] = str(error)
            response_status = 409
        else:
            return redirect(_status_url(request, job))
    return render(
        request,
        "cases/transfer_import.html",
        context
        | {
            "recent_jobs": transfer.recent_jobs(request.user, "import"),
            "transfer_query": urlencode(_case_list_query(request)),
        },
        status=response_status,
    )


def _render_status(request, job, *, response_status=200, **extra):
    expired = job.expires_at <= timezone.now() and job.status not in {
        "cancelled",
        "complete",
    }
    context = {
        "job": job,
        "stage_title": (
            "Case export"
            if job.direction == "export"
            else IMPORT_TITLES.get(job.status, "Case import")
        ),
        "manifest": job.manifest,
        "inventory": _inventory_rows(job.manifest),
        "snapshot_date": parse_datetime(job.manifest.get("snapshot_at", "")),
        "expired": expired,
        "pending": not expired and job.status in {"queued", "running", "publishing"},
        "can_retry": not expired
        and job.generation is not None
        and job.status in {"running", "publishing"},
        "status_url": _status_url(request, job),
        "cancel_url": _url(request, "transfer_cancel", job_id=job.pk),
        "retry_url": _url(request, "transfer_retry", job_id=job.pk),
        "back_url": _url(request, "transfer_import"),
        **extra,
    }
    if job.direction == "export":
        case = get_case(request.user, job.case_id, owner=True)
        context.update(
            case_context(case, request.user),
            back_url=_url(request, "transfer_export", case_id=case.pk),
            acknowledge_url=_url(request, "transfer_acknowledge", job_id=job.pk),
        )
        if job.status == "ready" and job.omissions_changed:
            context.setdefault(
                "form", AcknowledgeExportForm(initial={"digest": job.digest})
            )
    else:
        package_limit = (
            transfer.upload_attempt_limit(job)
            if job.status == CaseTransfer.Status.AWAITING_UPLOAD
            else transfer.upload_limit()
        )
        context.update(
            receiving_host=request.get_host(),
            max_package_bytes=package_limit,
            upload_url=_url(request, "transfer_upload", job_id=job.pk),
            upload_chunk_url=_url(request, "transfer_upload_chunk", job_id=job.pk),
            max_upload_chunk_bytes=min(transfer_chunk_limit(), package_limit),
            unlock_url=_url(request, "transfer_unlock", job_id=job.pk),
            confirm_url=_url(request, "transfer_confirm", job_id=job.pk),
        )
        if "form" not in context:
            if job.status == "awaiting_upload":
                context["form"] = UploadPackageForm()
            elif job.status == "awaiting_code":
                context["form"] = UnlockPackageForm()
            elif job.status == "ready":
                context["form"] = ConfirmImportForm(
                    initial={"digest": job.digest, "name": job.manifest["name"]}
                )
    return render_live(
        request, "cases/transfer_status.html", context, status=response_status
    )


@product_login_required
@require_safe
def status(request, job_id):
    _require_enabled()
    return _render_status(request, transfer.get_job(request.user, job_id))


@product_login_required
@require_POST
def upload(request, job_id):
    _require_enabled()
    job = transfer.get_job(request.user, job_id, direction="import")
    claim = getattr(request, "transfer_upload_claim", None)
    if not claim or claim[0] != job.pk:
        raise Http404("Upload attempt unavailable.")
    if getattr(request, "evidence_upload_too_large", False):
        return _render_status(
            request,
            job,
            response_status=413,
            transfer_error="The file exceeds the receiving installation limit.",
        )
    form = UploadPackageForm(request.POST, request.FILES)
    if not form.is_valid():
        return _render_status(request, job, response_status=400, form=form)
    try:
        transfer.accept_upload(
            request.user,
            job.pk,
            form.cleaned_data["package"],
            claim[1],
        )
    except transfer.TransferError as error:
        form.add_error("package", str(error))
        return _render_status(request, job, response_status=409, form=form)
    return redirect(_status_url(request, job))


def _upload_progress(request, job):
    complete = job.status != CaseTransfer.Status.AWAITING_UPLOAD
    return JsonResponse(
        {
            "received": job.bytes,
            "complete": complete,
            "next": _status_url(request, job) if complete else None,
        }
    )


def _upload_chunk_error(code, status=409):
    message = transfer.TransferError.messages[code]
    return JsonResponse({"code": code, "message": message}, status=status)


@product_login_required
@require_http_methods(["GET", "POST"])
def upload_chunk(request, job_id):
    _require_enabled()
    if request.method == "GET":
        job = transfer.get_job(request.user, job_id, direction="import")
        try:
            upload_id, _offset, total = transfer_chunk_headers(request)
        except ValueError:
            return JsonResponse(
                {
                    "code": "invalid_upload",
                    "message": "Invalid package upload details.",
                },
                status=400,
            )
        error = None
        limit = (
            transfer.upload_attempt_limit(job)
            if job.status == CaseTransfer.Status.AWAITING_UPLOAD
            else transfer.upload_limit()
        )
        if not 1 <= total <= limit:
            error = "limit"
        elif job.expires_at <= timezone.now():
            error = "expired"
        elif job.status in {
            CaseTransfer.Status.FAILED,
            CaseTransfer.Status.CANCELLED,
        } or (
            job.input_generation is not None
            and (
                job.input_generation != upload_id or job.expected_upload_bytes != total
            )
        ):
            error = "state"
        if error is not None:
            return _upload_chunk_error(error)
        return _upload_progress(request, job)

    claim = getattr(request, "transfer_upload_claim", None)
    chunk = getattr(request, "transfer_chunk", None)
    if not claim or claim[0] != job_id or chunk is None:
        raise Http404("Upload attempt unavailable.")
    form = UploadPackageForm(request.POST, request.FILES)
    if getattr(request, "evidence_upload_too_large", False):
        return _upload_chunk_error("limit", status=413)
    if not form.is_valid():
        return JsonResponse(
            {"code": "package_required", "message": "The package chunk is missing."},
            status=400,
        )
    upload_id, offset, total = chunk
    try:
        job = transfer.accept_upload_chunk(
            request.user,
            job_id,
            form.cleaned_data["package"],
            claim[1],
            upload_id=upload_id,
            offset=offset,
            total=total,
        )
    except transfer.TransferError as error:
        return _upload_chunk_error(error.code)
    return _upload_progress(request, job)


@product_login_required
@require_POST
@sensitive_post_parameters("recovery_code")
@sensitive_variables("form")
def unlock(request, job_id):
    _require_enabled()
    job = transfer.get_job(request.user, job_id, direction="import")
    form = UnlockPackageForm(request.POST)
    if not form.is_valid():
        return _render_status(request, job, response_status=400, form=form)
    try:
        transfer.unlock(request.user, job.pk, form.cleaned_data["recovery_code"])
    except transfer.TransferError as error:
        form.add_error("recovery_code", str(error))
        return _render_status(request, job, response_status=409, form=form)
    return redirect(_status_url(request, job))


@product_login_required
@require_POST
def confirm(request, job_id):
    _require_enabled()
    job = transfer.get_job(request.user, job_id, direction="import")
    form = ConfirmImportForm(request.POST)
    if not form.is_valid():
        return _render_status(request, job, response_status=400, form=form)
    try:
        transfer.confirm_import(
            request.user,
            job.pk,
            form.cleaned_data["digest"],
            form.cleaned_data["name"],
        )
    except transfer.TransferError as error:
        return _render_status(
            request, job, response_status=409, transfer_error=str(error)
        )
    return redirect(_status_url(request, job))


@product_login_required
@require_POST
def acknowledge(request, job_id):
    _require_enabled()
    job = transfer.get_job(request.user, job_id, direction="export")
    form = AcknowledgeExportForm(request.POST)
    if not form.is_valid():
        return _render_status(request, job, response_status=400, form=form)
    try:
        transfer.acknowledge_export(request.user, job.pk, form.cleaned_data["digest"])
    except transfer.TransferError as error:
        return _render_status(
            request, job, response_status=409, transfer_error=str(error)
        )
    return redirect(_status_url(request, job))


@product_login_required
@require_POST
def cancel(request, job_id):
    _require_enabled()
    job = transfer.get_job(request.user, job_id)
    try:
        transfer.cancel(request.user, job.pk)
    except transfer.TransferError as error:
        return _render_status(
            request, job, response_status=409, transfer_error=str(error)
        )
    if job.direction == "export":
        messages.success(request, "Case export cancelled.")
        return redirect(_url(request, "transfer_export", case_id=job.case_id))
    messages.success(request, "Case import cancelled.")
    return redirect(_url(request, "transfer_import"))


@product_login_required
@require_POST
def retry(request, job_id):
    _require_enabled()
    job = transfer.get_job(request.user, job_id)
    try:
        transfer.retry_transfer(request.user, job.pk)
    except transfer.TransferError as error:
        return _render_status(
            request, job, response_status=409, transfer_error=str(error)
        )
    return redirect(_status_url(request, job))


@product_login_required
@require_safe
def download(request, job_id):
    _require_enabled()
    job = transfer.get_job(request.user, job_id, direction="export")
    try:
        package = transfer.download(request.user, job.pk)
    except transfer.TransferError as error:
        return _render_status(
            request, job, response_status=409, transfer_error=str(error)
        )
    return FileResponse(
        package,
        as_attachment=True,
        filename=f"case-{job.case_id}.pandect",
        content_type="application/octet-stream",
    )


@product_login_required
@require_safe
def receipt(request, case_id):
    _require_enabled()
    case = get_case(request.user, case_id, owner=True)
    item = transfer.receipt_for_case(request.user, case)
    if item is None:
        raise Http404("Import receipt unavailable.")
    return render_case(
        request,
        "cases/transfer_receipt.html",
        case,
        receipt=item,
        inventory=_inventory_rows(item.manifest),
    )
