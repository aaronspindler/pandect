import logging
from functools import partial
from urllib.parse import urlencode

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import OuterRef, Q, Subquery, Value
from django.db.models.deletion import RestrictedError
from django.db.models.functions import Concat
from django.http import QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_safe
from django.views.decorators.vary import vary_on_headers

from cases.deletion import CASCADE_CONFLICT, CaseDeletionBlocked, delete_case_record
from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.catalogue import catalogue_page
from core.evidence.collection import collection_context
from geo.map_navigation import prerequisite_return
from people.forms import PersonDeleteForm, PersonForm
from people.models import Person
from socialmedia.models import SherlockReview
from text.models import WrittenAttribution
from ui.dialogs import form_saved, render_quick_form, render_record, wants_record
from ui.live import render_live
from ui.navigation import list_params, list_query

logger = logging.getLogger("pandect.people")


def _log_person_change(event, case_id, person_id):
    transaction.on_commit(
        partial(
            logger.info,
            "event=%s case_id=%s target=Person/%s",
            event,
            case_id,
            person_id,
        )
    )


@product_login_required
@require_safe
def person_list(request, case_id):
    case = get_case(request.user, case_id)
    params = list_params(request)
    query = params.get("q", "")
    people = Person.objects.filter(case=case)
    from core.case_search.discovery import discover

    results = discover(case, request.user, query, kind="person", records=True)
    if query:
        if results.notice:
            people = (
                people.alias(full_name=Concat("first_name", Value(" "), "last_name"))
                .filter(
                    Q(full_name__icontains=query)
                    | Q(phone_number__icontains=query)
                    | Q(email__icontains=query)
                    | Q(social_accounts__username__icontains=query)
                    | Q(social_accounts__platform__icontains=query)
                )
                .distinct()
            )
        else:
            people = people.filter(pk__in=results.records["person"])
    page = Paginator(people, 25).get_page(request.GET.get("page"))
    return render_live(
        request,
        "people/list.html",
        {
            **case_context(case, request.user),
            "page_obj": page,
            "query": query,
            "search_notice": results.notice,
            "list_params": params,
            "list_query": urlencode(params),
        },
        collection=True,
    )


@product_login_required
@require_safe
@vary_on_headers("X-Pandect-Form")
def person_detail(request, case_id, person_id):
    case = get_case(request.user, case_id)
    person = get_object_or_404(Person, case=case, pk=person_id)
    context = case_context(case, request.user) | {"person": person}
    if wants_record(request):
        return render_record(request, "people/detail.html", context)
    evidence_params = QueryDict(mutable=True)
    evidence_params["person"] = str(person.pk)
    evidence_url = (
        reverse("core:evidence:list", args=[case.pk])
        + "?"
        + evidence_params.urlencode()
    )
    evidence_params["page"] = request.GET.get("evidence_page", "1")
    related_evidence = collection_context(case, evidence_params)
    finding_params = QueryDict(mutable=True)
    finding_params["findings_page"] = request.GET.get("findings_page", "1")
    finding_params["weak"] = request.GET.get("weak", "")
    related_findings = catalogue_page(
        case, finding_params, person=person, page_parameter="findings_page"
    )
    attachment = SherlockReview.objects.filter(
        candidate__social_account_id=OuterRef("pk"),
        candidate__person=person,
        scan__person=person,
        decision="attached",
    )
    return render(
        request,
        "people/detail.html",
        {
            **context,
            "social_accounts": Paginator(
                person.social_accounts.annotate(
                    sherlock_scan_id=Subquery(attachment.values("scan_id")[:1]),
                    sherlock_candidate_id=Subquery(
                        attachment.values("candidate_id")[:1]
                    ),
                ),
                25,
            ).get_page(request.GET.get("account_page")),
            "has_sherlock_scans": person.sherlock_scans.exists(),
            "related_evidence": related_evidence,
            "related_findings": related_findings,
            "related_evidence_url": evidence_url,
            "related_findings_url": reverse("core:analysis:browse", args=[case.pk])
            + "?"
            + urlencode(
                {"person": str(person.pk)}
                | ({"weak": "1"} if related_findings["show_timing_only"] else {})
            ),
            "poi_page": Paginator(person.points_of_interest.all(), 25).get_page(
                request.GET.get("poi_page")
            ),
            "list_query": list_query(request),
        },
    )


