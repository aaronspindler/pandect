"""Compare a transient writing sample with active attributed messages in one case."""

from uuid import UUID

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Exists, OuterRef
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from cases.permissions import case_context, get_case
from config.access import product_login_required
from people.choices import record_labels
from people.models import Person
from text.analysis import writing_samples as samples
from text.analysis.attributed_sources import writing_originals
from text.analysis.writing_match import compare_writing


class WritingMatchForm(forms.Form):
    sample = forms.CharField(
        label="Writing sample",
        max_length=8000,
        help_text=(
            "Use at least 30 usable words, including 12 distinct words. "
            "Maximum 8,000 characters."
        ),
        widget=forms.Textarea(attrs={"rows": 7, "autocomplete": "off"}),
    )
    people = forms.TypedMultipleChoiceField(
        label="People to compare",
        required=False,
        coerce=UUID,
        widget=forms.SelectMultiple(attrs={"size": 6}),
        help_text=(
            f"Choose up to {samples.MAX_PEOPLE} people. "
            "Use Control or Command to select more than one."
        ),
        error_messages={"invalid_choice": "Choose people from the current case list."},
    )

    def __init__(self, data, *, choices, selection_required, focus, filtering):
        super().__init__(data=data)
        labels = record_labels(choices)
        self.fields["people"].choices = [(p.pk, labels[str(p.pk)]) for p in choices]
        self.fields["sample"].required = not filtering
        self.fields["people"].required = selection_required and not filtering
        self.filtering = filtering
        self.focus = focus if focus and any(p.pk == focus.pk for p in choices) else None
        if selection_required and self.focus:
            self.initial["people"] = [self.focus.pk]

    def clean_people(self):
        selected = list(dict.fromkeys(self.cleaned_data["people"]))
        if len(selected) > samples.MAX_PEOPLE:
            raise ValidationError(
                f"Choose up to {samples.MAX_PEOPLE} people per comparison."
            )
        if self.filtering:
            return selected
        if self.fields["people"].required and len(selected) < 2:
            raise ValidationError("Choose at least two people to compare.")
        if self.focus and selected and self.focus.pk not in selected:
            raise ValidationError(f"Include {self.focus} in the comparison.")
        return selected


def _references(originals, people):
    writing, sources = {}, {}
    coverage = {"sampled_messages": 0, "limited_people": 0, "long_messages": 0}
    for person in people:
        # Only a bounded prefix travels from the database. It is either the
        # complete original or a sentinel proving the message is too long.
        recent = list(
            samples.sample_messages(
                originals.filter(sender=person), samples.MAX_MESSAGE_CHARS + 1
            ).order_by("-created_at", "-pk")[: samples.MAX_MESSAGES + 1]
        )
        texts, links = [], []
        characters = 0
        limited = len(recent) > samples.MAX_MESSAGES
        for message in recent[: samples.MAX_MESSAGES]:
            body = message.excerpt
            if len(body) > samples.MAX_MESSAGE_CHARS:
                coverage["long_messages"] += 1
                continue
            if characters + len(body) > samples.MAX_PERSON_CHARS:
                limited = True
                continue
            samples.verify_writing_original(message, body)
            characters += len(body)
            texts.append((samples.writing_conversation(message), body))
            links.append({"id": message.pk, "title": message.title})
        writing[person.pk] = texts
        sources[person.pk] = links
        coverage["sampled_messages"] += len(texts)
        coverage["limited_people"] += limited
    return writing, sources, coverage


def _compare(actor, case, originals, people, sample):
    writing, sources, coverage = _references(originals, people.values())
    result = compare_writing(sample, writing)
    samples.require_current_writing_case(actor, case)
    for position, row in enumerate(result["rows"], start=1):
        row["rank"] = position
    by_person = {}
    for row in (*result["rows"], *result["excluded"]):
        key = row["person_id"]
        row["person"] = people[key]
        row["sources"] = sources[key]
        for source, state in zip(row["sources"], row["source_states"], strict=True):
            source["state"] = state
        by_person[key] = row
    result["leader"] = by_person.get(result["leader_id"])
    result["nearest"] = by_person.get(result["nearest_id"])
    return result, coverage


@product_login_required
@require_http_methods(["GET", "HEAD", "POST"])
@sensitive_post_parameters("sample", "names")
def writing_match(request, case_id):
    case = get_case(request.user, case_id, edit=True)
    roster = Person.objects.filter(case=case)
    focus = None
    if "person" in request.GET:
        try:
            person_id = UUID(request.GET["person"])
        except ValueError:
            raise Http404("Person not found.") from None
        focus = get_object_or_404(roster, pk=person_id)

    # Exclude image-only messages and writing transcribed from screenshots.
    originals = writing_originals(case)
    senders = roster.filter(Exists(originals.filter(sender_id=OuterRef("pk"))))
    sender_count = senders.count()
    submitted = request.method == "POST"
    filtering = submitted and request.POST.get("action") == "filter"
    names = (
        request.POST.get("names", "")[:250]
        if sender_count > samples.MAX_CHOICES
        else ""
    )
    choices = samples.name_choices(
        senders, names, request.POST.getlist("people"), focus
    )
    available = {p.pk: p for p in choices[: samples.MAX_CHOICES]}
    selection_required = sender_count > samples.MAX_PEOPLE
    form = WritingMatchForm(
        request.POST if submitted else None,
        choices=available.values(),
        selection_required=selection_required,
        focus=focus,
        filtering=filtering,
    )
    scope = {"total_people": roster.count(), "sender_count": sender_count}
    result = focus_row = None
    if submitted and not filtering and form.is_valid():
        selected = form.cleaned_data["people"] or list(available)
        people = {pk: available[pk] for pk in selected}
        try:
            result, coverage = _compare(
                request.user, case, originals, people, form.cleaned_data["sample"]
            )
        except ValidationError as error:
            form.add_error(None, error)
        else:
            scope.update(selected_count=len(selected), **coverage)
            if focus:
                focus_row = next(
                    (
                        row
                        for row in (*result["rows"], *result["excluded"])
                        if row["person_id"] == focus.pk
                    ),
                    None,
                )

    return render(
        request,
        "text/writing_match.html",
        case_context(case, request.user)
        | {
            "form": form,
            "scope": scope,
            "focus_person": focus,
            "focus_row": focus_row,
            "focus_has_references": focus is not None and focus.pk in available,
            "result": result,
            "roster_filter_needed": sender_count > samples.MAX_CHOICES,
            "names_query": names,
            "choices_limited": len(choices) > samples.MAX_CHOICES,
            "choice_limit": samples.MAX_CHOICES,
            "selection_required": selection_required,
            "person_limit": samples.MAX_PEOPLE,
            "message_limit": samples.MAX_MESSAGES,
            "message_char_limit": samples.MAX_MESSAGE_CHARS,
            "person_char_limit": samples.MAX_PERSON_CHARS,
        },
        status=400 if submitted and form.errors else 200,
    )
