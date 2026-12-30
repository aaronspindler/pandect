"""Review, save, reopen and download a graph selection."""

from uuid import UUID

from django.core import signing
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.crypto import constant_time_compare
from django.views.decorators.http import require_http_methods

from cases.permissions import case_context, get_case, get_case_for_verified_user
from config.access import product_login_required
from core.analysis.errors import AnalysisError
from core.analysis.graph import MAX_CHOSEN
from core.analysis.graph_groups import bounded_graph
from core.analysis.graph_leads import graph_findings
from core.analysis.graph_manifest import (
    build_manifest,
    checked_findings,
    compare_manifests,
    digest,
    encode_manifest,
    selection_references,
)
from core.models import GraphRevision

TEMPLATE = "core/analysis/graph_handoff.html"


def _revision(case, value):
    try:
        return get_object_or_404(case.graph_revisions, pk=UUID(value))
    except ValueError:
        raise Http404 from None


def _download(manifest, kind):
    body = (
        encode_manifest(manifest)
        if kind == "json"
        else render_to_string(
            "core/analysis/graph_table.html",
            {"manifest": manifest, "offline": True, "records": manifest["links"]},
        )
    )
    name = f"graph-{manifest['selection']}-v{manifest['version']}.{kind}"
    return HttpResponse(
        body,
        content_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'unsafe-inline'; sandbox"
            ),
            "X-Content-Type-Options": "nosniff",
        },
    )


def _page(request, case):
    post = request.method == "POST"
    data = request.POST if post else request.GET
    action = data.get("action") if post else ""
    current = data.get("version")
    saving = action == "save"
    if post and (action not in ("save", "json", "html") or saving == bool(current)):
        raise Http404
    home = reverse("core:analysis:graph_handoff", args=[case.pk])

    def page(*, status=200, **extra):
        return render(
            request,
            TEMPLATE,
            case_context(case, request.user)
            | {"nav_section": "connections", "home": home, **extra},
            status=status,
        )

    if not current and not data.get("preview"):
        if post:
            raise Http404
        versions = (
            case.graph_revisions.select_related("saved_by")
            .order_by("-created_at", "pk")
            .defer("references")
        )
        return page(history=Paginator(versions, 20).get_page(data.get("page")))

    previous = None
    if current:
        revision = _revision(case, current)
        keys = set(revision.references)
        if value := data.get("against"):
            if (
                post
                or len(value) > 10
                or not value.isdecimal()
                or not 1 <= int(value) < revision.number
            ):
                raise Http404
            previous = get_object_or_404(
                case.graph_revisions, selection=revision.selection, number=int(value)
            )
            keys.update(previous.references)
    else:
        try:
            keys = {str(UUID(v)) for v in data.getlist("chosen")}
        except ValueError:
            raise Http404 from None
        if not 1 <= len(keys) <= MAX_CHOSEN:
            return page(problem=f"Choose one to {MAX_CHOSEN} findings.", status=400)
        if parent := data.get("revise"):
            previous = _revision(case, parent)
        revision = GraphRevision(
            case=case,
            saved_by=request.user,
            number=previous.number + 1 if previous else 1,
            accepted_only=data.get("accepted") == "1",
        )
        if previous:
            revision.selection = previous.selection
        elif post:
            try:
                revision.selection = UUID(data.get("selection", ""))
            except ValueError:
                raise Http404 from None

    available = checked_findings(case, request.user, keys, history=bool(current))
    # Storage stays outside the case lock. A query that waited for the lock
    # can return earlier joined rows. Reload the actor and activity afterwards.
    if post:
        get_case(request.user, case.pk, edit=saving, lock=True)
    initial = case.activity
    case = get_case_for_verified_user(request.user.pk, case.pk, edit=not current)
    if any(
        getattr(initial, k) != getattr(case.activity, k)
        for k in ("evidence", "findings", "images", "people", "vehicles")
    ):
        return page(
            problem="Sources changed. Review the selection again.",
            status=409,
        )
    if not current:
        revision.references = selection_references(available)
    manifest = build_manifest(case, revision, available)
    signature = signing.Signer(salt="graph-handoff.v1").signature(
        signing.JSONSerializer().dumps(
            [
                str(request.user.pk),
                str(revision.pk) if current else "new",
                digest(revision.references),
                digest(manifest),
            ]
        )
    )
    if post:
        if not manifest["links"] or not constant_time_compare(
            signature, data.get("signature", "")
        ):
            return page(
                problem="Preview changed or unavailable. Review again.",
                status=409,
            )
        if saving:
            # The case lock serializes concurrent saves of the reviewed version.
            if case.graph_revisions.filter(
                selection=revision.selection, number__gte=revision.number
            ).exists():
                return page(
                    problem="Review the newer version in Saved handoffs.",
                    status=409,
                )
            revision.save()
            return redirect(f"{home}?version={revision.pk}")
        return _download(manifest, action)

    fields = {
        "preview": "1",
        "chosen": sorted(
            key
            for key, ref in revision.references.items()
            if key in available and available[key]["digest"] == ref["digest"]
        ),
        "selection": str(revision.selection),
    }
    if revision.accepted_only:
        fields["accepted"] = "1"
    if not current and previous:
        fields["revise"] = str(previous.pk)
    changes = before = None
    if current and previous:
        before = build_manifest(case, previous, available)
        changes = compare_manifests(before, manifest, available)
    change_url = ""
    if (
        not current
        or not case.graph_revisions.filter(
            selection=revision.selection, number__gt=revision.number
        ).exists()
    ):
        query = {"view": "shared", "chosen": fields["chosen"]}
        if revision.accepted_only:
            query["accepted"] = "1"
        if current:
            query["chosen"] = list(
                graph_findings(case, show_leads=True)
                .filter(pk__in=fields["chosen"])
                .values_list("pk", flat=True)
            )
            query["revise"] = revision.pk
        elif previous:
            query["revise"] = previous.pk
        visible = graph_findings(case, show_leads=False).filter(pk__in=query["chosen"])
        if visible.count() != len(query["chosen"]):
            query["leads"] = "1"
        change_url = reverse("core:analysis:graph", args=[case.pk], query=query)
    return page(
        manifest=manifest,
        fields=fields,
        signature=signature,
        records=[
            edge | {"url": available[edge["finding"]]["url"]}
            for edge in manifest["links"]
        ],
        encoded=encode_manifest(manifest),
        version=revision if current else None,
        change_url=change_url,
        before=before,
        changes=changes,
    )


@product_login_required
@require_http_methods(["GET", "HEAD", "POST"])
def handoff(request, case_id):
    post = request.method == "POST"
    data = request.POST if post else request.GET
    editing = not data.get("version") and (post or bool(data.get("preview")))
    case = get_case(request.user, case_id, edit=editing)
    try:
        return bounded_graph(request, case, _page, error_template=TEMPLATE)
    except AnalysisError as error:
        if error.code not in ("handoff_limit", "preview_busy"):
            raise
        case = get_case_for_verified_user(request.user.pk, case_id, edit=editing)
        busy = error.code == "preview_busy"
        return render(
            request,
            TEMPLATE,
            case_context(case, request.user)
            | {
                "nav_section": "connections",
                "problem": "Source verification is busy. Try again shortly."
                if busy
                else "Choose fewer links or smaller files (100 links, 16 MiB).",
            },
            status=503 if busy else 422,
        )
