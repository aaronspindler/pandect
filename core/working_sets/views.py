"""Ordered case reading lists with exact, rechecked source references."""

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Value
from django.db.models.functions import Lower
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.catalogue import raw_finding_item
from core.analysis.errors import AnalysisError
from core.analysis.important import finding_target
from core.analysis.source_resolution import SourceResolutionCache
from core.evidence.citation_navigation import citation_link
from core.evidence.queries import active_at_cutoff, scoped_evidence
from core.evidence.types import FILE_KINDS
from core.important.navigation import page_number
from core.important.services import evidence_target
from core.models import AnalysisResult, SavedSelection
from phone.presentation import message_labels

PER_PAGE = 20


class NameForm(forms.Form):
    name = forms.CharField(label="Working set name", max_length=160)

    def __init__(self, sets, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sets = sets

    def clean_name(self):
        name = self.cleaned_data["name"]
        if (
            self.sets.alias(lower_name=Lower("name"))
            .filter(lower_name=Lower(Value(name)))
            .exists()
        ):
            raise forms.ValidationError("Choose a different name for this working set.")
        return name


def _target(case, member):
    if "source" in member:
        source = member["source"]
        kind = source["kind"]
        fields = ("title", "case_id", "file") if kind in FILE_KINDS else ("title",)
        item = get_object_or_404(
            active_at_cutoff(scoped_evidence(case, kind), kind, None).only(*fields),
            pk=source["evidence_id"],
        )
        try:
            SourceResolutionCache(case).require_file(item)
        except AnalysisError:
            raise Http404("Original unavailable.") from None
        title = None
        if kind == "text-message":
            title = message_labels(case, [item.pk]).get(item.pk)
        return evidence_target(case, kind, item, title=title)

    index = member["item_index"]
    if not 0 <= index <= 2**31 - 1:
        raise Http404
    result = get_object_or_404(
        AnalysisResult.objects.select_related("run__previous_run")
        .defer(
            "data",
            "provenance",
            "run__previous_run__inputs",
            "run__previous_run__parameters",
        )
        .annotate(item_index=Value(index), raw_item=raw_finding_item("data")),
        case=case,
        run__case=case,
        pk=member["result_id"],
    )
    if not isinstance(result.raw_item, dict):
        raise Http404
    cache = SourceResolutionCache(case, active_only=True, through=timezone.now())
    return finding_target(case, result, index, finding=result.raw_item, cache=cache)


def _url(group, position=1):
    return reverse(
        "core:working_sets:detail",
        args=[group.case_id, group.pk],
        query={"page": (position - 1) // PER_PAGE + 1} if position > PER_PAGE else None,
        fragment=f"member-{position}" if group.members else None,
    )


def _save(group, actor):
    group.updated_by = actor
    group.revision += 1
    group.save()


@product_login_required
@require_http_methods(["GET", "HEAD", "POST"])
@transaction.atomic
def index(
    request, case_id, *, kind=None, evidence_id=None, result_id=None, item_index=None
):
    writing = request.method == "POST"
    adding = evidence_id is not None or result_id is not None
    case = get_case(request.user, case_id, edit=writing or adding, lock=writing)
    sets = SavedSelection.objects.filter(case=case, working_set=True)
    member = target = None
    if adding:
        member = (
            {"source": {"kind": kind, "evidence_id": str(evidence_id)}}
            if evidence_id
            else {"result_id": str(result_id), "item_index": item_index}
        )
        target = _target(case, member)
    form = NameForm(sets, request.POST if "create" in request.POST else None)
    status = 200
    if writing:
        if "add" in request.POST and adding:
            try:
                group = get_object_or_404(sets, pk=request.POST["add"])
            except ValidationError:
                raise Http404 from None
            # An append merges with the latest order under the case lock.
            if member in group.members:
                messages.info(request, "Already in this working set.")
                return redirect(_url(group, group.members.index(member) + 1))
            if len(group.members) < SavedSelection.MAX_MEMBERS:
                group.members.append(member)
                _save(group, request.user)
                messages.success(request, "Added to working set.")
                return redirect(_url(group, len(group.members)))
            status = 409
            messages.error(request, "This working set is full. Choose another set.")
        elif "create" not in request.POST:
            return HttpResponseBadRequest("Choose a working set action.")
        elif form.is_valid():
            group = sets.create(
                case=case,
                working_set=True,
                name=form.cleaned_data["name"],
                members=[member] if adding else [],
                created_by=request.user,
                updated_by=request.user,
            )
            messages.success(request, "Working set created.")
            return redirect(_url(group))
        else:
            status = 400

    page = Paginator(
        sets.select_related("updated_by__historical_attribution"), PER_PAGE
    ).get_page(page_number(request.GET.get("page", "")))
    return render(
        request,
        "core/working_sets/list.html",
        case_context(case, request.user)
        | {"form": form, "page": page, "member": member, "target": target},
        status=status,
    )


def _rows(case, group, page):
    for position, member in enumerate(page, page.start_index()):
        try:
            target = _target(case, member)
        except Http404:
            target = None
        else:
            for key in ("url", "original_url"):
                if key in target:
                    target[key] = citation_link(
                        target[key],
                        _url(group, position),
                        case.pk,
                        "Back to working set",
                    )
        yield {"position": position, "target": target}


@product_login_required
@require_http_methods(["GET", "HEAD", "POST"])
@transaction.atomic
def detail(request, case_id, set_id):
    writing = request.method == "POST"
    case = get_case(request.user, case_id, edit=writing, lock=writing)
    sets = SavedSelection.objects.filter(case=case, working_set=True)
    group = get_object_or_404(sets, pk=set_id)
    data = request.POST
    action = data.get("action")
    form = NameForm(
        sets.exclude(pk=set_id),
        data if action == "rename" else None,
        initial={"name": group.name},
    )
    status = 200
    if writing:
        if data.get("revision") != str(group.revision):
            status = 409
            messages.error(
                request,
                "This working set changed. Review the current order and try again.",
            )
        elif action == "delete" and data.get("confirm") == "on":
            group.delete()
            messages.success(request, "Working set removed. Its sources are unchanged.")
            return redirect("core:working_sets:list", case.pk)
        elif action == "rename":
            if form.is_valid():
                group.name = form.cleaned_data["name"]
                _save(group, request.user)
                messages.success(request, "Working set renamed.")
                return redirect("core:working_sets:detail", case.pk, group.pk)
            status = 400
        elif action in {"up", "down", "remove"}:
            position = page_number(data.get("position", ""))
            destination = position + {"up": -1, "down": 1, "remove": 0}[action]
            if (
                str(position) != data.get("position")
                or not 1 <= position <= len(group.members)
                or not 1 <= destination <= len(group.members)
            ):
                return HttpResponseBadRequest("Choose a valid position.")
            member = group.members.pop(position - 1)
            if action != "remove":
                group.members.insert(destination - 1, member)
            _save(group, request.user)
            messages.success(
                request,
                "Item removed from set." if action == "remove" else "Order saved.",
            )
            return redirect(_url(group, max(1, min(destination, len(group.members)))))
        else:
            return HttpResponseBadRequest("Confirm the working set action.")

    page = Paginator(group.members, PER_PAGE).get_page(
        page_number(request.GET.get("page", ""))
    )
    return render(
        request,
        "core/working_sets/detail.html",
        case_context(case, request.user)
        | {
            "group": group,
            "form": form,
            "page": page,
            "rows": _rows(case, group, page),
        },
        status=status,
    )
