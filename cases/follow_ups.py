"""Confirmed evidence gaps and their case-local handoffs."""

from uuid import uuid4
from zoneinfo import ZoneInfo

from allauth.account.models import EmailAddress
from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from config.access import product_login_required
from core.analysis.important import retained_finding_target
from core.evidence.citation_navigation import citation_link
from core.evidence.packet import (
    available_originals,
    packet_refs,
    packet_sources,
    pick_sources,
    signed_packet_refs,
)
from core.evidence.types import KIND_LABELS

from .models import FollowUp, FollowUpChange
from .permissions import case_context, get_case, get_case_for_verified_user

SALT = "cases.follow-up.v1"


def _eligible(case):
    editors = case.memberships.filter(role="editor").values("user_id")
    verified = EmailAddress.objects.filter(verified=True).values("user_id")
    return (
        get_user_model()
        .objects.filter(
            Q(pk=case.owner_id) | Q(pk__in=editors), is_active=True, pk__in=verified
        )
        .order_by("username")
    )


class AssignmentForm(forms.Form):
    assignee = forms.ModelChoiceField(queryset=None, label="Assign to")
    due_on = forms.DateField(
        required=False,
        label="Due date",
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )

    def __init__(self, case, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["assignee"].queryset = _eligible(case)
        zone = case.reporting_timezone or "UTC"
        self.fields["due_on"].help_text = f"Use the case reporting date ({zone})."


class NewForm(AssignmentForm):
    question = forms.CharField(label="What needs checking?", max_length=200)
    gap = forms.ChoiceField(
        label="Gap in the selected evidence",
        choices=[("", "Choose a gap"), *FollowUp.Gap.choices],
    )
    confirm = forms.BooleanField(
        label="I reviewed the cited material and confirm this gap."
    )
    field_order = ["question", "gap", "assignee", "due_on", "confirm"]


class ResolveForm(forms.Form):
    confirm = forms.BooleanField(
        label="I reviewed the evidence and confirm this follow-up is resolved."
    )


def _changes(case):
    return (
        FollowUpChange.objects.filter(task__case=case)
        .select_related(
            "task", "assignee__historical_attribution", "actor__historical_attribution"
        )
        .annotate(eligible=Exists(_eligible(case).filter(pk=OuterRef("assignee_id"))))
    )


def _today(case):
    return timezone.localdate(timezone=ZoneInfo(case.reporting_timezone or "UTC"))


def _citations(case, refs, *, origin="", prefix="source", check_files=True):
    """Show only the current, readable versions. Keep missing slots visible."""
    if "result_id" in refs:
        try:
            target = retained_finding_target(
                case, refs["result_id"], refs["item_index"], check_files=check_files
            )
        except Http404:
            target = None
        rows = [
            {
                "target": target,
                "key": f"Result {refs['result_id']}, item {refs['item_index'] + 1}",
            }
        ]
    else:
        targets = available_originals(case, refs, check_files=check_files)
        for target in targets.values():
            target["url"] += "?cited_version=" + target["version"]
        rows = [{"target": targets.get(key), "key": key} for key in sorted(refs)]
    for i, row in enumerate(rows, 1):
        row["anchor"] = f"{prefix}-{i}"
        if origin and (target := row["target"]):
            target["url"] = citation_link(
                target["url"], f"{origin}#{row['anchor']}", case.pk, "Back to follow-up"
            )
    return rows


def _after_storage(request, case, *selections, edit):
    """Check access after slow reads, then serialize changes without storage I/O."""
    writing = request.method == "POST"
    if writing:
        get_case(request.user, case.pk, edit=True, lock=True)
    current = get_case_for_verified_user(request.user.pk, case.pk, edit=writing or edit)
    if writing or current.activity.versions() != case.activity.versions():
        # Recheck database versions after a concurrent change or under the write
        # lock. A failed storage probe must stay unavailable.
        for refs, rows in selections:
            fresh = _citations(current, refs, check_files=False)
            for row, source in zip(rows, fresh, strict=True):
                if not source["target"]:
                    row["target"] = None
    return current


def _selection(request, case):
    try:
        return packet_refs(request.GET.get("selection"), case, request.user)
    except signing.BadSignature:
        raise Http404 from None


@product_login_required
@require_safe
@never_cache
def index(request, case_id):
    case = get_case(request.user, case_id)
    status = request.GET.get("status", "open")
    today = _today(case)
    latest = (
        FollowUpChange.objects.filter(task__case=case)
        .order_by("task_id", "-number")
        .distinct("task_id")
        .values("pk")
    )
    rows = _changes(case).filter(pk__in=latest)
    if status == "resolved":
        rows = rows.filter(status="resolved").order_by("-created_at", "pk")
    else:
        rows = rows.filter(status="open").order_by(
            F("due_on").asc(nulls_last=True), "-created_at", "pk"
        )
        if status == "overdue":
            rows = rows.filter(due_on__lt=today)
        else:
            status = "open"
    return render(
        request,
        "cases/follow_ups.html",
        case_context(case, request.user)
        | {
            "page": Paginator(rows, 20).get_page(request.GET.get("page")),
            "status": status,
            "today": today,
        },
    )


@product_login_required
@require_http_methods(["GET", "POST"])
@never_cache
def sources(request, case_id, task_id=None):
    case = get_case(request.user, case_id, edit=True)
    if task_id:
        task = get_object_or_404(case.follow_ups, pk=task_id)
        picker = {
            "title": "Choose completion evidence",
            "route": ("cases:follow_up_replacement", [case.pk, task.pk]),
            "question": task.question,
            "back": reverse("cases:follow_up", args=[case.pk, task.pk]),
            "back_label": "Back to follow-up",
            "next": reverse("cases:follow_up_resolve", args=[case.pk, task.pk]),
            "action": "Review resolution",
        }
    else:
        picker = {
            "title": "Choose evidence for a follow-up",
            "route": ("cases:follow_up_sources", [case.pk]),
            "back": reverse("cases:follow_ups", args=[case.pk]),
            "back_label": "Back to follow-ups",
            "next": reverse("cases:follow_up_new", args=[case.pk]),
            "action": "Review gap",
        }
    return pick_sources(request, case, follow_up=picker)


@product_login_required
@require_safe
@never_cache
def original(request, case_id, kind, evidence_id):
    case = get_case(request.user, case_id, edit=True)
    if kind not in KIND_LABELS:
        raise Http404
    selected = packet_sources(case, {f"{kind}:{evidence_id}": ""}, active_only=True)
    if not selected:
        raise Http404
    return redirect(
        reverse(
            "cases:follow_up_new",
            args=[case.pk],
            query={"selection": signed_packet_refs(case, request.user, selected)},
        )
    )


def _created(request, case, form, refs, token):
    try:
        case_id, user_id, task_id, confirmed = signing.loads(token, salt=SALT)
    except signing.BadSignature:
        return None
    if (case_id, user_id, confirmed) != (str(case.pk), str(request.user.pk), refs):
        return None
    data = form.cleaned_data
    task, created = case.follow_ups.get_or_create(
        pk=task_id,
        defaults={"gap": data["gap"], "question": data["question"], "sources": refs},
    )
    if created:
        task.changes.create(
            number=1,
            actor=request.user,
            assignee=data["assignee"],
            due_on=data["due_on"],
        )
        messages.success(request, "Follow-up created.")
    elif (
        task.question != data["question"]
        or task.gap != data["gap"]
        or not task.changes.filter(
            number=1,
            actor=request.user,
            assignee=data["assignee"],
            due_on=data["due_on"],
        ).exists()
    ):
        return None
    return redirect("cases:follow_up", case.pk, task.pk)


@product_login_required
@require_http_methods(["GET", "POST"])
@never_cache
@transaction.atomic
def create(request, case_id, result_id=None, item_index=None):
    writing = request.method == "POST"
    case = get_case(request.user, case_id, edit=True)
    refs = (
        {"result_id": str(result_id), "item_index": item_index}
        if result_id
        else _selection(request, case)
    )
    if not refs:
        raise Http404
    rows = _citations(case, refs)
    case = _after_storage(request, case, (refs, rows), edit=True)
    unavailable = any(not row["target"] for row in rows)
    if result_id and unavailable and not writing:
        raise Http404
    form = NewForm(
        case, request.POST if writing else None, initial={"assignee": request.user}
    )
    state = (
        request.POST.get("state", "")
        if writing
        else signing.dumps(
            [str(case.pk), str(request.user.pk), str(uuid4()), refs],
            salt=SALT,
            compress=True,
        )
    )
    conflict = unavailable
    if writing and form.is_valid() and not unavailable:
        if response := _created(request, case, form, refs, state):
            return response
        conflict = True
    return render(
        request,
        "cases/follow_up_create.html",
        case_context(case, request.user)
        | {
            "form": form,
            "state": state,
            "sources": rows,
            "conflict": conflict,
            "selection": "" if result_id else request.GET.get("selection"),
        },
        status=409 if conflict else 200,
    )


def _review_state(actor, current, resolving, refs, cited):
    return signing.Signer(salt=SALT).signature(
        signing.JSONSerializer().dumps(
            [
                str(actor.pk),
                str(current.pk),
                resolving,
                refs,
                [bool(source["target"]) for source in cited],
            ]
        )
    )


@product_login_required
@require_http_methods(["GET", "POST"])
@never_cache
@transaction.atomic
def detail(request, case_id, task_id, *, resolving=False):
    writing = request.method == "POST"
    case = get_case(request.user, case_id, edit=writing or resolving)
    changes = _changes(case).filter(task_id=task_id).order_by("-number")
    current = changes.first()
    if current is None:
        raise Http404
    task = current.task
    url = reverse("cases:follow_up", args=[case.pk, task.pk])
    entry = current
    if not writing and not resolving and "entry" in request.GET:
        number = request.GET["entry"]
        if not number.isascii() or not number.isdecimal() or len(number) > 10:
            raise Http404
        entry = get_object_or_404(changes, number=int(number), status="resolved")
    refs = _selection(request, case) if resolving else entry.sources
    cited = _citations(case, task.sources, origin="" if resolving else url)
    completion = _citations(
        case,
        refs,
        origin="" if resolving else f"{url}?entry={entry.number}",
        prefix="completion",
    )
    case = _after_storage(
        request, case, (task.sources, cited), (refs, completion), edit=resolving
    )
    if writing:
        current = changes.first()
        if current is None:
            raise Http404
    resolved = current.status == "resolved"
    state = _review_state(request.user, current, resolving, refs, cited + completion)
    conflict = writing and (entry != current or request.POST.get("state") != state)
    data = request.POST if writing else None
    if resolving:
        form = ResolveForm(data)
        conflict |= (
            resolved
            or not current.eligible
            or any(not row["target"] for row in completion)
        )
    else:
        form = AssignmentForm(
            case,
            data,
            initial={
                "assignee": current.assignee_id if current.eligible else None,
                "due_on": current.due_on,
            },
        )
    if writing and form.is_valid() and not conflict:
        assignee = current.assignee if resolving else form.cleaned_data["assignee"]
        due_on = current.due_on if resolving else form.cleaned_data["due_on"]
        if (
            resolving
            or resolved
            or (assignee, due_on) != (current.assignee, current.due_on)
        ):
            task.changes.create(
                actor=request.user,
                number=current.number + 1,
                assignee=assignee,
                due_on=due_on,
                status="resolved" if resolving else "open",
                sources=refs if resolving else {},
            )
            messages.success(
                request,
                "Follow-up resolved."
                if resolving
                else "Follow-up reopened."
                if resolved
                else "Assignment saved.",
            )
        return redirect(url)
    return render(
        request,
        "cases/follow_up_detail.html",
        case_context(case, request.user)
        | {
            "current": current,
            "task": task,
            "resolved": resolved,
            "today": _today(case),
            "sources": cited,
            "completion": completion,
            "entry": entry,
            "detail_url": url,
            "history": Paginator(changes, 10).get_page(request.GET.get("page")),
            "form": form,
            "state": state,
            "conflict": conflict,
            "resolving": resolving,
        },
        status=409 if conflict else 200,
    )
