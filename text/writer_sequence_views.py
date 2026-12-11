"""Compare a disputed sequence with explicitly confirmed writing by two people."""

from collections import Counter
from uuid import UUID

from django import forms
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import F, Q, Value
from django.db.models.functions import Concat, Substr
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.evidence.source_clocks import attach_message_dates
from people.choices import record_labels
from people.models import Person
from text.analysis.attributed_sources import confirmed_writing_originals
from text.analysis.writer_sequence import SequenceMessage, compare_sequence
from text.writing_match_views import (
    MAX_CHOICES,
    MAX_MESSAGE_CHARS,
    MAX_MESSAGES,
    MAX_PERSON_CHARS,
    _name_choices,
    require_current_writing_case,
    verify_writing_original,
    writing_conversation,
)

MAX_SAMPLE_CHARS = 8000
PAGE_SIZE = 20
ROLES = ("first", "second", "disputed")
SOURCE_STATES = {
    "profile": "Included in the writing profile",
    "tested": "Included in a held-out test sequence",
    "unused": "Eligible but outside the profile and test sequences",
    "no_usable_words": "Excluded · no usable words",
    "overlapping_wording": "Excluded · overlapping wording",
    "disputed_period": "Excluded · overlaps the disputed period",
}


class WriterSequenceForm(forms.Form):
    first_writer = forms.TypedChoiceField(label="First writer", coerce=UUID)
    second_writer = forms.TypedChoiceField(label="Second writer", coerce=UUID)
    names = forms.CharField(
        label="Find writers by name",
        required=False,
        max_length=250,
        help_text="Search parts of names. Separate multiple names with commas.",
    )
    search = forms.CharField(
        label="Search messages",
        required=False,
        max_length=200,
        help_text="Search message text, titles or participant names.",
    )
    sample = forms.CharField(
        label="Paste the disputed sequence",
        required=False,
        max_length=MAX_SAMPLE_CHARS,
        widget=forms.Textarea(attrs={"rows": 5, "autocomplete": "off"}),
        help_text=(
            "Use one line per message. Include only the disputed writer’s messages. "
            "Maximum 8,000 characters."
        ),
    )
    context_message = forms.UUIDField(
        required=False, label="Conversation of the pasted sequence"
    )
    confirmed = forms.BooleanField(
        label=(
            "I confirm who wrote these examples and that they come from "
            "outside the disputed exchange."
        )
    )

    def __init__(self, data, *, people, compare, initial):
        super().__init__(data=data, initial=initial)
        self.compare = compare
        choices = [("", "Choose a writer"), *record_labels(people.values()).items()]
        for field in ("first_writer", "second_writer"):
            self.fields[field].choices = choices
            self.fields[field].required = compare
        self.fields["confirmed"].required = compare

    def clean(self):
        cleaned = super().clean()
        if (
            self.compare
            and cleaned.get("first_writer")
            and (cleaned["first_writer"] == cleaned.get("second_writer"))
        ):
            self.add_error("second_writer", "Choose two different people.")
        return cleaned


def _assignments(data, form):
    roles = {}
    counts = Counter()
    for name, values in data.lists():
        if not name.startswith("role_") or values == [""]:
            continue
        try:
            pk = UUID(name.removeprefix("role_"))
        except ValueError:
            pk = None
        if pk is None or pk in roles or len(values) != 1 or values[0] not in ROLES:
            form.add_error(None, "Choose one role for each selected case message.")
            break
        roles[pk] = values[0]
        counts[values[0]] += 1
        if len(roles) > 3 * MAX_MESSAGES:
            break
    if counts and max(counts.values()) > MAX_MESSAGES:
        form.add_error(None, f"Choose up to {MAX_MESSAGES} messages in each role.")
    return roles


def _message_rows(originals, body_chars):
    fields = ("first_name", "last_name", "email", "phone_number")
    return (
        originals.select_related("sender", "recipient")
        .only(
            "pk",
            "title",
            "sha256",
            "occurred_at",
            "group_source_id",
            "image_source_anchor",
            *(
                f"{relation}__{field}"
                for relation in ("sender", "recipient")
                for field in fields
            ),
        )
        .annotate(
            excerpt=Substr("body", 1, body_chars),
            native_thread=F("communication_context__native_thread_id"),
            source_parser=F("communication_context__parser_version"),
        )
        .order_by(F("occurred_at").asc(nulls_last=True), "pk")
    )


