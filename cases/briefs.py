"""Private case briefs and explicit, version-checked packet disclosures."""

import re
from datetime import date
from time import monotonic
from typing import NamedTuple
from uuid import UUID, uuid4

from django import forms
from django.core import signing
from django.core.paginator import InvalidPage, Paginator
from django.db import transaction
from django.db.models import OuterRef, Subquery
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.template.defaultfilters import filesizeformat
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from config.access import product_login_required
from core.analysis.errors import AnalysisError
from core.evidence.citation_navigation import citation_link
from core.evidence.packet import (
    MAX_EXHIBITS,
    ROLES,
    ExhibitForm,
    packet_refs,
    packet_sources,
    signed_packet_refs,
)
from core.evidence.packet_output import (
    PacketExhibit,
    exhibit_schedule,
    packet_context,
    packet_response,
)
from core.evidence.quotation import WORDING, quotation_context
from core.evidence.types import KIND_LABELS
from core.parser_contract import MAX_BYTES
from core.parsers import PREVIEW_BUSY_MESSAGE, preview_slot
from core.storage import verify_file_contents

from .models import BriefRevision
from .permissions import case_context, get_case, get_case_for_verified_user

VERIFICATION_SECONDS = 5


class BriefForm(forms.ModelForm):
    class Meta:
        model = BriefRevision
        fields = ("title", "cutoff", "conclusion", "questions")
        labels = {
            "title": "Brief title",
            "cutoff": "Evidence cutoff",
            "conclusion": "Investigator interpretation",
            "questions": "Open questions",
        }
        help_texts = {
            "cutoff": "Check each exhibit against the last day of your review."
        }
        widgets = {
            "cutoff": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "conclusion": forms.Textarea(attrs={"rows": 5}),
            "questions": forms.Textarea(attrs={"rows": 3}),
        }


class BriefExhibitForm(ExhibitForm):
    number = None
    kind = forms.ChoiceField(label="Role in the brief", choices=ROLES)
    excerpt = forms.CharField(
        label="Source wording for disclosure",
        max_length=6000,
        widget=forms.Textarea(attrs={"rows": 5}),
        help_text="Copy the passage, marking omissions and redactions.",
    )

    @classmethod
    def valid_snapshot(cls, row):
        if (
            type(row) is not dict
            or set(row) != set(cls.base_fields) | {"ref", "version", "context_hash"}
            or type(row["include_checksum"]) is not bool
            or any(
                type(v) is not str for k, v in row.items() if k != "include_checksum"
            )
            or not re.fullmatch("[0-9a-f]{64}", row["version"])
        ):
            return False
        form = cls(row, source={"ref": row["ref"], "checksum": True})
        digest = row["context_hash"]
        if (
            not form.is_valid()
            or (bool(digest) != (row["wording"] != "paraphrase"))
            or (digest and not re.fullmatch("[0-9a-f]{64}", digest))
            or form.snapshot(row["ref"], row["version"], digest) != row
        ):
            return False
        return True

    def snapshot(self, ref, version, context_hash=""):
        fields = self.cleaned_data
        day = fields.get("date")
        return fields | {
            "ref": ref,
            "version": version,
            "date": day.isoformat() if day else "",
            "quote_start": str(fields.get("quote_start") or ""),
            "context_hash": context_hash,
            "include_checksum": fields.get("include_checksum", False),
        }


def _selection(request, case):
    token = request.GET.get("selection", "")
    try:
        return packet_refs(token, case, request.user)
    except signing.BadSignature:
        raise Http404 from None


class VerificationProblem(NamedTuple):
    message: str
    status: int


