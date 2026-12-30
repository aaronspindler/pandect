"""Read the case evidence collection, originals, and their saved findings."""

from urllib.parse import urlencode

from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import (
    require_safe,
)
from django.views.decorators.vary import vary_on_headers

from cases.permissions import case_context, get_case, get_case_for_verified_user
from config.access import product_login_required
from core.analysis.catalogue import cited_original_range
from core.analysis.errors import AnalysisError
from core.analysis.findings import evidence_findings_context
from core.evidence.citation_navigation import citation_navigation_context
from core.evidence.collection import collection_context, original_page
from core.evidence.form_registry import TYPE_FIELDS
from core.evidence.navigation import list_params, query_suffix, reader_location
from core.evidence.packet import available_originals, packet_sources
from core.evidence.queries import evidence_counts_by_type, get_evidence
from core.evidence.responses import (
    file_download,
)
from core.evidence.types import (
    CALL_KINDS,
    COMMUNICATION_KINDS,
    FILE_KINDS,
    KIND_ICONS,
    KIND_LABELS,
    LOCATION_KINDS,
    READER_TEMPLATES,
)
from core.important.navigation import return_params
from core.important.reader import reader_context as important_reader_context
from core.parsers import PREVIEW_BUSY_MESSAGE
from geo.models import VehicleLocationImport
from image.comparisons import saved_comparisons
from image.previews import image_preview
from image.reader import image_metadata_panel
from people.choices import record_labels
from people.models import Person
from socialmedia.captures import for_original
from ui.dialogs import render_record, wants_record
from ui.live import render_live


def _list_context(request, case, *, workspace_rows=True):
    context = collection_context(
        case, request.GET, actor=request.user, workspace_rows=workspace_rows
    )
    context["intake_query"] = list_params(request)
    context["filter_url"] = context["clear_filters_url"] = reverse(
        "core:evidence:list", args=[case.pk]
    )
    if workspace_rows:
        context["person_choices"] = record_labels(
            Person.objects.filter(case=case)
        ).items()
    return context


@product_login_required
@require_safe
def evidence_list(request, case_id):
    case = get_case(request.user, case_id)
    gallery = (
        request.GET.get("type") == "image" and request.GET.get("view") == "gallery"
    )
    context = case_context(case, request.user) | _list_context(
        request, case, workspace_rows=not gallery
    )
    context["nav_section"] = "images" if gallery else "evidence"
    if gallery:
        context["other_filters"] = context["state"] != "active" or bool(
            context["checksum"] or context["selected_person"]
        )
        return render_live(request, "image/gallery.html", context, collection=True)
    state = context["state"]
    counts = evidence_counts_by_type(
        case, archived=None if state == "all" else state == "archived"
    )
    context["evidence_summary_heading"] = {
        "active": "Active evidence by type",
        "archived": "Archived evidence by type",
        "all": "All evidence by type",
    }[state]
    context["record_total"] = sum(counts.values())
    context["type_total"] = sum(bool(count) for count in counts.values())
    context["evidence_summary"] = [
        {
            "label": label,
            "count": counts[kind],
            "icon": KIND_ICONS.get(kind),
        }
        for kind, label in KIND_LABELS.items()
    ]
    return render_live(
        request, "core/evidence/workspace.html", context, collection=True
    )


