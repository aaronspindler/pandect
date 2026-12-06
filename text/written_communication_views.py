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
from people.models import Person
from text.analysis.written_communication import (
    assign_writing,
    attributions_for_source,
    eligible_written_passages,
    eligible_written_text,
    get_writing_source,
    recorded_writing_reference,
)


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
    excerpt = forms.CharField(
        label="Exact passage",
        required=False,
        strip=False,
        max_length=65_536,
        widget=forms.Textarea(attrs={"rows": 5, "autocomplete": "off"}),
        help_text=(
            "Copy the writer’s own words from the source. "
            "Leave blank to use the entire source."
        ),
    )
    confirmed = forms.BooleanField(
        label="I have confirmed who wrote this passage", required=False
    )
    source_version = forms.CharField(max_length=64, widget=forms.HiddenInput)

    def __init__(self, *args, roster, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["person"].queryset = roster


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
    submitted = request.method == "POST"
    form = WrittenAttributionForm(
        request.POST if submitted else None,
        initial={"source_version": source.version, "person": recorded},
        roster=roster,
    )
    if submitted and form.is_valid():
        data = form.cleaned_data
        try:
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
                )
            except ValidationError as error:
                form.add_error(None, error)
            else:
                messages.success(request, "Writer attribution saved.")
                return redirect("people:written_attribution", case.pk, kind, source.id)
    attributions = [
        {
            "person": row.person,
            "words": source.text[row.start : min(row.end, row.start + 180)],
            "confirmed": row.confirmed,
        }
        for row in attributions_for_source(case, source)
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
            "recorded": recorded,
            "attributions": attributions,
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
        status=400 if form.errors else 200,
    )