def _brief_sources(case, refs, actor, *, removed=(), through=None):
    """Check the entire brief against one interactive read budget."""
    files = {}
    selected = packet_sources(
        case, refs, active_only=True, file_rows=files, through=through
    )
    sources = {source["ref"]: source for source in selected}
    for ref, row in files.items():
        sources[ref]["byte_size"] = row.byte_size
        if through:
            sources[ref]["file_key"] = row.file.name
    for ref in removed:
        files.pop(ref, None)
    if actor is None or not files:
        return sources, None
    if sum(row.byte_size for row in files.values()) > MAX_BYTES:
        return sources, VerificationProblem(
            f"Brief files exceed {filesizeformat(MAX_BYTES)} in total. "
            "Remove a file or split the brief.",
            422,
        )
    try:
        with preview_slot(actor.pk, case.pk):
            deadline = monotonic() + VERIFICATION_SECONDS
            for ref, row in files.items():
                try:
                    verify_file_contents(row, case.pk, deadline=deadline)
                except AnalysisError as error:
                    if error.code not in {"source_unavailable", "source_changed"}:
                        raise
                    del sources[ref]
    except AnalysisError as error:
        if error.code != "preview_busy":
            raise
        return sources, VerificationProblem(PREVIEW_BUSY_MESSAGE, 503)
    return sources, None


def _signature(*values):
    return signing.Signer(salt="cases.brief.v1").signature(
        signing.JSONSerializer().dumps(values)
    )


def _revisions(case):
    return case.brief_revisions.select_related(
        "author__historical_attribution", "reviewed_by__historical_attribution"
    ).order_by("-number")


@product_login_required
@require_safe
@never_cache
def index(request, case_id):
    selecting = "selection" in request.GET or "original" in request.GET
    case = get_case(request.user, case_id, edit=selecting)
    refs = _selection(request, case)
    if "original" in request.GET:
        kind = request.GET.get("kind")
        if kind not in KIND_LABELS:
            raise Http404
        try:
            original = UUID(request.GET["original"])
        except ValueError:
            raise Http404 from None
        refs = {f"{kind}:{original}": ""}
    sources = packet_sources(case, refs, active_only=True)
    if selecting and (not sources or len(sources) != len(refs)):
        raise Http404
    latest = (
        case.brief_revisions.order_by("brief_id", "-number")
        .distinct("brief_id")
        .values("pk")
    )
    rows = (
        _revisions(case)
        .filter(pk__in=latest)
        .defer("exhibits", "questions", "conclusion")
        .order_by("-created_at", "pk")
    )
    if sources:
        reviewed = case.brief_revisions.filter(
            brief_id=OuterRef("brief_id"), reviewed_at__isnull=False
        ).order_by("-number")
        rows = rows.annotate(last_review=Subquery(reviewed.values("pk")[:1]))
    return render(
        request,
        "cases/briefs.html",
        case_context(case, request.user)
        | {
            "sources": sources,
            "selection": signed_packet_refs(case, request.user, sources)
            if sources
            else "",
            "page": Paginator(rows, 20).get_page(request.GET.get("page")),
        },
    )


def _exhibit_rows(data, sources, refs, previous, removed):
    rows = []
    for slot, (ref, version) in enumerate(refs.items(), 1):
        saved = previous.get(ref, {})
        if saved.get("version") != version:
            saved = {}
        source = sources.get(ref)
        prefix = f"exhibit-{slot}"
        submitted = data is not None and any(
            f"{prefix}-{name}" in data for name in BriefExhibitForm.base_fields
        )
        form = (
            BriefExhibitForm(
                data,
                prefix=prefix,
                source=source,
                initial=saved or {"kind": "source"},
            )
            if source or submitted
            else None
        )
        rows.append(
            {
                "form": form,
                "source": source,
                "ref": ref,
                "prefix": prefix,
                "removed": ref in removed,
            }
        )
    return rows


@product_login_required
@require_http_methods(["GET", "POST"])
@never_cache
@transaction.atomic
def edit(request, case_id, revision_id=None):
    saving = request.method == "POST"
    case = get_case(request.user, case_id, edit=True, lock=saving)
    parent = (
        get_object_or_404(case.brief_revisions, pk=revision_id) if revision_id else None
    )
    return _editor(
        request,
        case,
        parent,
        _selection(request, case),
        data=request.POST if saving else None,
    )