@product_login_required
@require_http_methods(["GET", "POST"])
def person_create(request, case_id):
    with transaction.atomic():
        case = get_case(request.user, case_id, edit=True, lock=request.method == "POST")
        person = Person(case=case)
        form = PersonForm(
            request.POST if request.method == "POST" else None, instance=person
        )
        if request.method == "POST" and form.is_valid():
            person = form.save(commit=False)
            person.case = case
            person.save(force_insert=True)
            _log_person_change("person_created", case.pk, person.pk)
            if target := prerequisite_return(request, case, person):
                return form_saved(request, "Person added.", target)
            url = reverse(
                "people:detail", kwargs={"case_id": case.pk, "person_id": person.pk}
            )
            if query := list_query(request):
                url += f"?{query}"
            return form_saved(request, "Person added.", url)
    return render_quick_form(
        request,
        "people/form.html",
        {
            **case_context(case, request.user),
            "form": form,
            "creating": True,
            "resume_url": prerequisite_return(request, case, person),
            "list_query": list_query(request),
        },
        status=400 if request.method == "POST" else 200,
    )


@product_login_required
@require_http_methods(["GET", "POST"])
def person_edit(request, case_id, person_id):
    latest_person = None
    with transaction.atomic():
        case = get_case(request.user, case_id, edit=True, lock=request.method == "POST")
        people = Person.objects.filter(case=case)
        if request.method == "POST":
            people = people.select_for_update()
        person = get_object_or_404(people, pk=person_id)
        form = PersonForm(
            request.POST if request.method == "POST" else None, instance=person
        )
        if request.method == "POST" and form.is_valid():
            if form.has_record_changes():
                form.save(commit=False).save(force_update=True)
                _log_person_change("person_updated", case.pk, person.pk)
            url = reverse(
                "people:detail", kwargs={"case_id": case.pk, "person_id": person.pk}
            )
            if query := list_query(request):
                url += f"?{query}"
            return form_saved(request, "Person details saved.", url)
        if form.stale:
            latest_person = Person.objects.get(pk=person.pk, case=case)
            form.refresh_revision()
    return render_quick_form(
        request,
        "people/form.html",
        {
            **case_context(case, request.user),
            "form": form,
            "person": person,
            "latest_person": latest_person,
            "creating": False,
            "list_query": list_query(request),
        },
        status=form.response_status,
    )


@product_login_required
@require_http_methods(["GET", "POST"])
def person_delete(request, case_id, person_id):
    with transaction.atomic():
        case = get_case(
            request.user, case_id, owner=True, lock=request.method == "POST"
        )
        people = Person.objects.filter(case=case)
        if request.method == "POST":
            people = people.select_for_update()
        person = get_object_or_404(people, pk=person_id)
        evidence_filters = QueryDict(mutable=True)
        evidence_filters.update({"person": str(person.pk), "state": "all"})
        related = collection_context(case, evidence_filters)
        assignments = (
            WrittenAttribution.objects.filter(case=case, person=person)
            .filter(
                Q(text_evidence__case=case)
                | Q(
                    passage__case=case,
                    passage__result__case=case,
                    passage__result__run__case=case,
                )
            )
            .select_related("text_evidence", "passage")
            .defer("text_evidence__body", "passage__text")
            .order_by("-updated_at", "pk")
        )
        writing = Paginator(assignments, 25).get_page(request.GET.get("writing_page"))
        blocked = bool(related["rows"] or writing)
        form = (
            None
            if blocked
            else PersonDeleteForm(
                request.POST if request.method == "POST" else None, person=person
            )
        )
        if request.method == "POST" and form and form.is_valid():
            try:
                delete_case_record(person, case.pk)
            except CaseDeletionBlocked:
                form.add_error(None, CASCADE_CONFLICT)
            except RestrictedError:
                form.add_error(
                    None,
                    "A retained record still links to this person. "
                    "Review their evidence and writing attributions.",
                )
            else:
                _log_person_change("person_deleted", case.pk, person_id)
                messages.success(request, "Person record deleted.")
                url = reverse("people:list", kwargs={"case_id": case.pk})
                if query := list_query(request):
                    url += f"?{query}"
                return redirect(url)
    return render(
        request,
        "people/delete.html",
        {
            **case_context(case, request.user),
            "person": person,
            "form": form,
            "related": related,
            "writing": writing,
            "list_query": list_query(request),
        },
        status=409 if form and form.stale else 400 if request.method == "POST" else 200,
    )
