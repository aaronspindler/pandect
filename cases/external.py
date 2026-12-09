"""Instance and case controls for external investigation services."""

from django.conf import settings


def external_services_allowed(case):
    return (
        not settings.PANDECT_AIRGAP
        and case.external_ai_enabled
        and case.deletion_requested_at is None
    )
