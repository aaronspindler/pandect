"""Review and download a bounded disclosure packet from active case evidence."""

from dataclasses import asdict
from hashlib import sha256
from uuid import UUID

from django import forms
from django.core import signing
from django.db import transaction
from django.http import Http404, QueryDict
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.evidence.collection import collection_context
from core.evidence.packet_output import PacketExhibit, packet_context, packet_response
from core.evidence.queries import scoped_evidence
from core.evidence.types import KIND_LABELS

MAX_EXHIBITS = 12
EXHIBIT_LIMIT_MESSAGE = (
    f"Choose up to {MAX_EXHIBITS} sources per packet. "
    "Choose fewer new sources or remove a selected source."
)
SELECTION_SALT = "pandect.evidence-packet.selection.v2"
REVIEW_SALT = "pandect.evidence-packet.review.v1"
ROLES = (
    ("source", "Source excerpt"),
    ("support", "Supporting material"),
    ("contrary", "Contrary material"),
    ("unresolved", "Unresolved material"),
)


class PacketForm(forms.Form):
    title = forms.CharField(label="Packet title", max_length=160)


class ExhibitForm(forms.Form):
    number = forms.IntegerField(label="Exhibit number", min_value=1)
    title = forms.CharField(label="Exhibit title", max_length=160)
    kind = forms.ChoiceField(label="Role in the packet", choices=ROLES)
    date = forms.DateField(
        label="Date for chronology",
        required=False,
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        help_text="Leave blank if the date is unknown or disputed.",
    )
    citation = forms.CharField(
        label="Source citation",
        max_length=500,
        help_text=(
            "Identify the source and page, message, or recording time "
            "using only details you can disclose."
        ),
    )
    excerpt = forms.CharField(
        label="Text to disclose",
        max_length=6000,
        widget=forms.Textarea(attrs={"rows": 6}),
        help_text=(
            "Paste the passage or describe the item. "
            "Remove private material from this copy before previewing."
        ),
    )
    include_checksum = forms.BooleanField(
        label="Include the retained source checksum", required=False
    )

    def __init__(self, *args, source, **kwargs):
        super().__init__(*args, **kwargs)
        if not source["checksum"]:
            del self.fields["include_checksum"]

    def clean_excerpt(self):
        return self.cleaned_data["excerpt"].replace("\r\n", "\n").replace("\r", "\n")


def _source_ref(value):
    kind, separator, identifier = value.partition(":")
    if not separator or kind not in KIND_LABELS:
        raise ValueError
    return kind, UUID(identifier)


def _sources(case, refs):
    sources = []
    for ref in refs:
        kind, pk = _source_ref(ref)
        row = (
            scoped_evidence(case, kind)
            .filter(pk=pk, is_archived=False)
            .values("title", "sha256", "edited_at", "archive_changed_at")
            .first()
        )
        if row is None:
            continue
        version = sha256(
            f"{row['sha256']}:{row['edited_at']}:{row['archive_changed_at']}".encode()
        ).hexdigest()
        if refs[ref] and refs[ref] != version:
            continue
        sources.append(
            {
                "ref": ref,
                "version": version,
                "short_id": str(pk)[:8],
                "title": row["title"],
                "label": KIND_LABELS[kind],
                "checksum": row["sha256"],
                "url": reverse(
                    "core:evidence:detail",
                    kwargs={"case_id": case.pk, "kind": kind, "evidence_id": pk},
                ),
            }
        )
    return sources


def _signed_refs(case, actor, sources):
    refs = {source["ref"]: source["version"] for source in sources}
    return signing.dumps(
        [str(case.pk), str(actor.pk), refs], salt=SELECTION_SALT, compress=True
    )


def _refs(token, case, actor):
    if not token:
        return {}
    if len(token) > 3000:
        raise signing.BadSignature
    case_id, actor_id, refs = signing.loads(token, salt=SELECTION_SALT)
    if (case_id, actor_id) != (str(case.pk), str(actor.pk)):
        raise Http404("Packet not found.")
    return refs


