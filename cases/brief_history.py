"""Reopen an issued selection. Later reviews and processing are opt-in."""

from datetime import UTC
from hashlib import sha256

from django.db import transaction
from django.db.models import F
from django.db.models.functions import JSONObject, Length
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from config.access import product_login_required
from core.analysis.navigation import run_url
from core.analysis.published import successful_results
from core.analysis.sources import source_id
from core.evidence.citation_navigation import citation_link
from core.evidence.packet import MAX_EXHIBITS, _source_ref, source_version
from core.evidence.queries import active_at_cutoff, scoped_evidence, text_sha256
from core.evidence.quotation import MAX_TEXT
from core.evidence.types import FILE_KINDS

from .briefs import (
    BriefExhibitForm,
    _brief_sources,
    _checked_quote,
    _disclosed_exhibit,
    _revisions,
    _selection,
    _signature,
)
from .permissions import case_role, get_case, get_case_for_verified_user


def _stamp(instant):
    return instant.astimezone(UTC).strftime("%d %b %Y, %H:%M:%S.%f UTC")


def _citation_slots(revision, now, *, after=None):
    rows = revision.exhibits
    if (
        not isinstance(rows, list)
        or not 1 <= len(rows) <= MAX_EXHIBITS
        or not revision.case.created_at
        <= revision.created_at
        <= revision.reviewed_at
        <= now
        or (after and revision.created_at <= after)
    ):
        return {}
    selection = {}
    for slot, item in enumerate(rows, 1):
        if BriefExhibitForm.valid_snapshot(item):
            try:
                kind, pk = _source_ref(item["ref"])
            except ValueError:
                pass
            else:
                if item["ref"] == f"{kind}:{pk}" and item["ref"] not in selection:
                    selection[item["ref"]] = (slot, item)
                    continue
        # Preserve position, never treat an absent version as a wildcard.
        selection[revision.pk, slot] = (slot, None)
    return selection


def _original(case, source, through):
    """Recheck availability after file verification and verify stored record bytes."""
    kind, pk = _source_ref(source["ref"])
    rows = (
        active_at_cutoff(scoped_evidence(case, kind), kind, through)
        .filter(
            pk=pk,
            created_at__gte=case.created_at,
            edited_at__gte=F("created_at"),
            edited_at__lte=through,
        )
        .exclude(archive_changed_at__lt=F("created_at"))
    )
    if kind in FILE_KINDS:
        rows = rows.filter(file=source["file_key"], byte_size=source["byte_size"])
    elif kind == "text":
        rows = rows.defer("body").filter(sha256=text_sha256("body"))
    elif kind == "text-message":
        rows = rows.alias(size=Length("body")).filter(size__lte=MAX_TEXT)
    row = rows.first()
    if not row or source_version(row) != source["version"]:
        return None
    if (
        kind not in (*FILE_KINDS, "text")
        and sha256(row.original_bytes()).hexdigest() != row.sha256
    ):
        return None
    return row


def _extraction(case, source, added, through, cutoff, link, anchor):
    """Only a direct, single-document publication. Never pull in another input."""
    kind, pk = _source_ref(source["ref"])
    ref = {"kind": kind, "evidence_id": str(pk), "sha256": source["checksum"]}
    result = (
        successful_results(case)
        .filter(
            run__status__in=("complete", "partial"),
            run__operation="native_text",
            run__external_processing=False,
            run__inputs__0__contains=ref
            | {"id": source_id(ref), "result_id": None, "attachment_id": None},
            run__inputs__1__isnull=True,
            provenance__source_inputs=F("run__inputs"),
            provenance__contains=JSONObject(
                operation="run__operation",
                method_version="run__method_version",
                external_processing="run__external_processing",
            ),
            run__created_at__gte=added,
            run__started_at__gte=F("run__created_at"),
            run__started_at__lte=F("created_at"),
            run__finished_at__gte=F("created_at"),
            run__finished_at__lte=through,
        )
        .exclude(run__method_version="")
        .order_by("run__finished_at", "pk")
        .values("run_id", "run__finished_at", "run__status", "run__method_version")
        .first()
    )
    if result:
        finished = result["run__finished_at"]
        token = f"run-{result['run_id']}"
        return {
            "time": _stamp(finished),
            "late": finished > cutoff,
            "status": result["run__status"],
            "method": result["run__method_version"],
            "url": link(run_url(case.pk, result["run_id"]), token, anchor),
        }
    return None


def _reconstruct(case, revision, selection, sources, link):
    exhibits = {}
    for ref, (slot, item) in selection.items():
        entry = exhibits[ref] = {"slot": slot, "number": revision.number}
        source = sources.get(ref)
        if not source:
            continue
        row = _original(case, source, revision.created_at)
        if not row or item["version"] != source["version"]:
            continue
        url = source["url"]
        if item["wording"] != "paraphrase":
            quote = _checked_quote(case, source, item, through=revision.created_at)
            if not quote:
                entry["attribution_gap"] = True
                continue
            url = quote["url"]
        token = _signature(
            "history", str(revision.pk), slot, item["version"], item["context_hash"]
        )
        anchor = f"exhibit-{revision.number}-{slot}"
        entry.update(
            anchor=anchor,
            exhibit=_disclosed_exhibit(item, source),
            added_at=row.created_at,
            added=_stamp(row.created_at),
            context_hash=item["context_hash"],
            version=item["version"],
            label=source["label"],
            key=source["short_id"],
            url=link(url, token, anchor),
        )
    return {
        "revision": revision,
        "time": _stamp(revision.reviewed_at),
        "ordered": bool(selection) and all(item for _, item in selection.values()),
        "complete": bool(exhibits) and all("exhibit" in e for e in exhibits.values()),
        "exhibits": exhibits,
    }


