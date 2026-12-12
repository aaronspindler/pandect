"""Select one contact's outgoing writing for a search across the case."""

from uuid import UUID, uuid4

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, F, Q, Window
from django.db.models.functions import RowNumber, Substr
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.errors import AnalysisError, error_message
from core.analysis.services import case_run
from core.evidence.navigation import collection_return_params
from core.evidence.queries import scoped_evidence
from core.evidence.source_clocks import attach_message_dates
from people.choices import set_record_choices
from people.models import Person
from phone.conversation_analysis import CONTEXT_PARAMETERS
from text.analysis.attributed_sources import (
    MAX_WRITING_MESSAGES,
    confirmed_writing_originals,
)
from text.analysis.contact_search import OPERATION as LEGACY_CONTACT_SEARCH
from text.analysis.full_writing_search import OPERATION as FULL_WRITING_SEARCH
from text.analysis.full_writing_search import start_full_writing_search
from text.analysis.shared import spread_indices
from ui.navigation import list_params

PAGE_SIZE = 25


class ContactSearchForm(forms.Form):
    mode = forms.ChoiceField(
        label="Messages to analyze",
        choices=(
            ("all", "All outgoing messages"),
            ("selected", "Selected messages only"),
        ),
        initial="all",
        widget=forms.RadioSelect,
    )
    message_count = forms.IntegerField(
        label="Number of messages to preview",
        min_value=1,
        max_value=MAX_WRITING_MESSAGES,
        required=False,
        help_text="Preview this many messages spread across the writing history.",
    )
    q = forms.CharField(label="Find messages", max_length=160, required=False)
    rule_out = forms.ModelMultipleChoiceField(
        label="People to leave out",
        queryset=Person.objects.none(),
        required=False,
        widget=forms.SelectMultiple(attrs={"size": 6}),
        help_text=(
            "Only this search skips these people. Use Control or Command "
            "to select or deselect individual names."
        ),
    )
    submission_id = forms.UUIDField(initial=uuid4, widget=forms.HiddenInput)


def _counts(messages):
    return dict(
        messages.order_by()
        .values("sender_id")
        .annotate(total=Count("pk"))
        .values_list("sender_id", "total")
    )


def _selected(form, eligible):
    # The browser posts one checkbox per visible message and one compact list
    # of off-page selections. Validate the complete set against this sender.
    retained = form.data.get("retained", "")
    values = form.data.getlist("selected")
    if retained:
        values += retained.split(",", MAX_WRITING_MESSAGES)
    if len(values) > MAX_WRITING_MESSAGES:
        raise ValidationError(f"Choose up to {MAX_WRITING_MESSAGES:,} messages.")
    try:
        ids = {UUID(value) for value in values}
    except ValueError:
        raise ValidationError(
            "Choose messages from this contact’s outgoing writing."
        ) from None
    current = set(eligible.filter(pk__in=ids).values_list("pk", flat=True))
    if current != ids:
        form.add_error(
            None, "Unavailable messages were removed. Review the remaining selection."
        )
    return current


def _spread_selection(eligible, count, total):
    if count is None:
        raise ValidationError("Enter a message count to preview.")
    if count > total:
        raise ValidationError(f"Choose no more than {total:,} eligible messages.")
    # Sample evenly spaced positions, including the first and last originals.
    # A single-message preview uses the middle. Undated originals sort last.
    positions = [index + 1 for index in spread_indices(total, count)]
    selected = set(
        eligible.order_by()
        .alias(
            writing_position=Window(
                RowNumber(),
                order_by=[F("occurred_at").asc(nulls_last=True), F("pk").asc()],
            )
        )
        .filter(writing_position__in=positions)
        .values_list("pk", flat=True)
    )
    if len(selected) != count:
        raise ValidationError("Eligible messages changed. Preview the count again.")
    return selected