def _picker_url(case, token, params=None, *, review=False):
    query = QueryDict(mutable=True)
    for name in ("q", "type", "page", "important"):
        if params and params.get(name):
            query[name] = params[name]
    if token:
        query["selection"] = token
    route = "core:evidence:packet_review" if review else "core:evidence:packet"
    return reverse(route, args=[case.pk], query=query)


@product_login_required
@require_http_methods(["GET", "POST"])
@never_cache
def packet_picker(request, case_id):
    case = get_case(request.user, case_id, edit=True)
    data = request.POST
    token = data.get("selection", request.GET.get("selection", ""))
    action = data.get("action", "add")
    editing = "title" in data
    error = ""
    pending = set()
    try:
        refs = _refs(token, case, request.user)
    except signing.BadSignature:
        error = "This selection could not be opened. Start a new packet."
        refs = {}
    sources = _sources(case, refs)
    if len(sources) != len(refs):
        error = "Selected evidence changed or became unavailable. Review your sources."
        token = ""
    filters = request.GET.copy()
    if action == "filter":
        filters = data.copy()
        filters.pop("page", None)
    for key in set(filters) - {"q", "type", "page", "important"}:
        del filters[key]
    if request.method == "POST" and not error:
        remove = data.get("remove")
        if remove in refs:
            sources = [source for source in sources if source["ref"] != remove]
        elif action == "add":
            pending = set(data.getlist("source"))
            if len(pending) > MAX_EXHIBITS:
                error = EXHIBIT_LIMIT_MESSAGE
            else:
                try:
                    incoming = {
                        f"{kind}:{pk}": None
                        for kind, pk in map(_source_ref, data.getlist("source"))
                        if f"{kind}:{pk}" not in refs
                    }
                    new_sources = _sources(case, incoming)
                    if len(new_sources) != len(incoming):
                        raise ValueError
                except ValueError:
                    error = "Choose active evidence from this case."
                else:
                    if len(sources) + len(new_sources) > MAX_EXHIBITS:
                        error = EXHIBIT_LIMIT_MESSAGE
                    else:
                        sources.extend(new_sources)
        if not error:
            token = _signed_refs(case, request.user, sources) if sources else ""
            if not editing:
                return redirect(_picker_url(case, token, filters))
    if not token or not sources:
        token = _signed_refs(case, request.user, sources) if sources else ""
    # Draft text travels only in POST bodies. Remap slots after every source change.
    draft = _remaining_draft(data, refs, sources) if editing else None
    important_only = filters.get("important") == "1"
    context = collection_context(
        case, filters, actor=request.user, important_only=important_only
    )
    selected = {source["ref"] for source in sources}
    for row in context["rows"]:
        row["ref"] = f"{row['kind']}:{row['id']}"
        row["selected"] = row["ref"] in selected
        row["checked"] = row["ref"] in pending
    can_add_sources = len(sources) < MAX_EXHIBITS
    for direction, href in context["pagination"].items():
        context["pagination"][direction] = _picker_url(
            case,
            token,
            {**filters.dict(), "page": QueryDict(href.removeprefix("?"))["page"]},
        )
    return render(
        request,
        "core/evidence/packet_picker.html",
        case_context(case, request.user)
        | context
        | {
            "nav_section": "evidence",
            "selection": token,
            "important_only": important_only,
            "draft": draft,
            "selected_sources": sources,
            "clear_filters_url": _picker_url(case, token),
            "picker_url": _picker_url(case, token, filters),
            "review_url": _picker_url(case, token, filters, review=True),
            "limit": MAX_EXHIBITS,
            "can_add_sources": can_add_sources,
            "can_add_from_page": can_add_sources
            and any(not row["selected"] for row in context["rows"]),
            "error": error,
        },
    )


def _exhibits(packet_form, forms_with_sources):
    valid = [form.is_valid() for form, _ in forms_with_sources]
    if not packet_form.is_valid() or not all(valid):
        return []
    exhibits = {}
    for form, source in forms_with_sources:
        fields = form.cleaned_data
        number = fields["number"]
        if number > len(forms_with_sources):
            form.add_error("number", "Enter a number within the exhibit count.")
        elif number in exhibits:
            form.add_error("number", "Use each exhibit number once.")
        else:
            exhibits[number] = PacketExhibit(
                title=fields["title"],
                excerpt=fields["excerpt"],
                date=fields["date"],
                kind=dict(ROLES)[fields["kind"]],
                citation=fields["citation"],
                source_sha256=source["checksum"]
                if fields.get("include_checksum")
                else "",
            )
    if len(exhibits) != len(forms_with_sources):
        return []
    return [exhibits[n] for n in sorted(exhibits)]


