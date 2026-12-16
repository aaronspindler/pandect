"""Access to current search indexes. Retired cleanup has a separate transport check."""

from cases.external import external_services_allowed
from cases.models import Case
from cases.permissions import get_case_for_verified_user

from . import cloudflare
from .cloudflare import HostedSearchError


def authorize(case, index):
    if case.search_index_deleted or not external_services_allowed(case):
        raise HostedSearchError("search_disabled")
    if (
        case.external_ai_revision != index.revision
        or index.retired
        or index.r2_bucket
        or case.pk != index.case_key
        or cloudflare.configured_destination()
        != {"account": index.account, "namespace": index.namespace}
    ):
        raise HostedSearchError("search_configuration")


def active_case(index):
    """Verify the owner and current destination for background work."""
    owner_id = (
        Case.objects.filter(pk=index.case_key)
        .values_list("owner_id", flat=True)
        .first()
    )
    if owner_id is None:
        raise HostedSearchError("search_disabled")
    case = get_case_for_verified_user(owner_id, index.case_key, edit=True)
    authorize(case, index)
    return case