def _sequence_conversation(row):
    # The same two participants can use several channels or reported threads.
    # Keep unknown and known thread IDs separate, even for a direct pair.
    key = writing_conversation(row)
    if not key:
        return None
    channel = (row.source_parser or "").partition("-")[0]
    thread = (row.native_thread or "").strip()
    return (*key, channel, thread) if channel or thread else key


def _matching(originals, search):
    if not search:
        return originals
    return originals.alias(
        sender_name=Concat("sender__first_name", Value(" "), "sender__last_name"),
        recipient_name=Concat(
            "recipient__first_name", Value(" "), "recipient__last_name"
        ),
    ).filter(
        Q(title__icontains=search)
        | Q(body__icontains=search)
        | Q(sender_name__icontains=search)
        | Q(recipient_name__icontains=search)
    )


def _comparison(form, people, selected, roles):
    data = form.cleaned_data
    writers = {role: data[f"{role}_writer"] for role in ("first", "second")}
    if not all(role in roles.values() for role in writers):
        raise ValidationError("Assign at least one confirmed message to each writer.")
    pasted = data["sample"]
    has_disputed = "disputed" in roles.values()
    if bool(pasted) == has_disputed:
        raise ValidationError(
            "Either paste the disputed sequence or select disputed messages."
        )
    references = {pk: [] for pk in writers.values()}
    sources = {pk: [] for pk in writers.values()}
    characters = Counter()
    sample, displayed = [], []
    for row in selected:
        role = roles.get(row.pk)
        limit = MAX_MESSAGE_CHARS if role in writers else MAX_SAMPLE_CHARS
        if len(row.excerpt) > limit:
            raise ValidationError(
                f"A selected message exceeds the {limit:,}-character limit."
            )
        verify_writing_original(row, row.excerpt)
        if role is None:
            continue  # The anchor identifies a conversation; it contributes no writing.
        characters[role] += len(row.body)
        conversation = _sequence_conversation(row)
        item = SequenceMessage(
            row.body, conversation, None if row.date_only else row.occurred_at
        )
        if role in writers:
            references[writers[role]].append(item)
            sources[writers[role]].append({"id": row.pk, "title": row.title})
        else:
            sample.append(item)
            displayed.append({"body": row.body, "id": row.pk, "title": row.title})
    if any(characters[role] > MAX_PERSON_CHARS for role in writers):
        raise ValidationError(
            f"Limit each writer’s references to {MAX_PERSON_CHARS:,} characters."
        )
    if characters["disputed"] > MAX_SAMPLE_CHARS:
        raise ValidationError(
            f"Limit the disputed sequence to {MAX_SAMPLE_CHARS:,} characters."
        )
    anchor = data.get("context_message")
    conversation = None
    if anchor:
        conversation = _sequence_conversation(
            next(row for row in selected if row.pk == anchor)
        )
        if conversation is None:
            raise ValidationError(
                "That message has no identified conversation. "
                "Choose another or leave the origin unknown."
            )
    if pasted:
        for line in pasted.splitlines():
            if body := line.strip():
                sample.append(SequenceMessage(body, conversation, None))
                displayed.append({"body": body, "id": None, "title": None})
        if len(sample) > MAX_MESSAGES:
            raise ValidationError(
                f"Paste up to {MAX_MESSAGES} messages in the disputed sequence."
            )
    else:
        contexts = {item.conversation for item in sample}
        if len(contexts - {None}) > 1:
            raise ValidationError(
                "Choose disputed messages from a single conversation."
            )
        if anchor and contexts != {conversation}:
            raise ValidationError(
                "The selected origin must match the disputed messages’ conversation."
            )
        conversation = sample[0].conversation if len(contexts) == 1 else None
    result = compare_sequence(sample, references, conversation)
    result["leader"] = people.get(result["leader_id"])
    for row in result["rows"]:
        pk = row["person_id"]
        row["person"] = people[pk]
        row["sources"] = sources[pk]
        for source, state in zip(sources[pk], row["source_states"], strict=True):
            source.update(state=state, state_display=SOURCE_STATES[state])
    if result["status"] == "descriptive" and conversation is not None:
        without_context = [
            str(row["person"]) for row in result["rows"] if not row["context_messages"]
        ]
        if without_context:
            result["reason"] = (
                "No usable confirmed examples from this conversation were available "
                f"for {' and '.join(without_context)}. Confidence in this setting "
                "is undetermined."
            )
    result.update(sequence_messages=displayed, message_count=len(sample))
    return result