@product_login_required
@require_safe
@vary_on_headers("X-Pandect-Form")
def detail(request, case_id, kind, evidence_id):
    case = get_case(request.user, case_id)
    if "cited_version" in request.GET:
        if kind not in KIND_LABELS:
            raise Http404
        version = request.GET["cited_version"]
        refs = {f"{kind}:{evidence_id}": version}
        available = len(version) == 64 and available_originals(case, refs)
        case = get_case_for_verified_user(request.user.pk, case.pk)
        if not available or not packet_sources(case, refs, active_only=True):
            if origin := citation_navigation_context(request).get("citation_back_url"):
                return redirect(origin)
            return HttpResponse(
                "This cited version is unavailable. Review the selected sources.",
                status=409,
                content_type="text/plain",
            )
    item = get_evidence(
        case,
        kind,
        evidence_id,
        identity_only=request.headers.get("X-Pandect-Live") in {"1", "collection"},
    )
    locate = request.GET.get("locate")
    if locate in {"1", "list"}:
        route, args = "core:evidence:list", [case.pk]
        params = {}
        if locate == "1":
            route, args = "core:evidence:detail", [case.pk, kind, item.pk]
            params = reader_location(request, kind)
            for key in list_params(request):
                del params[key]
            params.update(return_params(request.GET))
        if item.is_archived:
            params["state"] = "archived"
        params["page"] = original_page(case, kind, item)
        return redirect(
            reverse(
                route,
                args=args,
                query=params,
                fragment=f"workspace-row-{item.pk}",
            )
        )
    return render_detail(request, case, kind, item)