def from_packet(request, case, title, ordered):
    """Carry only the reviewed form fields. Never put disclosure text in a URL."""
    sources = [source for _, source in ordered]
    selection = signed_packet_refs(case, request.user, sources)
    target = reverse("cases:brief_new", args=[case.pk], query={"selection": selection})
    initial = {
        source["ref"]: form.cleaned_data | {"version": source["version"]}
        for form, source in ordered
    }
    refs = {source["ref"]: source["version"] for source in sources}
    return _editor(
        request, case, None, refs, title=title, initial=initial, target=target
    )


def _editor(
    request, case, parent, selection, *, data=None, title="", initial=None, target=""
):
    saving = data is not None
    previous = (
        {item["ref"]: item for item in parent.exhibits} if parent else (initial or {})
    )
    refs = {ref: item["version"] for ref, item in previous.items()} | selection
    if not refs or len(refs) > MAX_EXHIBITS:
        return HttpResponseBadRequest(
            f"Choose between 1 and {MAX_EXHIBITS} distinct originals."
        )
    form = BriefForm(
        data,
        initial={name: getattr(parent, name) for name in BriefForm.base_fields}
        if parent
        else {"title": title},
    )
    # Preserve the exact source order and fence repeat submissions of new drafts.
    scope = [
        str(case.pk),
        str(request.user.pk),
        str(parent.pk if parent else None),
        str(parent.reviewed_at if parent else None),
        [[ref, version] for ref, version in refs.items()],
    ]
    state = data.get("state", "") if saving else ""
    if saving:
        try:
            key, submitted = signing.loads(state, salt="cases.brief.edit")
            brief_id = UUID(key)
        except signing.BadSignature, ValueError:
            raise Http404 from None
    else:
        brief_id = parent.brief_id if parent else uuid4()
        state = signing.dumps(
            [str(brief_id), scope], salt="cases.brief.edit", compress=True
        )
    latest = _revisions(case).filter(brief_id=brief_id).first()
    conflict = latest != parent or (saving and submitted != scope)
    removed = {
        ref
        for slot, ref in enumerate(refs, 1)
        if saving and data.get(f"exhibit-{slot}-remove") == "1"
    }
    sources, problem = _brief_sources(
        case, refs, request.user if saving and not conflict else None, removed=removed
    )
    rows = _exhibit_rows(data, sources, refs, previous, removed)
    if problem:
        form.add_error(None, problem.message)
    elif saving and not conflict:
        valid = form.is_valid()
        exhibits = []
        for row in rows:
            if row["removed"]:
                continue
            if not row["source"]:
                form.add_error(
                    None,
                    "Remove or reselect unavailable originals before saving.",
                )
                valid = False
                continue
            exhibit = row["form"]
            if exhibit.check_wording(case, row["source"]):
                digest = exhibit.quotation["digest"] if exhibit.quotation else ""
                exhibits.append(
                    exhibit.snapshot(row["ref"], row["source"]["version"], digest)
                )
            else:
                valid = False
        if valid and not exhibits:
            form.add_error(None, "Keep at least one exhibit.")
        elif valid:
            saved = form.save(commit=False)
            saved.case = case
            saved.author = request.user
            saved.brief_id = brief_id
            saved.number = parent.number + 1 if parent else 1
            saved.exhibits = exhibits
            saved.save()
            return redirect("cases:brief_revision", case.pk, saved.pk)
    return render(
        request,
        "cases/brief_edit.html",
        case_context(case, request.user)
        | {
            "form": form,
            "rows": rows,
            "file_limit": MAX_BYTES
            if any("byte_size" in source for source in sources.values())
            else None,
            "packet_target": target,
            "parent": parent,
            "latest": latest,
            "state": state,
            "conflict": conflict,
        },
        status=problem.status if problem else 409 if conflict else 200,
    )


