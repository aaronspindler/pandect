"""Current case authorization shared by investigator-facing entry points."""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import F, FilteredRelation, Q
from django.http import Http404

from accounts.verification import has_verified_email

from .models import Case, CaseMembership


def accessible_cases(user):
    if not user.is_authenticated or not user.is_active:
        return Case.objects.none()
    owned_ids = Case.objects.filter(owner=user).values("pk")
    shared_ids = CaseMembership.objects.filter(user=user).values("case_id")
    return Case.objects.filter(
        pk__in=owned_ids.union(shared_ids, all=True), deletion_requested_at__isnull=True
    )


def searchable_cases(user):
    from core.case_search.cloudflare import configured_destination

    if settings.PANDECT_AIRGAP or not configured_destination():
        return Case.objects.none()
    return accessible_cases(user).filter(external_ai_enabled=True)


def case_role(case, user):
    if case.deletion_requested_at is not None:
        return None
    if case.owner_id == user.pk:
        return "owner"
    return (
        CaseMembership.objects.filter(case=case, user=user)
        .values_list("role", flat=True)
        .first()
    )


def get_case(
    user, case_id, *, edit=False, owner=False, lock=False, review_deletion=False
):
    case, _ = get_case_with_role(
        user,
        case_id,
        edit=edit,
        owner=owner,
        lock=lock,
        review_deletion=review_deletion,
    )
    return case


def require_verified_email(user, message=""):
    if not has_verified_email(user):
        raise PermissionDenied(message)


def get_case_for_verified_user(user_id, case_id, *, edit=False, lock=False):
    """Reload an active, verified actor before accessing a case by ID."""
    actor = get_user_model().objects.filter(pk=user_id, is_active=True).first()
    if actor is None:
        raise PermissionDenied
    require_verified_email(actor)
    return get_case(actor, case_id, edit=edit, lock=lock)


def get_case_with_role(
    user, case_id, *, edit=False, owner=False, lock=False, review_deletion=False
):
    """Lock only inside a transaction; inaccessible UUIDs remain undisclosed."""
    if not user.is_authenticated or not user.is_active:
        raise Http404("Case not found.")
    if review_deletion and not owner:
        raise ValueError("Only the owner may review a pending case deletion.")
    queryset = Case.objects.alias(
        member=FilteredRelation("memberships", condition=Q(memberships__user=user))
    ).filter(Q(owner=user) | Q(member__isnull=False))
    open_case = Q(deletion_requested_at__isnull=True)
    if review_deletion:
        open_case |= Q(owner=user)
    queryset = queryset.filter(open_case)
    if lock:
        queryset = queryset.select_for_update(of=("self",), nowait=review_deletion)
    else:
        queryset = queryset.annotate(member_role=F("member__role"))
    try:
        case = queryset.select_related("owner", "activity").get(pk=case_id)
    except (Case.DoesNotExist, ValidationError, ValueError) as exc:
        raise Http404("Case not found.") from exc
    if lock:
        # Recheck membership after acquiring the case lock, which may have waited
        # for a concurrent access change.
        role = (
            "owner"
            if review_deletion and case.owner_id == user.pk
            else case_role(case, user)
        )
    else:
        role = "owner" if case.owner_id == user.pk else case.member_role
    if not role:
        raise Http404("Case not found.")
    if owner and role != "owner":
        raise PermissionDenied("Only the case owner can do this.")
    if edit and role not in ("owner", "editor"):
        raise PermissionDenied("Your Viewer access does not allow changes.")
    return case, role


def case_context(case, user):
    from cases.external import external_services_allowed
    from core.case_search.cloudflare import configured_destination

    role = case_role(case, user)
    return {
        "case": case,
        "case_activity_versions": case.activity.versions(),
        "search_permitted": external_services_allowed(case)
        and bool(configured_destination()),
        "case_role": role,
        "can_edit": role in ("owner", "editor"),
        "is_owner": role == "owner",
    }