def _change(first, latest, old, new):
    if (old and not old.get("exhibit")) or (new and not new.get("exhibit")):
        return "Incomplete source history"
    if not old:
        return "New citation" if first["ordered"] else "Earlier selection incomplete"
    if latest is not first and not new:
        return (
            "Omitted from the later review"
            if latest["ordered"]
            else "Later selection incomplete"
        )
    if new and any(
        old[key] != new[key] for key in ("exhibit", "version", "context_hash")
    ):
        return "Changed citation"
    return "Still supported by the same version"


def _current_link(case, source, link, anchor):
    token = _signature(
        "current", str(case.pk), source["ref"], source["version"], anchor
    )
    return link(source["url"], token, anchor)


def _selected_now(case, chosen, cited, sources, now, cutoff, link):
    """Keep any signed picker selection outside both immutable reviews."""
    for slot, (ref, version) in enumerate(chosen.items(), 1):
        source = sources.get(ref)
        if (
            not source
            or version != source["version"]
            or not (row := _original(case, source, now))
        ):
            yield None
            continue
        yield {
            "title": row.title,
            "url": _current_link(case, source, link, f"selected-{slot}"),
            "version": version,
            "referenced": ref in cited,
            "late": row.created_at > cutoff,
            "added": _stamp(row.created_at),
        }


def _compare(case, reviews, sources, now, link):
    first, latest = reviews[0], reviews[-1]
    cutoff = first["revision"].reviewed_at
    pairs = []
    for ref in dict.fromkeys([*first["exhibits"], *latest["exhibits"]]):
        old = first["exhibits"].get(ref)
        new = latest["exhibits"].get(ref) if latest is not first else None
        pair = {
            "change": _change(first, latest, old, new),
            "subject": (new or old).get("exhibit"),
            "entries": [old, new] if latest is not first else [old],
        }
        pairs.append(pair)
        anchor = f"change-{len(pairs)}"
        source = sources.get(ref)
        if not source:
            continue
        added = next(
            (
                entry["added_at"]
                for entry in pair["entries"]
                if entry and "added_at" in entry
            ),
            None,
        )
        if not added:
            # The current version can be inspected separately, never as a replacement.
            current = _original(case, source, now) if old else None
            if current and current.created_at <= cutoff:
                pair["current"] = _current_link(case, source, link, anchor)
                pair["current_version"] = source["version"]
            continue
        if not old and first["ordered"]:
            pair["arrival"] = (
                "Added after review" if added > cutoff else "Already in the case"
            )
        if ref.startswith("document:"):
            pair["document"] = True
            pair["extraction"] = _extraction(
                case, source, added, now, cutoff, link, anchor
            )
    return pairs


@product_login_required
@require_safe
@never_cache
def review(request, case_id, revision_id):
    compare = request.GET.getlist("compare") == ["now"]
    selecting = compare and bool(request.GET.get("selection"))
    case = get_case(request.user, case_id, edit=selecting)
    issued = _revisions(case).filter(reviewed_at__isnull=False)
    first = get_object_or_404(issued, pk=revision_id)
    now = timezone.now()
    selections = [(first, _citation_slots(first, now))]
    if compare:
        latest = issued.filter(brief_id=first.brief_id, number__gt=first.number).first()
        if latest:
            selections.append(
                (latest, _citation_slots(latest, now, after=first.reviewed_at))
            )
    refs = {
        ref: ("" if compare else item["version"])
        for _, selection in selections
        for ref, (_, item) in selection.items()
        if item
    }
    chosen = _selection(request, case) if selecting else {}
    if len(chosen) > MAX_EXHIBITS:
        raise Http404
    query = {"compare": "now"} if compare else {}
    if chosen:
        query["selection"] = request.GET["selection"]
    sources, problem = _brief_sources(
        case, chosen | refs, request.user, through=now if compare else first.created_at
    )
    # File I/O can wait on private storage. Reauthorize before using its result.
    with transaction.atomic():
        case = get_case_for_verified_user(
            request.user.pk, case_id, edit=selecting, lock=True
        )
        if issued.filter(pk__in=[r.pk for r, _ in selections]).count() != len(
            selections
        ):
            raise Http404
        origin = reverse(
            "cases:brief_history",
            args=[case.pk, first.pk],
            query=query,
        )
        links = {}

        def link(url, token, anchor):
            # Sign only destinations verified on the current request.
            links[token] = (url, anchor)
            return f"{origin}{'&' if query else '?'}open={token}"

        reviews = [
            _reconstruct(
                case, revision, selection, sources if not problem else {}, link
            )
            for revision, selection in selections
        ]
        pairs = (
            _compare(case, reviews, sources, now, link)
            if compare and not problem
            else [{"entries": [entry]} for entry in reviews[0]["exhibits"].values()]
        )
        selected = (
            list(
                _selected_now(case, chosen, refs, sources, now, first.reviewed_at, link)
            )
            if chosen and not problem
            else []
        )
        if "open" in request.GET and not problem:
            target = links.get(request.GET["open"])
            if not target:
                return redirect(origin)
            url, anchor = target
            return redirect(
                citation_link(url, f"{origin}#{anchor}", case.pk, "Back to review")
            )
        return render(
            request,
            "cases/brief_history.html",
            {
                "case": case,
                "case_role": case_role(case, request.user),
                "first": first,
                "compare": compare,
                "reviews": reviews,
                "pairs": pairs,
                "selected": selected,
                "problem": problem,
            },
            status=problem.status if problem else 200,
        )