def _checked_quote(case, source, item, *, through=None):
    try:
        quote = quotation_context(case, source, item, through=through)
    except forms.ValidationError:
        return None
    return quote if quote and quote["digest"] == item["context_hash"] else None


def _review_sources(case, items, actor, *, edit=False):
    refs = {item["ref"]: item["version"] for item in items}
    sources, problem = _brief_sources(case, refs, actor)
    # Storage can wait, even on a failed read. Reauthorize before displaying
    # results, then check the pinned versions again without reopening the files.
    case = get_case_for_verified_user(actor.pk, case.pk, edit=edit)
    quotations = []
    if problem:
        return sources, quotations, problem
    if any("byte_size" in source for source in sources.values()):
        active = {row["ref"] for row in packet_sources(case, refs, active_only=True)}
        sources = {ref: row for ref, row in sources.items() if ref in active}
    for number, item in enumerate(items, 1):
        source = sources.get(item["ref"])
        if source is None or item["wording"] == "paraphrase":
            continue
        quote = _checked_quote(case, source, item)
        if not quote:
            del sources[item["ref"]]
            continue
        quotations.append((number, quote))
        source["url"] = quote["url"]
    return sources, quotations, None


def _disclosed_exhibit(item, source):
    return PacketExhibit(
        title=item["title"],
        excerpt=item["excerpt"],
        citation=item["citation"],
        kind=dict(ROLES)[item["kind"]],
        wording=dict(WORDING)[item["wording"]],
        date=date.fromisoformat(item["date"]) if item["date"] else None,
        source_sha256=source["checksum"] if item["include_checksum"] else "",
    )


def _disclosure(revision, sources):
    exhibits = [
        _disclosed_exhibit(item, sources[item["ref"]]) for item in revision.exhibits
    ]
    # Only explicitly reviewed text and selected checksums leave the case.
    summary = {
        key: getattr(revision, key)
        for key in ("number", "cutoff", "conclusion", "questions")
    }
    return exhibits, summary


@product_login_required
@require_http_methods(["GET", "POST"])
@never_cache
@transaction.atomic
def revision(request, case_id, revision_id):
    posting = request.method == "POST"
    case = get_case(request.user, case_id, edit=posting, lock=posting)
    current = get_object_or_404(_revisions(case), pk=revision_id)
    history = (
        _revisions(case)
        .filter(brief_id=current.brief_id)
        .defer("exhibits", "questions", "conclusion")
    )
    latest = history.first()
    sources, quotations, problem = _review_sources(
        case, current.exhibits, request.user, edit=posting
    )
    # A link may outlive this preview. Recheck the cited version on every open.
    for number, quote in quotations:
        quote["url"] = reverse(
            "cases:brief_original", args=[case.pk, current.pk, number]
        )
    available = not problem and len(sources) == len(current.exhibits)
    signature = _signature(
        "review",
        str(case.pk),
        str(request.user.pk),
        str(current.pk),
        str(current.reviewed_at),
        current.number,
        current.title,
        str(current.cutoff),
        current.conclusion,
        current.questions,
        current.exhibits,
    )
    preview = schedule = None
    if available:
        exhibits, summary = _disclosure(current, sources)
        schedule = exhibit_schedule(current.title, exhibits, summary)
        if posting and constant_time_compare(signature, request.POST.get("review", "")):
            action = request.POST.get("action")
            if (
                action == "issue"
                and not current.reviewed_at
                and latest == current
                and (not quotations or request.POST.get("checked_context") == "on")
            ):
                case.brief_revisions.filter(pk=current.pk, reviewed_at=None).update(
                    reviewed_by=request.user, reviewed_at=timezone.now()
                )
                return redirect("cases:brief_revision", case.pk, current.pk)
            if current.reviewed_at and action in schedule:
                return HttpResponse(
                    schedule[action],
                    content_type="text/csv; charset=utf-8"
                    if action == "csv"
                    else "application/json",
                    headers={
                        "Content-Disposition": (
                            f'attachment; filename="exhibit-schedule-'
                            f'{current.number}.{action}"'
                        ),
                        "X-Content-Type-Options": "nosniff",
                        "Content-Security-Policy": "default-src 'none'; sandbox",
                    },
                )
            if action == "download" and current.reviewed_at:
                response = packet_response(current.title, exhibits, brief=summary)
                response["Content-Disposition"] = (
                    f'attachment; filename="case-brief-{current.number}.html"'
                )
                return response
        preview = packet_context(current.title, exhibits, brief=summary)
    return render(
        request,
        "cases/brief_revision.html",
        case_context(case, request.user)
        | {
            "revision": current,
            "latest": latest,
            "review": signature,
            "preview": preview,
            "schedule": schedule,
            "quotations": quotations if available else [],
            "choices": _walkthrough_choices(current) if available else {},
            "problem": problem,
            "items": [(row, sources.get(row["ref"])) for row in current.exhibits],
            "history": Paginator(history, 20).get_page(request.GET.get("page")),
            "conflict": posting and available,
        },
        status=problem.status if problem else 409 if posting else 200,
    )


