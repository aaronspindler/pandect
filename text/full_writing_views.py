"""Set up a case-wide writing search from pasted or retained originals."""

from uuid import UUID, uuid4, uuid5

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import (
    Case,
    Exists,
    F,
    OuterRef,
    Q,
    Subquery,
    TextField,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Least, Substr
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.errors import AnalysisError, error_message
from core.analysis.navigation import finding_url
from core.analysis.services import case_run, start_run
from people.choices import set_record_choices
from people.models import Person
from text.analysis.attributed_sources import (
    MAX_WRITING_MESSAGES,
    confirmed_writing_originals,
)
from text.analysis.contact_search import MAX_SAMPLE_CHARACTERS
from text.analysis.full_writing_search import OPERATION, SCOPE_VERSION
from text.analysis.written_communication import (
    eligible_writing_attributions,
    eligible_written_passages,
    get_writing_source,
    recorded_writing_reference,
)
from text.writing_requests import start_full_writing_search

PAGE_SIZE = 25
SOURCE_KINDS = ("message", "passage")
SAMPLE_KINDS = (*SOURCE_KINDS, "recorded")
ORIGIN_KINDS = (*SAMPLE_KINDS, "source-text", "source-passage")


@product_login_required
@require_POST
def inspect_ranked_writer(request, case_id, run_id, person_id):
    case = get_case(request.user, case_id, edit=True)
    try:
        run, _ = start_run(
            request.user,
            case.pk,
            "pair_authorship",
            [],
            parameters={"ranking_run_id": str(run_id), "candidate_id": str(person_id)},
            submission_id=uuid5(run_id, str(person_id)),
        )
    except (AnalysisError, ValidationError) as error:
        message = (
            error_message(error.code)
            if isinstance(error, AnalysisError)
            else error.messages[0]
        )
        messages.error(request, message)
        return redirect("core:analysis:detail", case.pk, run_id)
    return redirect("core:analysis:detail", case.pk, run.pk)


class CaseWritingForm(forms.Form):
    sample = forms.CharField(
        label="Paste writing",
        required=False,
        strip=False,
        max_length=MAX_SAMPLE_CHARACTERS,
        widget=forms.Textarea(attrs={"rows": 7, "autocomplete": "off"}),
        help_text=(
            "Include only the questioned writer’s words. "
            "For a sequence, put each message on its own line. "
            "Authorized case members can reopen this exact text from the saved report."
        ),
    )
    kind = forms.ChoiceField(
        label="Source type",
        choices=(("message", "Original messages"), ("passage", "Attributed passages")),
        initial="message",
    )
    author = forms.ModelChoiceField(
        label="Recorded or confirmed writer",
        queryset=Person.objects.none(),
        required=False,
        empty_label="All case people",
    )
    q = forms.CharField(label="Find case writing", required=False, max_length=160)
    origin = forms.CharField(
        label="Context for pasted text", required=False, max_length=60
    )
    rule_out = forms.ModelMultipleChoiceField(
        label="People to leave out",
        queryset=Person.objects.none(),
        required=False,
        widget=forms.SelectMultiple(attrs={"size": 6}),
        help_text="Only this search skips these people.",
    )
    submission_id = forms.UUIDField(initial=uuid4, widget=forms.HiddenInput)

    def __init__(self, *args, roster, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("author", "rule_out"):
            set_record_choices(self.fields[name], roster)


def _source_key(value, allowed):
    kind, separator, identifier = value.partition(":")
    if kind not in allowed or not separator:
        raise ValidationError("Choose writing from this case.")
    try:
        return kind, UUID(identifier)
    except ValueError:
        raise ValidationError("Choose writing from this case.") from None


def _key(kind, identifier):
    return f"{kind}:{identifier}"


def _source_rows(case, kind, *, query="", author=None, identifiers=None):
    if kind == "message":
        rows = confirmed_writing_originals(case).filter(voice_note__isnull=True)
        if author:
            rows = rows.filter(sender=author)
        if query:
            rows = rows.filter(Q(title__icontains=query) | Q(body__icontains=query))
        rows = (
            rows.select_related("sender")
            .defer("body")
            .annotate(preview=Substr("body", 1, 180))
            .order_by(F("occurred_at").desc(nulls_last=True), "pk")
        )
    else:
        rows = eligible_writing_attributions(case)
        if author:
            rows = rows.filter(person=author)
        if query:
            rows = rows.filter(
                Q(text_evidence__title__icontains=query)
                | Q(passage__text__icontains=query)
                | Q(text_evidence__body__icontains=query)
            )
        passage = (
            eligible_written_passages(case).filter(pk=OuterRef("passage_id")).order_by()
        )
        length = Least(F("end") - F("start"), Value(180))
        rows = (
            rows.select_related("person")
            .annotate(
                source_title=Coalesce(
                    F("text_evidence__title"),
                    Subquery(passage.values("source_title")[:1]),
                ),
                email=Exists(passage.filter(source_filename__iendswith=".eml")),
                run_id=F("passage__result__run_id"),
                item_index=F("passage__item_index"),
            )
            .annotate(
                # Email offsets are into the exact body after its header block.
                preview=Case(
                    When(
                        text_evidence__isnull=False,
                        then=Substr("text_evidence__body", F("start") + 1, length),
                    ),
                    When(
                        email=False,
                        then=Substr("passage__text", F("start") + 1, length),
                    ),
                    default=Value(""),
                    output_field=TextField(),
                )
            )
            .order_by("-created_at", "pk")
        )
    return rows.filter(pk__in=identifiers) if identifiers is not None else rows


def _display_row(case, kind, row):
    if kind == "message":
        return {
            "key": _key(kind, row.pk),
            "title": row.title,
            "writer": row.sender,
            "excerpt": row.preview,
            "url": reverse(
                "core:evidence:detail", args=[case.pk, "text-message", row.pk]
            ),
        }
    url = (
        reverse("core:evidence:detail", args=[case.pk, "text", row.text_evidence_id])
        if row.text_evidence_id
        else finding_url(case.pk, row.run_id, row.item_index)
    )
    return {
        "key": _key(kind, row.pk),
        "title": row.source_title,
        "writer": row.person,
        "excerpt": row.preview,
        "url": url,
        "confirmed": row.confirmed,
    }


def _selected_sources(case, data, form):
    retained = data.get("retained", "")
    values = data.getlist("sources")
    if retained:
        values += retained.split(",", MAX_WRITING_MESSAGES)
    if len(values) > MAX_WRITING_MESSAGES:
        form.add_error(None, f"Choose up to {MAX_WRITING_MESSAGES:,} originals.")
        return set()
    try:
        selected = {_source_key(value, SAMPLE_KINDS) for value in values}
    except ValidationError as error:
        form.add_error(None, error)
        return set()
    available = {choice for choice in selected if choice[0] == "recorded"}
    for kind in SOURCE_KINDS:
        ids = [identifier for source, identifier in selected if source == kind]
        if ids:
            rows = _source_rows(case, kind, identifiers=ids).order_by()
            available.update((kind, pk) for pk in rows.values_list("pk", flat=True))
    if available != selected:
        form.add_error(
            None, "Some selected writing is unavailable. Review the selection."
        )
    return available


def _recorded_sources(case, selected, form):
    references = {}
    for kind, pk in sorted(selected):
        if kind != "recorded":
            continue
        try:
            source = get_writing_source(case, "passage", pk)
            reference = recorded_writing_reference(case, source)
        except Http404:
            reference = None
        if reference is None:
            if not form.is_bound:
                raise Http404("The recorded email is no longer available.")
            form.add_error(
                None, "A selected email is unavailable. Review the selection."
            )
        else:
            references[(kind, pk)] = reference
    return references


def _resolve_origin(case, value):
    kind, identifier = _source_key(value, ORIGIN_KINDS)
    if kind.startswith("source-") or kind == "recorded":
        source = get_writing_source(
            case,
            "passage" if kind == "recorded" else kind.removeprefix("source-"),
            identifier,
        )
        return (
            {
                "key": _key(kind, identifier),
                "title": source.title,
            },
            None,
            (source.kind, source.id),
        )
    row = _source_rows(case, kind, identifiers=[identifier]).first()
    if row is None:
        raise ValidationError("Choose an available source from this case.")
    if kind == "message":
        return _display_row(case, kind, row), identifier, None
    return (
        _display_row(case, kind, row),
        None,
        (
            ("text", row.text_evidence_id)
            if row.text_evidence_id
            else ("passage", row.passage_id)
        ),
    )


def _setup_action(case, request, form, action):
    form.is_valid()
    selected = _selected_sources(case, request.POST, form)
    if action not in {"analyze", "browse", "previous", "next", "review"}:
        form.add_error(None, "Choose an action on this page.")
    return selected


def _prior_search(case, value, requested_exclusions):
    try:
        run = case_run(case, UUID(value))
        scope = run.parameters["writing_scope"]
        if run.operation != OPERATION or scope["version"] != SCOPE_VERSION:
            raise ValueError
        if scope.get("contact_id"):
            # The conversation and person views preserve the outgoing scope.
            raise ValueError
        initial = {
            "sample": scope["pasted_text"],
            "rule_out": [
                *scope["ruled_out_ids"],
                *(UUID(identifier) for identifier in requested_exclusions),
            ],
        }
        if message := scope.get("origin_message_id"):
            initial["origin"] = _key("message", message)
        if source := scope.get("origin_source"):
            initial["origin"] = _key(f"source-{source[0]}", source[1])
        samples = run.inputs[: scope["sample_count"]]
        recorded = {
            UUID(row["written"]["source_id"]): row["written"]["attribution_id"]
            for row in samples
            if row.get("written") and not row["written"]["explicit"]
        }
        passages = {
            UUID(identifier)
            for identifier in set(scope.get("passage_ids", [])) - set(recorded.values())
        }
        messages = {
            UUID(row["evidence_id"]) for row in samples if row["kind"] == "text-message"
        }
    except KeyError, TypeError, ValueError:
        raise Http404("Writing search unavailable.") from None
    for kind, selected in (("message", messages), ("passage", passages)):
        if selected and _source_rows(case, kind, identifiers=selected).count() != len(
            selected
        ):
            raise Http404("The saved writing selection is no longer available.")
    if passages and not messages:
        initial["kind"] = "passage"
    return initial, {
        (kind, pk)
        for kind, rows in (
            ("message", messages),
            ("passage", passages),
            ("recorded", recorded),
        )
        for pk in rows
    }


@product_login_required
@require_http_methods(["GET", "HEAD", "POST"])
@sensitive_post_parameters()
def case_writing_search(request, case_id):
    case = get_case(request.user, case_id, edit=True)
    roster = Person.objects.filter(case=case).only(
        "id", "first_name", "last_name", "phone_number", "email"
    )
    submitted = request.method == "POST"
    initial = {"origin": request.GET.get("origin", "")}
    selected = set()
    if not submitted and "from_run" in request.GET:
        initial, selected = _prior_search(
            case, request.GET["from_run"], request.GET.getlist("rule_out")
        )
        initial["rule_out"] = list(
            roster.filter(pk__in=initial["rule_out"]).values_list("pk", flat=True)
        )
    elif not submitted and "recorded" in request.GET:
        try:
            selected = {("recorded", UUID(request.GET["recorded"]))}
        except ValueError:
            raise Http404("Writing source unavailable.") from None
    form = CaseWritingForm(
        request.POST if submitted else None, initial=initial, roster=roster
    )
    action = request.POST.get("action", "analyze") if submitted else ""
    if submitted:
        selected = _setup_action(case, request, form, action)
    recorded = _recorded_sources(case, selected, form)
    selected = {
        choice for choice in selected if choice[0] != "recorded"
    } | recorded.keys()
    data = form.cleaned_data if submitted else {}
    origin, origin_message, origin_source = None, None, None
    if value := (data.get("origin", "") if submitted else initial.get("origin", "")):
        try:
            origin, origin_message, origin_source = _resolve_origin(case, value)
        except ValidationError, Http404:
            if not submitted:
                raise Http404("Writing source unavailable.") from None
            form.add_error("origin", "Choose an available source from this case.")

    if action == "analyze" and form.is_valid():
        sample = data["sample"]
        if bool(sample.strip()) == bool(selected):
            form.add_error(None, "Paste writing or select original case sources.")
        elif not sample.strip() and origin:
            form.add_error(
                "origin", "Use the pasted text context only with pasted writing."
            )
        else:
            try:
                run, created = start_full_writing_search(
                    request.user,
                    case.pk,
                    message_ids=sorted(
                        pk for kind, pk in selected if kind == "message"
                    ),
                    passage_ids=sorted(
                        [pk for kind, pk in selected if kind == "passage"]
                        + [reference.attribution_id for reference in recorded.values()]
                    ),
                    pasted_text=sample if sample.strip() else "",
                    origin_message_id=origin_message,
                    origin_source=origin_source,
                    ruled_out_ids=[person.pk for person in data["rule_out"]],
                    submission_id=data["submission_id"],
                )
            except ValidationError as error:
                form.add_error(None, error)
            except AnalysisError as error:
                form.add_error(None, error_message(error.code))
            else:
                messages.success(
                    request,
                    "Writing search queued."
                    if created
                    else "This writing search was already queued.",
                )
                return redirect("core:analysis:detail", case.pk, run.pk)

    kind = data.get("kind", initial.get("kind", "message"))
    reviewing = (
        (not submitted and bool(selected))
        or (action == "review")
        or (
            action in {"previous", "next", "analyze"}
            and request.POST.get("reviewing") == "1"
        )
    )
    page_number = 1
    if action in {"previous", "next", "analyze"}:
        try:
            page_number = (
                int(request.POST.get("page", 1))
                + (action == "next")
                - (action == "previous")
            )
        except ValueError:
            form.add_error(None, "Choose an available source page.")
    page = Paginator(
        _source_rows(
            case,
            kind,
            query="" if reviewing else data.get("q", ""),
            author=None if reviewing else data.get("author"),
            identifiers=[pk for source, pk in selected if kind == source]
            if reviewing
            else None,
        ),
        PAGE_SIZE,
    ).get_page(max(1, page_number))
    visible = {(kind, row.pk) for row in page}
    visible.update(recorded)
    page.object_list = [_display_row(case, kind, row) for row in page]
    selected_keys = {_key(*choice) for choice in selected}
    people = roster.in_bulk(reference.person_id for reference in recorded.values())
    return render(
        request,
        "text/case_writing_search.html",
        case_context(case, request.user)
        | {
            "form": form,
            "page": page,
            "recorded": [
                {
                    "key": _key(*choice),
                    "title": reference.source.title,
                    "writer": people.get(reference.person_id),
                    "url": reference.source.passage_url,
                }
                for choice, reference in recorded.items()
            ],
            "origin": origin,
            "retained": ",".join(
                sorted(_key(*choice) for choice in selected - visible)
            ),
            "selected_keys": selected_keys,
            "reviewing": reviewing,
            "picker_open": bool(
                selected or origin or action in {"browse", "previous", "next", "review"}
            ),
        },
        status=400 if form.errors else 200,
    )