@product_login_required
@require_http_methods(["GET", "HEAD", "POST"])
@sensitive_post_parameters()
def writer_sequence(request, case_id):
    case = get_case(request.user, case_id, edit=True)
    roster = Person.objects.filter(case=case)
    focus = None
    if "person" in request.GET:
        try:
            focus = get_object_or_404(roster, pk=UUID(request.GET["person"]))
        except ValueError:
            raise Http404("Person not found.") from None

    submitted = request.method == "POST"
    data = request.POST.copy() if submitted else None
    action = request.POST.get("action", "compare") if submitted else ""
    compare = action == "compare"
    if action == "clear":
        data["names"] = data["search"] = ""
    names = data.get("names", "")[:250] if submitted else ""
    pinned = (
        [data.get(field, "") for field in ("first_writer", "second_writer")]
        if submitted
        else []
    )
    choices = _name_choices(roster, names, pinned, focus)
    people = {p.pk: p for p in choices[:MAX_CHOICES]}
    form = WriterSequenceForm(
        data,
        people=people,
        compare=compare,
        initial={"first_writer": focus.pk if focus else ""},
    )
    roles, anchor, search, page_number = {}, None, "", 1
    if submitted:
        form.is_valid()
        if action not in ("compare", "search", "clear", "previous", "next"):
            form.add_error(None, "Choose a listed action.")
        roles = _assignments(data, form)
        anchor = form.cleaned_data.get("context_message")
        search = form.cleaned_data.get("search", "")
        if action not in ("search", "clear"):
            try:
                page_number = max(
                    1,
                    int(data.get("page", 1))
                    + (action == "next")
                    - (action == "previous"),
                )
            except ValueError:
                form.add_error(None, "Enter a valid message page.")
    originals = confirmed_writing_originals(case)
    selected_ids = set(roles)
    if anchor:
        selected_ids.add(anchor)
    selected = list(
        _message_rows(originals.filter(pk__in=selected_ids), MAX_SAMPLE_CHARS + 1)
    )
    if len(selected) != len(selected_ids):
        form.add_error(
            None,
            "One or more selected messages are unavailable. "
            "Review the active case messages.",
        )
    attach_message_dates(case, selected)
    result = None
    if compare and form.is_valid():
        try:
            result = _comparison(form, people, selected, roles)
            require_current_writing_case(request.user, case)
        except ValidationError as error:
            result = None
            form.add_error(None, error)
    page = Paginator(
        _message_rows(_matching(originals, search), 220), PAGE_SIZE
    ).get_page(page_number)
    message_rows = list(page)
    attach_message_dates(case, message_rows)
    visible_ids = {row.pk for row in message_rows}
    selected_rows = [row for row in selected if row.pk not in visible_ids]
    for row in (*selected_rows, *message_rows):
        row.role = roles.get(row.pk, "")
        row.is_context = row.pk == anchor
        row.has_context = _sequence_conversation(row) is not None
        row.preview = row.excerpt[:220]
    first_pk = (
        form.cleaned_data.get("first_writer")
        if submitted
        else (focus.pk if focus else None)
    )
    second_pk = form.cleaned_data.get("second_writer") if submitted else None
    counts = Counter(roles.values())
    people_count = roster.count()
    return render(
        request,
        "text/writer_sequence.html",
        case_context(case, request.user)
        | {
            "form": form,
            "first_person": people.get(first_pk),
            "second_person": people.get(second_pk),
            "page": page,
            "message_rows": message_rows,
            "selected_rows": selected_rows,
            "result": result,
            "name_filter_needed": people_count > MAX_CHOICES,
            "selection_counts": {role: counts[role] for role in ROLES},
            "people_count": people_count,
            "message_limit": MAX_MESSAGES,
            "message_char_limit": MAX_MESSAGE_CHARS,
            "person_char_limit": MAX_PERSON_CHARS,
            "sample_char_limit": MAX_SAMPLE_CHARS,
        },
        status=400 if submitted and form.errors else 200,
    )