def _review_content(token, title, exhibits):
    return [
        token,
        title,
        [
            asdict(exhibit)
            | {"date": exhibit.date.isoformat() if exhibit.date else None}
            for exhibit in exhibits
        ],
    ]


def _remaining_draft(data, refs, sources):
    """Keep each authorized exhibit with its original source after a removal."""
    draft = QueryDict(mutable=True)
    draft["title"] = data.get("title", "")
    for slot, source in enumerate(sources, 1):
        if source["ref"] not in refs:
            draft[f"exhibit-{slot}-number"] = str(slot)
            draft[f"exhibit-{slot}-kind"] = "source"
            continue
        previous = list(refs).index(source["ref"]) + 1
        for name in ExhibitForm.base_fields:
            key = f"exhibit-{previous}-{name}"
            if key in data:
                draft[f"exhibit-{slot}-{name}"] = data[key]
    return draft


@product_login_required
@require_http_methods(["GET", "POST"])
@never_cache
def packet_review(request, case_id):
    data = request.POST if request.method == "POST" else None
    token = (request.POST if data is not None else request.GET).get("selection", "")
    action = data.get("action") if data is not None else None
    # Serialize the final access and source check with case changes and revocation.
    with transaction.atomic():
        case = get_case(request.user, case_id, edit=True, lock=action == "download")
        try:
            refs = _refs(token, case, request.user)
        except signing.BadSignature:
            refs = {}
        sources = _sources(case, refs)
        if not sources:
            return render(
                request,
                "core/evidence/packet_review.html",
                case_context(case, request.user)
                | {
                    "nav_section": "evidence",
                    "unavailable": True,
                    "picker_url": _picker_url(case, token, request.GET),
                },
                status=409,
            )
        removed = len(refs) - len(sources)
        if removed:
            if data is not None:
                data = _remaining_draft(data, refs, sources)
            token = _signed_refs(case, request.user, sources)
            action = None
        # Resuming an unfinished draft must not trigger required-field errors.
        resume = data if action == "resume" else None
        if resume is not None:
            data = None
        packet_form = PacketForm(
            data,
            initial={"title": resume["title"]}
            if resume and "title" in resume
            else None,
        )
        forms_with_sources = [
            (
                ExhibitForm(
                    data,
                    prefix=f"exhibit-{number}",
                    source=source,
                    initial=(
                        {
                            key: resume.get(f"exhibit-{number}-{key}", "")
                            for key in ExhibitForm.base_fields
                        }
                        if resume is not None
                        else {"number": number, "kind": "source"}
                    ),
                ),
                source,
            )
            for number, source in enumerate(sources, 1)
        ]
        context = case_context(case, request.user) | {
            "nav_section": "evidence",
            "selection": token,
            "removed": removed,
            "resumed": resume is not None,
            "picker_url": _picker_url(case, token, request.GET),
            "form": packet_form,
            "forms_with_sources": forms_with_sources,
        }
        if action in {"preview", "download"} and (
            exhibits := _exhibits(packet_form, forms_with_sources)
        ):
            title = packet_form.cleaned_data["title"]
            content = _review_content(token, title, exhibits)
            # Bind the download to the exact disclosure rendered in the preview.
            signature = signing.Signer(salt=REVIEW_SALT).signature(
                signing.JSONSerializer().dumps(content)
            )
            if action == "download":
                if constant_time_compare(signature, data.get("review", "")):
                    response = packet_response(title, exhibits)
                    response["Content-Disposition"] = (
                        'attachment; filename="evidence-packet.html"'
                    )
                    return response
                context["error"] = (
                    "The packet changed. Review this version before downloading."
                )
            context["preview"] = packet_context(title, exhibits)
            context["review"] = signature
    return render(
        request,
        "core/evidence/packet_review.html",
        context,
        status=409 if removed else 200,
    )
