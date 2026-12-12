"""Review and attribute a passage from a case original."""

import re
from bisect import bisect_left
from uuid import UUID

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.db.models.functions import Substr
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.text import normalize_newlines
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_safe

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.evidence.queries import get_evidence
from people.choices import set_record_choices
from people.models import Person
from text.analysis.written_communication import (
    assign_writing,
    attribution_revision,
    attributions_for_source,
    eligible_written_passages,
    eligible_written_text,
    get_writing_source,
    recorded_writing_reference,
)
from ui.navigation import list_params


class WrittenSourceFilter(forms.Form):
    kind = forms.ChoiceField(
        label="Source type",
        choices=(("text", "Text evidence"), ("passage", "Extracted passages")),
        initial="text",
    )
    q = forms.CharField(label="Find a source", max_length=160, required=False)


class WrittenAttributionForm(forms.Form):
    person = forms.ModelChoiceField(
        label="Writer", queryset=Person.objects.none(), empty_label="Choose a person"
    )
    scope = forms.ChoiceField(
        label="Writing to attribute",
        choices=(("passage", "Selected passage"), ("entire", "Entire source")),
        initial="passage",
        widget=forms.RadioSelect,
    )
    replace_revision = forms.CharField(required=False, widget=forms.HiddenInput)
    excerpt = forms.CharField(
        label="Exact passage",
        required=False,
        strip=False,
        max_length=65_536,
        widget=forms.Textarea(attrs={"rows": 5, "autocomplete": "off"}),
        help_text=(
            "Copy the writer’s own words from the source. "
            "Required for a selected passage. Leave blank for the entire source."
        ),
    )
    confirmed = forms.BooleanField(
        label="I have confirmed who wrote this passage", required=False
    )
    source_version = forms.CharField(max_length=64, widget=forms.HiddenInput)

    def __init__(self, *args, roster, changing=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.labels = set_record_choices(self.fields["person"], roster)
        if changing:
            del self.fields["scope"], self.fields["excerpt"]
            self.fields["replace_revision"].required = True

    def clean(self):
        data = super().clean()
        if data.get("scope") == "passage" and not data.get("excerpt"):
            self.add_error("excerpt", "Copy the exact passage from this source.")
        if data.get("scope") == "entire" and data.get("excerpt"):
            self.add_error(
                "excerpt", "Clear the passage to attribute the entire source."
            )
        return data


def _passage_range(original, excerpt):
    if not excerpt:
        return 0, len(original)
    source = normalize_newlines(original)
    words = normalize_newlines(excerpt)
    start = source.find(words)
    if start < 0:
        raise ValidationError("Copy the exact passage from the source.")
    if source.find(words, start + 1) >= 0:
        raise ValidationError(
            "This passage appears more than once. Copy a longer excerpt."
        )
    # Form submissions can use CRLF even when the stored original uses LF.
    # Convert newline-normalized indices back to the immutable original.
    ends = [match.start() - i for i, match in enumerate(re.finditer(r"\r\n", original))]
    end = start + len(words)
    return start + bisect_left(ends, start), end + bisect_left(ends, end)


@product_login_required
@require_safe
def written_attribution_list(request, case_id):
    case = get_case(request.user, case_id, edit=True)
    form = WrittenSourceFilter(request.GET if "kind" in request.GET else None)
    data = form.cleaned_data if form.is_valid() else {}
    kind = data.get("kind", "text")
    query = data.get("q", "")
    document = None
    if reference := request.GET.get("source"):
        try:
            document = get_evidence(case, "document", UUID(reference))
        except ValueError:
            raise Http404("Writing source unavailable.") from None
        if document.is_archived:
            raise Http404("Writing source unavailable.")
        kind = "passage"
    if kind == "passage":
        sources = eligible_written_passages(case)
        if document:
            sources = sources.filter(kind="document", evidence_id=document.pk)
        if query:
            sources = sources.filter(
                Q(source_title__icontains=query) | Q(text__icontains=query)
            )
        sources = (
            sources.annotate(preview=Substr("text", 1, 180))
            .defer("text")
            .order_by("source_title", "evidence_id", "item_index", "pk")
        )
    else:
        sources = eligible_written_text(case)
        if query:
            sources = sources.filter(
                Q(title__icontains=query) | Q(body__icontains=query)
            )
        sources = sources.annotate(preview=Substr("body", 1, 180)).defer("body")
        sources = sources.order_by("title", "pk")
    page = Paginator(sources, 25).get_page(request.GET.get("page"))
    return render(
        request,
        "text/written_attribution_list.html",
        case_context(case, request.user)
        | {"form": form, "page": page, "kind": kind, "document": document},
        status=400 if form.errors else 200,
    )


@product_login_required
@require_http_methods(["GET", "HEAD", "POST"])
@sensitive_post_parameters()
def written_attribution(request, case_id, kind, source_id):
    case = get_case(request.user, case_id, edit=True)
    if kind not in ("passage", "text"):
        raise Http404("Writing source unavailable.")
    source = get_writing_source(case, kind, source_id)
    roster = Person.objects.filter(case=case).only(
        "id", "first_name", "last_name", "phone_number", "email"
    )
    recorded = roster.filter(pk=source.recorded_person_id).first()
    origin = list_params(request)
    if kind == "passage" and request.GET.get("source") == str(source.evidence_id):
        origin["source"] = str(source.evidence_id)
    source_list_url = reverse(
        "people:written_attribution_list",
        args=[case.pk],
        query={"kind": kind, **origin},
        fragment=f"source-{source.id}",
    )
    source_url = reverse(
        "people:written_attribution", args=[case.pk, kind, source.id], query=origin
    )
    initial = {"source_version": source.version, "person": recorded}
    current = list(attributions_for_source(case, source))
    changing = None
    if change := request.GET.get("change"):
        changing = next((row for row in current if str(row.pk) == change), None)
        if changing is None:
            raise Http404("Attribution unavailable.")
        initial.update(
            replace_revision=attribution_revision(changing),
            person=changing.person,
        )
    submitted = request.method == "POST"
    conflict = False
    form = WrittenAttributionForm(
        request.POST if submitted else None,
        initial=initial,
        roster=roster,
        changing=changing is not None,
    )
    if submitted and form.is_valid():
        data = form.cleaned_data
        try:
            if changing:
                start, end = changing.start, changing.end
            else:
                start, end = _passage_range(source.text, data["excerpt"])
        except ValidationError as error:
            form.add_error("excerpt", error)
        else:
            try:
                assign_writing(
                    request.user,
                    case.pk,
                    kind=kind,
                    source_id=source.id,
                    person_id=data["person"].pk,
                    start=start,
                    end=end,
                    confirmed=data["confirmed"],
                    source_version=data["source_version"],
                    replace_revision=data["replace_revision"] if changing else "",
                )
            except ValidationError as error:
                conflict = getattr(error, "code", "") == "attribution_changed"
                if conflict:
                    current = list(attributions_for_source(case, source))
                form.add_error(None, error)
            else:
                messages.success(request, "Writer attribution saved.")
                return redirect(source_url)
    attributions = [
        {
            "person": form.labels.get(str(row.person_id), str(row.person)),
            "change_url": reverse(
                "people:written_attribution",
                args=[case.pk, kind, source.id],
                query=origin | {"change": row.pk},
                fragment="attribution-form",
            ),
            "start": row.start + 1,
            "end": row.end,
            "updated": row.updated_at,
            "words": source.text[row.start : min(row.end, row.start + 180)],
            "confirmed": row.confirmed,
        }
        for row in current
    ]
    recorded_reference = recorded_writing_reference(case, source)
    return render(
        request,
        "text/written_attribution.html",
        case_context(case, request.user)
        | {
            "form": form,
            "source": source,
            "source_preview": source.text[:65_536],
            "source_preview_limited": len(source.text) > 65_536,
            "recorded": form.labels.get(str(source.recorded_person_id)),
            "attributions": attributions,
            "source_list_url": source_list_url,
            "source_url": source_url,
            "changing": changing,
            "previous_writer": form.labels.get(str(changing.person_id))
            if changing
            else "",
            "changing_words": (
                source.text[changing.start : min(changing.end, changing.start + 180)]
                if changing
                else ""
            ),
            "conflict": conflict,
            "recorded_url": reverse(
                "people:case_writing_search",
                args=[case.pk],
                query={"recorded": source.id},
            )
            if recorded_reference
            else "",
            "comparison_url": reverse(
                "people:case_writing_search",
                args=[case.pk],
                query={"origin": f"source-{source.kind}:{source.id}"},
            ),
        },
        status=409 if conflict else 400 if form.errors else 200,
    )