@product_login_required
@require_safe
@never_cache
def original(request, case_id, revision_id, slot):
    case = get_case(request.user, case_id)
    current = get_object_or_404(case.brief_revisions, pk=revision_id)
    if not 1 <= slot <= len(current.exhibits):
        raise Http404
    exhibit = current.exhibits[slot - 1]
    sources, _, problem = _review_sources(case, [exhibit], request.user)
    if problem:
        return HttpResponse(
            problem.message, status=problem.status, content_type="text/plain"
        )
    origin = reverse("cases:brief_revision", args=[case.pk, current.pk])
    if not sources:
        return redirect(origin)
    return redirect(
        citation_link(
            sources[exhibit["ref"]]["url"], origin, case.pk, "Back to case brief"
        )
    )


def _walkthrough_choices(revision):
    if not revision.reviewed_at:
        return {}
    return {
        number: item
        for number, item in enumerate(revision.exhibits, 1)
        if item["kind"] in {"support", "contrary"}
    }


@product_login_required
@require_safe
@never_cache
def walkthrough(request, case_id, revision_id):
    """One explicitly selected, reviewed excerpt per authorized request."""
    case = get_case(request.user, case_id)
    current = get_object_or_404(
        case.brief_revisions, pk=revision_id, reviewed_at__isnull=False
    )
    choices = _walkthrough_choices(current)
    selection = request.GET.getlist("show")
    slots = [number for number in choices if str(number) in selection]
    if not slots or len(slots) != len(selection):
        return HttpResponseBadRequest(
            "Choose supporting or contrary exhibits from this revision."
        )
    try:
        page = Paginator(slots, 1).page(request.GET.get("step", 1))
    except InvalidPage:
        return HttpResponseBadRequest("Choose an excerpt in this walkthrough.")
    number = page[0]
    item = choices[number]
    sources, _, problem = _review_sources(case, current.exhibits, request.user)
    if problem:
        return HttpResponse(
            problem.message, status=problem.status, content_type="text/plain"
        )
    if len(sources) != len(current.exhibits):
        return HttpResponse(
            "An exhibit changed or is unavailable. Review the brief again.",
            status=409,
            content_type="text/plain",
        )
    query = {"show": slots}
    step = reverse(
        "cases:brief_walkthrough",
        args=[case.pk, current.pk],
        query=query | {"step": page.number},
    )
    if request.GET.get("open") == "1":
        return redirect(
            citation_link(
                sources[item["ref"]]["url"],
                f"{step}#excerpt-{number}",
                case.pk,
                "Back to walkthrough",
            )
        )
    return render(
        request,
        "cases/brief_walkthrough.html",
        case_context(case, request.user)
        | {
            "revision_id": current.pk,
            "revision_number": current.number,
            "page": page,
            "query": query,
            "number": number,
            "exhibit": _disclosed_exhibit(item, sources[item["ref"]]),
            "original": f"{step}&open=1",
        },
    )