def _picker_page(eligible, query, selected, reviewing, number):
    rows = eligible
    if reviewing:
        rows = rows.filter(pk__in=selected)
    elif query:
        rows = rows.filter(Q(body__icontains=query) | Q(title__icontains=query))
    rows = (
        rows.select_related("recipient")
        .defer("body")
        .annotate(preview=Substr("body", 1, 220))
        .order_by(F("occurred_at").desc(nulls_last=True), "pk")
    )
    page = Paginator(rows, PAGE_SIZE).get_page(number)
    page.object_list = list(page.object_list)
    for row in page.object_list:
        row.chosen = row.pk in selected
    return page


def _prior_selection(case, contact, peer, run_id, eligible):
    try:
        run_id = UUID(run_id)
    except ValueError:
        raise Http404("Writing search unavailable.") from None
    run = case_run(case, run_id)
    scope = run.parameters.get("writing_scope", {})
    if (
        run.operation not in {LEGACY_CONTACT_SEARCH, FULL_WRITING_SEARCH}
        or scope.get("contact_id") != str(contact.pk)
        or scope.get("peer_id") != (str(peer.pk) if peer else None)
    ):
        raise Http404("Writing search unavailable.")
    selected = {UUID(row["evidence_id"]) for row in run.inputs[: scope["sample_count"]]}
    if eligible.filter(pk__in=selected).count() != len(selected):
        raise Http404("The saved message selection is no longer available.")
    return selected, scope.get("ruled_out_ids", [])


