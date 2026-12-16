"""Shared lists and signed edits for people and vehicles."""

from functools import partial
from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.urls import reverse

from cases.permissions import case_context, get_case
from ui.dialogs import form_saved, render_quick_form
from ui.live import render_live
from ui.navigation import list_params, list_query


def filter_fields(queryset, query, *fields):
    """Literal Unicode matching in a record directory's displayed fields."""
    from core.case_search.exact import fold

    condition = Q()
    expressions = {}
    for index, field in enumerate(fields):
        name = f"search_value_{index}"
        expressions[name] = fold(field)
        condition |= Q(**{name + "__contains": query.casefold()})
    return queryset.alias(**expressions).filter(condition)


def list_case_records(request, case_id, model, local_search):
    case = get_case(request.user, case_id)
    params = list_params(request)
    query = params.get("q", "")
    records = model.objects.filter(case=case)
    if query:
        records = local_search(records, query)
    return render_live(
        request,
        f"{model._meta.app_label}/list.html",
        {
            **case_context(case, request.user),
            "page_obj": Paginator(records, 25).get_page(request.GET.get("page")),
            "query": query,
            "list_params": params,
            "list_query": urlencode(params),
        },
        collection=True,
    )


def log_record_change(logger, model, event, case_id, record_id):
    transaction.on_commit(
        partial(
            logger.info,
            "event=%s case_id=%s target=%s/%s",
            event,
            case_id,
            model.__name__,
            record_id,
        )
    )


def edit_case_record(request, case_id, record_id, form_class, log_change):
    model = form_class._meta.model
    name = model._meta.model_name
    latest = None
    with transaction.atomic():
        case = get_case(request.user, case_id, edit=True, lock=request.method == "POST")
        records = model.objects.filter(case=case)
        if request.method == "POST":
            records = records.select_for_update()
        record = get_object_or_404(records, pk=record_id)
        form = form_class(
            request.POST if request.method == "POST" else None, instance=record
        )
        if request.method == "POST" and form.is_valid():
            if form.has_record_changes():
                form.save(commit=False).save(force_update=True)
                log_change(f"{name}_updated", case.pk, record.pk)
            url = reverse(f"{model._meta.app_label}:detail", args=[case.pk, record.pk])
            if query := list_query(request):
                url += f"?{query}"
            return form_saved(request, f"{model.__name__} details saved.", url)
        if form.stale:
            latest = model.objects.get(pk=record.pk, case=case)
            form.refresh_revision()
    return render_quick_form(
        request,
        f"{model._meta.app_label}/form.html",
        {
            **case_context(case, request.user),
            "form": form,
            name: record,
            f"latest_{name}": latest,
            "creating": False,
            "list_query": list_query(request),
        },
        status=form.response_status,
    )