def render_detail(request, case, kind, item, *, analysis_form=None, status=200):
    """Render the complete reader for an already-authorized case and original."""
    context = case_context(case, request.user) | {"item": item, "kind": kind}
    images_workspace = (
        kind == "image"
        and request.GET.get("type") == "image"
        and request.GET.get("view") == "gallery"
    )
    mode = (
        request.headers.get("X-Pandect-Live")
        if request.method in {"GET", "HEAD"}
        else None
    )
    record_only = wants_record(request) and mode is None
    if mode != "1" and not record_only:
        context.update(_list_context(request, case))
        reader_params = reader_location(request, kind)
        # Filtering and paging change the adjacent list, never the open original.
        # Keep these coordinates off links to other originals.
        coordinates = {
            key: value
            for key, value in reader_params.items()
            if key not in context["intake_query"]
        } | return_params(request.GET)
        context["filter_query"] = coordinates
        fragment = (
            "cited-passage"
            if {"passage", "cited_finding", "travel_field"} & coordinates.keys()
            else None
        )
        context["filter_url"] = reverse(
            "core:evidence:detail",
            args=[case.pk, kind, item.pk],
            fragment=fragment,
        )
        context["clear_filters_url"] = reverse(
            "core:evidence:detail",
            args=[case.pk, kind, item.pk],
            query=coordinates,
            fragment=fragment,
        )
        if not any(
            row["kind"] == kind and row["id"] == item.pk for row in context["rows"]
        ):
            context["locate_url"] = reverse(
                "core:evidence:detail",
                args=[case.pk, kind, item.pk],
                query=coordinates | {"locate": "1"},
            )
        if coordinates:
            for name in context["pagination"]:
                context["pagination"][name] += "&" + urlencode(coordinates)
    if mode == "collection":
        return render_live(
            request, "core/evidence/workspace.html", context, collection=True
        )
    if not record_only:
        context.update(
            evidence_findings_context(case, kind, item, request.GET, form=analysis_form)
        )
    if mode == "1":
        context["list_suffix"] = query_suffix(request)
        return render_live(request, "core/evidence/workspace.html", context)
    technical = [
        (item._meta.get_field(name).verbose_name.capitalize(), getattr(item, name))
        for name in TYPE_FIELDS[kind]
        if getattr(item, name) not in (None, "")
    ]
    is_voice_note = kind == "text-message" and item.voice_note_id is not None
    context.update(
        {
            "kind_label": "Voice note" if is_voice_note else KIND_LABELS[kind],
            "reader_template": READER_TEMPLATES[kind],
            "technical_details": technical,
            "nav_section": "images" if images_workspace else "evidence",
            "images_workspace": images_workspace,
            "is_location": kind in LOCATION_KINDS,
            "is_communication": kind in COMMUNICATION_KINDS,
            "is_call": kind in CALL_KINDS,
            "can_delete_evidence": request.user.is_superuser,
            "info_open": request.GET.get("info") == "1"
            or request.GET.get("section") == "details"
            or any(
                key in request.GET
                for key in (
                    "thread_page",
                    "reply_page",
                    "source_context",
                    "source_page",
                )
            ),
        }
    )
    if kind == "image" and (
        request.GET.get("message_region") or request.GET.get("message_time_region")
    ):
        from phone.screenshot_presentation import screenshot_region

        source_region = request.GET.get("message_region")
        context["marked_message_preview"] = screenshot_region(
            case,
            item,
            message_id=source_region,
            time_id=request.GET.get("message_time_region"),
        )
        context["marked_message_description"] = (
            "Message region" if source_region else "Sent time region"
        )
    if record_only:
        if kind == "text-message":
            from phone.presentation import message_evidence_label

            context["display_title"] = message_evidence_label(case, item)
        return render_record(request, "core/evidence/workspace.html", context)
    if kind == "image" and not context.get("marked_message_preview"):
        context["image_metadata"] = image_metadata_panel(item)
        context.update(saved_comparisons(case, item, request.GET))
    context["edit_suffix"] = "?" + reader_params.urlencode() if reader_params else ""
    reader_fragment = "evidence-reader"
    if {"passage", "cited_finding", "travel_field"} & reader_params.keys():
        reader_fragment = "cited-passage"
    elif kind in CALL_KINDS:
        if attachment_id := reader_params.get("audio_attachment"):
            reader_fragment = f"attachment-{attachment_id}"
        elif "attachment_page" in reader_params:
            reader_fragment = "call-content-heading"
    if reader_params.keys() & {"document_page", "calendar_from", "warc_record"}:
        reader_fragment = "document-preview"
    if "reference_line" in reader_params:
        reader_fragment = "reference-line"
    if context["info_open"]:
        reader_params["info"] = "1"
    context.update(citation_navigation_context(request))
    source_url = context.get("citation_reader_url")
    if (
        reader_params.keys()
        & {
            "document_page",
            "calendar_from",
            "reference_line",
            "warc_record",
            "source_context",
            "source_page",
            "message_source_page",
        }
        or (
            kind in CALL_KINDS
            and reader_params.keys() & {"audio_attachment", "attachment_page"}
        )
        or (
            kind == "audio"
            and reader_params.keys() & {"audio_transcript", "audio_interval"}
        )
    ):
        # Keep the referring screen but reopen the current page or attachment.
        source_url = None
    context.update(
        important_reader_context(
            request,
            case,
            evidence_kind=kind,
            evidence_id=item.pk,
            source_url=source_url
            or reverse(
                "core:evidence:detail",
                args=[case.pk, kind, item.pk],
                query=reader_params,
                fragment=reader_fragment,
            ),
        )
    )
    context["public_capture"] = for_original(case, kind, item)
    if kind in FILE_KINDS:
        from phone.message_images import message_attachment_sources

        context["attachment_message_sources"] = message_attachment_sources(
            case, kind, item, request.GET.get("message_source_page")
        )
    if kind == "document":
        from phone.instagram_navigation import instagram_document_source

        context["instagram_document_source"] = instagram_document_source(case, item.pk)
    if kind == "audio":
        from phone.message_images import voice_note_source

        context["voice_note_source"] = voice_note_source(case, item)
    if kind in COMMUNICATION_KINDS:
        from phone.conversations import conversation_list_page
        from phone.presentation import reader_context

        context.update(
            reader_context(
                case,
                kind,
                item,
                conversation_list_page=conversation_list_page(
                    request.GET.get("conversation_list_page")
                ),
                native_thread_page=request.GET.get("thread_page"),
                native_reply_page=request.GET.get("reply_page"),
                source_context_id=request.GET.get("source_context"),
                source_page=request.GET.get("source_page"),
                attachment_id=request.GET.get("audio_attachment"),
                attachment_page=request.GET.get("attachment_page"),
                citation_url=context.get("citation_reader_url"),
            )
        )
    context["passage"] = reader_params.get("passage")
    if finding_id := reader_params.get("cited_finding"):
        attachments = (
            context.get("attachments")
            if context.get("selected_call_attachment")
            else None
        )
        offsets = cited_original_range(
            case,
            kind,
            item,
            finding_id,
            attachment=attachments[0] if attachments else None,
        )
        if offsets:
            context["passage"] = f"{offsets[0]}-{offsets[1]}"
        else:
            context["passage_unavailable"] = True
    if kind == "document":
        from phone.models import CallHistoryImport

        context["vehicle_import"] = VehicleLocationImport.objects.filter(
            case=case, document=item
        ).first()
        filename = item.original_filename.lower()
        context["call_history_csv"] = filename.endswith(".csv")
        context["message_html"] = filename.endswith((".html", ".htm"))
        if context["call_history_csv"]:
            from document.models import TravelManifest

            context["has_travel_manifest"] = TravelManifest.objects.filter(
                case=case, document=item, source_sha256=item.sha256
            ).exists()
            context["call_history_import"] = (
                CallHistoryImport.objects.filter(
                    case=case,
                    document=item,
                    source__case=case,
                    source_sha256=item.sha256,
                )
                .order_by("-created_at", "-pk")
                .first()
            )
    elif kind == "vehicle-location":
        from geo.models import active_mitrail_gps_links
        from geo.trip_processing import observation_trip_url

        context["observation_trip_url"] = observation_trip_url(case, item)
        if item.import_batch_id and item.latitude is None and not item.is_archived:
            context["mitrail_gps_link"] = (
                active_mitrail_gps_links(case).filter(observation=item).first()
            )
    if "comparison_page" in context:
        current = get_case_for_verified_user(request.user.pk, case.pk)
        context.update(case_context(current, request.user))
    return render_live(request, "core/evidence/workspace.html", context, status=status)