@product_login_required
@require_http_methods(["GET", "HEAD", "POST"])
@sensitive_post_parameters()
def contact_search(
    request, case_id, *, person_id=None, first_person_id=None, second_person_id=None
):
    case = get_case(request.user, case_id, edit=True)
    roster = Person.objects.filter(case=case)
    all_rows = scoped_evidence(case, "text-message").filter(
        is_archived=False, voice_note__isnull=True
    )
    eligible = confirmed_writing_originals(case).filter(voice_note__isnull=True)
    context = case_context(case, request.user)
    peer = None
    initial_message = None
    if person_id is not None:
        contact = get_object_or_404(roster, pk=person_id)
        back_url = reverse(
            "people:writing_style",
            args=[case.pk, contact.pk],
            query=list_params(request),
        )
        all_rows = all_rows.filter(sender=contact)
        eligible = eligible.filter(sender=contact)
        if "message" in request.GET:
            try:
                message_id = UUID(request.GET["message"])
            except ValueError:
                raise Http404("Message not available.") from None
            initial_message = get_object_or_404(
                eligible.values_list("pk", flat=True), pk=message_id
            )
            back_url = reverse(
                "core:evidence:detail",
                args=[case.pk, "text-message", initial_message],
                query=collection_return_params(request.GET),
            )
            context["back_to_message"] = True
        total, count = all_rows.count(), eligible.count()
    else:
        pair = sorted({first_person_id, second_person_id})
        people = roster.in_bulk(pair)
        if len(people) != len(pair):
            raise Http404
        side = Q(sender_id=first_person_id, recipient_id=second_person_id)
        side |= Q(sender_id=second_person_id, recipient_id=first_person_id)
        eligible = eligible.filter(side)
        totals, counts = _counts(all_rows.filter(side)), _counts(eligible)
        args = [case.pk, first_person_id, second_person_id]
        origin = {
            key: request.GET[key]
            for key in (*CONTEXT_PARAMETERS, "focus", "tab", "instance", "day")
            if key != "source_return" and request.GET.get(key)
        }
        back_url = reverse("phone:conversation_detail", args=args, query=origin)
        context["contacts"] = [
            {
                "person": people[pk],
                "count": counts.get(pk, 0),
                "total": totals.get(pk, 0),
                "url": reverse(
                    "phone:conversation_writing_search",
                    args=args,
                    query=origin | {"sender": pk},
                ),
            }
            for pk in pair
        ]
        if "sender" not in request.GET:
            return render(
                request,
                "text/contact_search.html",
                context | {"back_url": back_url},
                status=400 if request.method == "POST" else 200,
            )
        try:
            contact = people[UUID(request.GET["sender"])]
        except ValueError, KeyError:
            raise Http404("Contact is not in this conversation.") from None
        peer = people[
            second_person_id if contact.pk == first_person_id else first_person_id
        ]
        eligible = eligible.filter(sender=contact)
        total, count = totals.get(contact.pk, 0), counts.get(contact.pk, 0)

    submitted = request.method == "POST"
    data = request.POST.copy() if submitted else None
    action = request.POST.get("action", "analyze") if submitted else ""
    if action in {"clear", "preview_count"}:
        data["q"] = ""
    selected = {initial_message} if initial_message and not submitted else set()
    prior_rule_out = []
    if not submitted and "from_run" in request.GET:
        if initial_message:
            raise Http404("Choose one writing sample.")
        selected, prior_rule_out = _prior_selection(
            case, contact, peer, request.GET["from_run"], eligible
        )
    form = ContactSearchForm(data, initial={"mode": "selected"} if selected else {})
    form.fields["message_count"].widget.attrs["max"] = min(count, MAX_WRITING_MESSAGES)
    set_record_choices(
        form.fields["rule_out"],
        roster.exclude(pk=contact.pk).only(
            "pk", "first_name", "last_name", "phone_number", "email"
        ),
    )
    if not submitted:
        field = form.fields["rule_out"]
        try:
            requested = field.clean(request.GET.getlist("rule_out"))
        except ValidationError:
            raise Http404("Ruled-out person unavailable.") from None
        retained = field.queryset.filter(pk__in=prior_rule_out).values_list(
            "pk", flat=True
        )
        form.initial["rule_out"] = sorted(
            set(retained).union(person.pk for person in requested)
        )
    reviewing = bool(selected)
    page_number = 1
    query = ""
    if submitted:
        form.is_valid()
        if action not in {
            "analyze",
            "search",
            "previous",
            "next",
            "review",
            "clear",
            "preview_count",
        }:
            form.add_error(None, "Choose an action on this page.")
        reviewing = action == "review" or (
            action in {"previous", "next", "analyze"}
            and request.POST.get("reviewing") == "1"
        )
        if action == "preview_count" and form.is_valid():
            try:
                selected = _spread_selection(
                    eligible, form.cleaned_data["message_count"], count
                )
            except ValidationError as error:
                form.add_error("message_count", error)
            else:
                data["mode"] = "selected"
                data["message_count"] = ""
                reviewing = True
        if not selected:
            try:
                selected = _selected(form, eligible)
            except ValidationError as error:
                form.add_error(None, error)
        if (
            action == "analyze"
            and form.is_valid()
            and form.cleaned_data["message_count"] is not None
        ):
            form.add_error(
                "message_count", "Preview or clear the count before running."
            )
        query = form.cleaned_data.get("q", "")
        if action in {"previous", "next", "analyze"}:
            try:
                page_number = max(
                    1,
                    int(request.POST.get("page", 1))
                    + (action == "next")
                    - (action == "previous"),
                )
            except ValueError:
                form.add_error(None, "Choose an available message page.")
        if action == "analyze" and form.is_valid():
            only_selected = form.cleaned_data["mode"] == "selected"
            try:
                if only_selected and not selected:
                    raise ValidationError(
                        "Select at least one outgoing message to analyze."
                    )
                run, created = start_full_writing_search(
                    request.user,
                    case.pk,
                    contact_id=contact.pk,
                    peer_id=peer.pk if peer else None,
                    message_ids=sorted(selected) if only_selected else None,
                    ruled_out_ids=[
                        person.pk for person in form.cleaned_data["rule_out"]
                    ],
                    submission_id=form.cleaned_data["submission_id"],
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

    page = _picker_page(eligible, query, selected, reviewing, page_number)
    attach_message_dates(case, page.object_list)
    hidden_ids = selected.difference(row.pk for row in page.object_list)
    return render(
        request,
        "text/contact_search.html",
        context
        | {
            "back_url": back_url,
            "contact": contact,
            "other_person": peer,
            "form": form,
            "page": page,
            "sample_count": count,
            "unavailable_count": total - count,
            "selected_count": len(selected),
            "retained": ",".join(map(str, sorted(hidden_ids))),
            "reviewing": reviewing,
            "message_limit": MAX_WRITING_MESSAGES,
        },
        status=400 if submitted and form.errors else 200,
    )
