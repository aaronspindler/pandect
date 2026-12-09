"""List, open, create, and delete investigations."""

import logging
from functools import partial

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import OperationalError, transaction
from django.db.models import Case as CaseExpression
from django.db.models import Count, OuterRef, Q, Subquery, Value, When
from django.db.models.deletion import ProtectedError, RestrictedError
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from config.access import product_login_required
from core.evidence.types import KINDS
from core.models import EvidenceChat, ImportantItem, ImportantNote
from geo.models import PointOfInterest
from socialmedia.models import SocialAccount
from ui.live import render_live

from . import transfer
from .deletion import (
    CASCADE_CONFLICT,
    CASE_DELETION_BUSY,
    CASE_DELETION_MESSAGES,
    CASE_DELETION_RETRY_AFTER,
    CASE_DELETION_WEB_ROWS,
    CaseDeletionBlocked,
    CaseDeletionBusy,
    CaseDeletionTooLarge,
    delete_case_record,
    queue_case_deletion,
)
from .forms import (
    CaseForm,
    ConfirmForm,
)
from .models import Case, CaseMembership
from .permissions import accessible_cases, get_case
from .responses import render_case

logger = logging.getLogger("pandect.cases")


def _case_record_counts(case):
    return {
        "people_count": case.people.count(),
        "vehicles_count": case.vehicles.count(),
        "collaborator_count": case.memberships.count(),
        "pending_invitation_count": case.invitations.filter(
            accepted_at__isnull=True,
            revoked_at__isnull=True,
            expires_at__gt=timezone.now(),
        ).count(),
    }


def _archive_counts(queryset):
    return queryset.aggregate(
        active=Count("pk", filter=Q(is_archived=False)),
        archived=Count("pk", filter=Q(is_archived=True)),
    )


def _case_list_query(request):
    query = {}
    if term := request.GET.get("q", "")[:200].strip():
        query["q"] = term
    if (ownership := request.GET.get("ownership")) in {"all", "owned", "shared"}:
        query["ownership"] = ownership
    page = request.GET.get("page", "")
    if page.isascii() and page.isdecimal() and len(page) <= 12:
        query["page"] = page
    return query


@product_login_required
@require_http_methods(["GET"])
def case_list(request):
    parameters = _case_list_query(request)
    query = parameters.get("q", "")
    ownership = parameters.get("ownership", "all")
    membership_role = CaseMembership.objects.filter(
        case_id=OuterRef("pk"), user=request.user
    ).values("role")[:1]
    queryset = (
        Case.objects.filter(
            Q(pk__in=accessible_cases(request.user).values("pk"))
            | Q(owner=request.user, deletion_requested_at__isnull=False)
        )
        .select_related("owner")
        .annotate(
            current_role=CaseExpression(
                When(owner=request.user, then=Value("owner")),
                default=Subquery(membership_role),
            )
        )
    )
    if query:
        queryset = queryset.filter(
            Q(name__icontains=query) | Q(description__icontains=query)
        )
    if ownership == "owned":
        queryset = queryset.filter(owner=request.user)
    elif ownership == "shared":
        queryset = queryset.exclude(owner=request.user)
    else:
        ownership = "all"
    page = Paginator(
        queryset.order_by("-updated_at", "-created_at", "pk"), 25
    ).get_page(request.GET.get("page"))
    account_directory_location = (
        reverse("cases:case_list", query=parameters)
        if query or ownership != "all" or page.number > 1
        else ""
    )
    return render_live(
        request,
        "cases/list.html",
        {
            "page_obj": page,
            "query": query,
            "query_params": parameters,
            "ownership": ownership,
            "ownership_filtered": ownership != "all",
            "create_case_url": reverse("cases:case_create", query=parameters),
            "import_case_url": (
                reverse("cases:transfer_import", query=parameters)
                if transfer.enabled()
                else ""
            ),
            "account_directory_location": account_directory_location,
        },
        collection=True,
    )


@product_login_required
@require_http_methods(["GET", "POST"])
def case_create(request):
    form = CaseForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        from core.case_search.lifecycle import case_setting_changed

        with transaction.atomic():
            case = form.save(commit=False)
            case.owner = request.user
            case.save()
            case_setting_changed(case)
            transaction.on_commit(
                partial(logger.info, "event=case_created target=Case/%s", case.pk)
            )
        messages.success(
            request, "Case created. Add evidence to begin your investigation."
        )
        return redirect("core:analysis:index", case_id=case.pk)
    return render(
        request,
        "cases/form.html",
        {
            "form": form,
            "case_list_url": reverse(
                "cases:case_list", query=_case_list_query(request)
            ),
        },
    )


@product_login_required
@require_http_methods(["GET"])
def case_detail(request, case_id):
    case = get_case(request.user, case_id)
    return redirect("core:analysis:index", case_id=case.pk)


@product_login_required
@require_http_methods(["GET", "POST"])
def case_delete(request, case_id):
    form = ConfirmForm(request.POST if request.method == "POST" else None)
    case = get_case(request.user, case_id, owner=True, review_deletion=True)
    status = 200
    if request.method == "POST" and form.is_valid():
        if case.deletion_requested_at is not None and not _deletion_can_retry(case):
            return redirect("cases:case_delete", case_id=case.pk)
        try:
            pending = _confirmed_case_deletion(request.user, case.pk)
        except CaseDeletionBlocked, ProtectedError, RestrictedError:
            form.add_error(None, CASCADE_CONFLICT)
            status = 409
        except CaseDeletionBusy, OperationalError:
            form.add_error(None, CASE_DELETION_BUSY)
            status = 409
        else:
            if pending:
                return redirect("cases:case_delete", case_id=case.pk)
            messages.success(request, "Case deleted. Your account is unchanged.")
            return redirect("cases:case_list")
    if case.deletion_requested_at is not None:
        return render(
            request,
            "cases/deletion_status.html",
            {"case": case, "form": form, "can_retry": _deletion_can_retry(case)},
            status=status,
        )
    evidence_counts = [
        _archive_counts(model.objects.filter(case=case)) for model in KINDS.values()
    ]
    counts = {
        **_case_record_counts(case),
        "social_account_count": SocialAccount.objects.filter(person__case=case).count(),
        "poi_count": PointOfInterest.objects.filter(person__case=case).count(),
        "active_evidence_count": sum(item["active"] for item in evidence_counts),
        "archived_evidence_count": sum(item["archived"] for item in evidence_counts),
        "chat_count": EvidenceChat.objects.filter(case=case).count(),
        "important_item_count": ImportantItem.objects.filter(case=case).count(),
        "important_note_count": ImportantNote.objects.filter(item__case=case).count(),
    }
    return render_case(
        request,
        "cases/delete.html",
        case,
        form=form,
        status=status,
        deletion_error=CASE_DELETION_MESSAGES.get(case.deletion_error, ""),
        **counts,
    )


def _deletion_can_retry(case):
    return case.deletion_requested_at <= timezone.now() - CASE_DELETION_RETRY_AFTER


@transaction.atomic
def _confirmed_case_deletion(actor, case_id):
    case = get_case(actor, case_id, owner=True, lock=True, review_deletion=True)
    if case.deletion_requested_at is not None:
        if _deletion_can_retry(case):
            queue_case_deletion(case)
        return True
    try:
        delete_case_record(case, case.pk, row_limit=CASE_DELETION_WEB_ROWS)
    except CaseDeletionTooLarge:
        queue_case_deletion(case)
        return True
    return False