@product_login_required
@require_safe
def preview(request, case_id, kind, evidence_id):
    case = get_case(request.user, case_id)
    if kind != "image":
        raise Http404
    item = get_evidence(case, kind, evidence_id)
    try:
        content = image_preview(
            item,
            actor_id=request.user.pk,
            thumbnail=request.GET.get("size") == "thumbnail",
        )
    except (AnalysisError, OSError, ValueError) as error:
        busy = getattr(error, "code", None) == "preview_busy"
        response = HttpResponse(
            PREVIEW_BUSY_MESSAGE
            if busy
            else "Image preview unavailable. Download the original to inspect it.",
            status=503 if busy else 422,
            content_type="text/plain",
        )
    else:
        get_case_for_verified_user(request.user.pk, case.pk)
        response = HttpResponse(content, content_type="image/jpeg")
        response["Content-Disposition"] = f'inline; filename="preview-{item.pk}.jpg"'
    response["X-Content-Type-Options"] = "nosniff"
    return response


@product_login_required
@require_safe
def download(request, case_id, kind, evidence_id):
    case = get_case(request.user, case_id)
    item = get_evidence(case, kind, evidence_id)
    # Linux WebKit can render typed attachments inline; use a download MIME type.
    if kind == "text":
        response = HttpResponse(
            item.body.encode("utf-8"), content_type="application/octet-stream"
        )
        response["Content-Disposition"] = (
            f'attachment; filename="evidence-{item.pk}.txt"'
        )
    elif kind in (*LOCATION_KINDS, *COMMUNICATION_KINDS):
        response = HttpResponse(
            item.original_bytes(), content_type="application/octet-stream"
        )
        response["Content-Disposition"] = (
            f'attachment; filename="evidence-{item.pk}.json"'
        )
    else:
        response = file_download(request, case, kind, item)
    response["X-Content-Type-Options"] = "nosniff"
    return response
