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
from core.analysis.errors import AnalysisError
from core.analysis.source_resolution import SourceResolutionCache
from core.evidence.collection import collection_context
from core.evidence.packet_output import PacketExhibit, packet_context, packet_response
from core.evidence.queries import active_at_cutoff, scoped_evidence
from core.evidence.quotation import MAX_TEXT, WORDING, quotation_context
from core.evidence.types import FILE_KINDS, KIND_LABELS
from core.important.queries import packet_mark_counts

MAX_EXHIBITS = 12
EXHIBIT_LIMIT_MESSAGE = (
    f"Choose up to {MAX_EXHIBITS} sources per packet. "
    "Choose fewer new sources or remove a selected source."
)
SELECTION_SALT = "pandect.evidence-packet.selection.v2"
CHECKED_SALT = "pandect.evidence-packet.checked.v1"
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
    wording = forms.ChoiceField(
        label="Wording",
        choices=WORDING,
        required=False,
        initial="paraphrase",
        help_text=(
            "Use [redacted] for a gap between exact words. "
            "Other descriptions are investigator paraphrases."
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
    quote_start = forms.IntegerField(
        label="First character number",
        min_value=1,
        max_value=MAX_TEXT,
        required=False,
        help_text="Only needed for repeated words. Count from 1 in the original.",
    )
    include_checksum = forms.BooleanField(
        label="Include the retained source checksum", required=False
    )

    def __init__(self, *args, source, **kwargs):
        super().__init__(*args, **kwargs)
        self.quotation = None
        if source and source["ref"].partition(":")[0] not in {"text", "text-message"}:
            self.fields["wording"].choices = WORDING[:1]
            self.fields["wording"].help_text = (
                "Describe this record in your own words. "
                "Only written originals support exact quotations."
            )
            self.fields["quote_start"].widget = forms.HiddenInput()
        if source is not None and not source["checksum"]:
            del self.fields["include_checksum"]

    def clean_wording(self):
        return self.cleaned_data["wording"] or "paraphrase"

    def clean_quote_start(self):
        if self.cleaned_data.get("wording") == "paraphrase":
            return None
        return self.cleaned_data["quote_start"]

    def clean_excerpt(self):
        return self.cleaned_data["excerpt"].replace("\r\n", "\n").replace("\r", "\n")

    def check_wording(self, case, source):
        if not self.is_valid():
            return False
        try:
            self.quotation = quotation_context(case, source, self.cleaned_data)
        except forms.ValidationError as error:
            self.add_error("excerpt", error)
            return False
        return True


def _source_ref(value):
    kind, separator, identifier = value.partition(":")
    if not separator or kind not in KIND_LABELS:
        raise ValueError
    return kind, UUID(identifier)


def source_version(row):
    return sha256(
        f"{row.sha256}:{row.edited_at}:{row.archive_changed_at}".encode()
    ).hexdigest()


def packet_sources(case, refs, *, active_only=False, file_rows=None, through=None):
    """Match versions and optionally collect files for a single verification budget."""
    sources = []
    for ref in refs:
        kind, pk = _source_ref(ref)
        rows = scoped_evidence(case, kind).filter(pk=pk, is_archived=False)
        fields = ["title", "sha256", "edited_at", "archive_changed_at"]
        if active_only or through:
            rows = active_at_cutoff(rows, kind, through)
        if through:
            rows = rows.filter(created_at__gte=case.created_at, edited_at__lte=through)
        if file_rows is not None and kind in FILE_KINDS:
            fields.extend(("case_id", "file", "byte_size"))
        row = rows.only(*fields).first()
        if row is None:
            continue
        version = source_version(row)
        if refs[ref] and refs[ref] != version:
            continue
        if file_rows is not None and kind in FILE_KINDS:
            file_rows[ref] = row
        sources.append(
            {
                "ref": ref,
                "version": version,
                "short_id": str(pk)[:8],
                "title": row.title,
                "label": KIND_LABELS[kind],
                "checksum": row.sha256,
                "url": reverse(
                    "core:evidence:detail",
                    kwargs={"case_id": case.pk, "kind": kind, "evidence_id": pk},
                ),
            }
        )
    return sources


def available_originals(case, refs, *, check_files=True):
    """Match active versions, checking file availability before taking write locks."""
    files = {} if check_files else None
    selected = packet_sources(case, refs, active_only=True, file_rows=files)
    targets = {source["ref"]: source for source in selected}
    if files:
        cache = SourceResolutionCache(case)
        for ref, record in files.items():
            try:
                cache.require_file(record)
            except AnalysisError:
                del targets[ref]
    return targets


def signed_packet_refs(case, actor, sources, *, salt=SELECTION_SALT):
    refs = {source["ref"]: source["version"] for source in sources}
    return signing.dumps([str(case.pk), str(actor.pk), refs], salt=salt, compress=True)


def packet_refs(token, case, actor, *, salt=SELECTION_SALT):
    if not token:
        return {}
    if len(token) > 3000:
        raise signing.BadSignature
    case_id, actor_id, refs = signing.loads(token, salt=salt)
    if (case_id, actor_id) != (str(case.pk), str(actor.pk)):
        raise Http404("Packet not found.")
    return refs


def _picker_url(case, token, params=None, *, review=False, route=None):
    query = QueryDict(mutable=True)
    for name in ("q", "type", "page", "important", "local_only"):
        if params and params.get(name):
            query[name] = params[name]
    if token:
        query["selection"] = token
    if route:
        name, args = route
    else:
        name = "core:evidence:packet_review" if review else "core:evidence:packet"
        args = [case.pk]
    return reverse(name, args=args, query=query)


def _checked_sources(case, actor, data, selected):
    """Reopen pending originals independently of the signed packet selection."""
    try:
        carried = packet_refs(data.get("checked"), case, actor, salt=CHECKED_SALT)
        pending = {
            f"{kind}:{pk}": carried.get(f"{kind}:{pk}")
            for kind, pk in map(_source_ref, data.getlist("source"))
            if f"{kind}:{pk}" not in selected
        }
    except ValueError, signing.BadSignature:
        return [], set(), "Choose active evidence from this case."
    overflow = set()
    if len(pending) > MAX_EXHIBITS:
        # Stay on this page. Only newly checked, visible boxes can be restored
        # without rechecking a carried version. Bound lookups to the packet limit.
        overflow = pending.keys() - carried.keys()
        pending = {key: carried[key] for key in carried if key in pending}
    checked = packet_sources(case, pending)
    if len(checked) != len(pending):
        return (
            checked,
            overflow,
            (
                "Choose active evidence from this case. "
                "A checked source changed or became unavailable."
            ),
        )
    return checked, overflow, EXHIBIT_LIMIT_MESSAGE if overflow else ""


@product_login_required
@require_http_methods(["GET", "POST"])
@never_cache
def packet_picker(request, case_id):
    case = get_case(request.user, case_id, edit=True)
    return pick_sources(request, case)


def pick_sources(request, case, *, follow_up=None):
    """Carry pending selections, versions and filters across local case workflows."""
    route = follow_up["route"] if follow_up else None
    data = request.POST
    token = data.get("selection", request.GET.get("selection", ""))
    action = data.get("action", "page" if "page" in data else "add")
    editing = not follow_up and "title" in data
    error = ""
    checked = []
    overflow = set()
    try:
        refs = packet_refs(token, case, request.user)
    except signing.BadSignature:
        error = "This selection could not be opened. Choose the sources again."
        refs = {}
    sources = packet_sources(case, refs)
    if len(sources) != len(refs):
        error = "Selected evidence changed or became unavailable. Review your sources."
    filters = request.GET.copy()
    if request.method == "POST" and action != "discard":
        checked, overflow, checked_error = _checked_sources(
            case, request.user, data, refs
        )
        error = f"{error} {checked_error}".strip()
    if request.method == "POST" and not error:
        remove = data.get("remove")
        if remove in refs:
            sources = [source for source in sources if source["ref"] != remove]
        elif len(sources) + len(checked) > MAX_EXHIBITS:
            error = EXHIBIT_LIMIT_MESSAGE
        elif action == "add":
            sources.extend(checked)
            checked = []
        elif action == "filter":
            filters = data.copy()
            filters.pop("page", None)
        elif action == "clear":
            filters.clear()
            if data.get("local_only") == "1" or request.GET.get("local_only") == "1":
                filters["local_only"] = "1"
        elif action == "page":
            filters["page"] = data.get("page", "1")
        elif not follow_up and action in {"prepare", "resume"}:
            if checked:
                error = (
                    "Add the checked sources or clear the checks "
                    "before preparing exhibits."
                )
            else:
                return redirect(_picker_url(case, token, filters, review=True))
    for key in set(filters) - {"q", "type", "page", "important", "local_only"}:
        del filters[key]
    if not sources:
        token = ""
    elif [source["ref"] for source in sources] != list(refs):
        token = signed_packet_refs(case, request.user, sources)
    local_only = bool(follow_up) or filters.get("local_only") == "1"
    search = action == "filter" and filters.get("q", "").strip() and not error
    if (
        request.method == "POST"
        and not error
        and not editing
        and not checked
        and not search
    ):
        return redirect(_picker_url(case, token, filters, route=route))
    # Draft text and pending choices travel only in POST bodies.
    draft = _remaining_draft(data, refs, sources) if editing else None
    important_only = filters.get("important") == "1"
    context = collection_context(
        case, filters, actor=request.user, important_only=important_only
    )
    related = None
    additional = []
    if search and not local_only:
        from core.case_search.discovery import related_sources

        related = related_sources(
            case, request.user, context["query"], kind=context["selected_kind"]
        )
        if related and related.evidence:
            # Apply the same active, type and Important constraints to both lists.
            candidates = collection_context(
                case,
                filters,
                actor=request.user,
                important_only=important_only,
                results=related,
            )["rows"]
            current = {(row["kind"], row["id"]) for row in context["rows"]}
            additional = [
                row for row in candidates if (row["kind"], row["id"]) not in current
            ]
    selected = {source["ref"] for source in sources}
    pending = {source["ref"] for source in checked} | overflow
    visible = set()
    page_rows = context["rows"] + additional
    for row in page_rows:
        row["ref"] = f"{row['kind']}:{row['id']}"
        visible.add(row["ref"])
        row["selected"] = row["ref"] in selected
        row["checked"] = row["ref"] in pending
    elsewhere = [source for source in checked if source["ref"] not in visible]
    can_add_sources = len(sources) < MAX_EXHIBITS
    if follow_up and error == EXHIBIT_LIMIT_MESSAGE:
        error = f"Choose up to {MAX_EXHIBITS} originals for this review."
    return render(
        request,
        "core/evidence/packet_picker.html",
        case_context(case, request.user)
        | context
        | {
            "nav_section": "evidence",
            "selection": token,
            "local_only": local_only,
            "related": related,
            "additional": additional,
            "important_only": important_only,
            "mark_counts": packet_mark_counts(case) if important_only else None,
            "draft": draft,
            "selected_sources": sources,
            "checked_token": signed_packet_refs(
                case, request.user, checked, salt=CHECKED_SALT
            )
            if checked
            else "",
            "checked_elsewhere": elsewhere,
            "picker_url": _picker_url(case, token, filters, route=route),
            "follow_up": follow_up,
            "review_url": _picker_url(case, token, filters, review=True),
            "limit": MAX_EXHIBITS,
            "can_add_sources": can_add_sources,
            "can_add_from_page": can_add_sources
            and (bool(elsewhere) or any(not row["selected"] for row in page_rows)),
            "error": error,
        },
    )


def _exhibits(case, packet_form, forms_with_sources):
    valid = [form.check_wording(case, source) for form, source in forms_with_sources]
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
                wording=dict(WORDING)[fields["wording"]],
                citation=fields["citation"],
                source_sha256=source["checksum"]
                if fields.get("include_checksum")
                else "",
            )
    if len(exhibits) != len(forms_with_sources):
        return []
    return [exhibits[n] for n in sorted(exhibits)]


def _review_content(token, title, exhibits, ordered):
    return [
        token,
        title,
        [
            (source["ref"], form.quotation["digest"] if form.quotation else "")
            for form, source in ordered
        ],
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
    if action == "resume" and data.getlist("source"):
        return packet_picker(request, case_id)
    # Serialize the final access and source check with case changes and revocation.
    with transaction.atomic():
        case = get_case(request.user, case_id, edit=True, lock=action == "download")
        try:
            refs = packet_refs(token, case, request.user)
        except signing.BadSignature:
            refs = {}
        sources = packet_sources(case, refs, active_only=True)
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
            token = signed_packet_refs(case, request.user, sources)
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
        if action in {"preview", "download", "brief"} and (
            exhibits := _exhibits(case, packet_form, forms_with_sources)
        ):
            title = packet_form.cleaned_data["title"]
            ordered = sorted(
                forms_with_sources, key=lambda pair: pair[0].cleaned_data["number"]
            )
            quotations = [
                (form.cleaned_data["number"], form.quotation)
                for form, _ in ordered
                if form.quotation
            ]
            content = _review_content(token, title, exhibits, ordered)
            # Bind the download to the exact disclosure rendered in the preview.
            signature = signing.Signer(salt=REVIEW_SALT).signature(
                signing.JSONSerializer().dumps(content)
            )
            if action in {"download", "brief"}:
                if not constant_time_compare(signature, data.get("review", "")):
                    context["error"] = (
                        "The packet changed. Review this version before downloading."
                    )
                elif quotations and data.get("checked_context") != "on":
                    context["error"] = (
                        "Review the private context and confirm the wording."
                    )
                elif action == "brief":
                    from cases.briefs import from_packet

                    return from_packet(request, case, title, ordered)
                else:
                    response = packet_response(title, exhibits)
                    response["Content-Disposition"] = (
                        'attachment; filename="evidence-packet.html"'
                    )
                    return response
            context["quotations"] = quotations
            context["preview"] = packet_context(title, exhibits)
            context["review"] = signature
    return render(
        request,
        "core/evidence/packet_review.html",
        context,
        status=409 if removed else 200,
    )
