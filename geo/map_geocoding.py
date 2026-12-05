"""Case-scoped helpers for private forward address lookups."""

from django.conf import settings
from django.db.models import CharField, Func, OuterRef, Q, Subquery, Value
from django.db.models.functions import Cast, JSONObject

from core.evidence.queries import scoped_evidence
from core.models import AnalysisRun
from geo.analysis.external.geocoding import Geocoder


def local_geocoder_ready():
    if not settings.PANDECT_GEOCODER_LOCAL:
        return False
    try:
        Geocoder()  # Validate configuration only; the worker performs requests.
    except ValueError:
        return False
    return True


def supported_lookup_address(address):
    return len(address) <= 2_000 and bool(address.strip())


def local_forward_runs(case):
    """Select retained forward lookups with a versioned private execution route."""
    return (
        AnalysisRun.objects.filter(
            case=case,
            operation="geocode_locations",
            method_version="2",
            external_processing=False,
            parameters___execution__backend="local",
            parameters___execution__location="local",
            parameters___execution__purpose="geocode",
            parameters___execution__has_keys=["url", "version"],
        )
        .exclude(parameters___execution__url="")
        .exclude(parameters___execution__version="")
        .filter(Q(parameters__reverse=False) | Q(parameters__reverse__isnull=True))
    )


def latest_local_run(case, kind, *, execution=None, id_field="id"):
    """Correlate source identity and checksum for bounded lookup selections."""
    source = JSONObject(
        kind=Value(kind),
        evidence_id=Cast(OuterRef(id_field), CharField()),
        sha256=OuterRef("sha256"),
    )
    runs = local_forward_runs(case).filter(
        inputs__contains=Func(source, function="jsonb_build_array")
    )
    if execution is not None:
        runs = runs.filter(parameters___execution=execution)
    return Subquery(runs.order_by("-created_at", "id").values("id")[:1])


def unused_local_forward_choices(case, kind, choices, execution):
    """Reuse the exact private forward lookup also consumed by map preparation."""
    unused = set(
        scoped_evidence(case, kind)
        .filter(pk__in=[choice["id"] for choice in choices])
        .annotate(geocode_run_id=latest_local_run(case, kind, execution=execution))
        .filter(geocode_run_id__isnull=True)
        .values_list("pk", flat=True)
    )
    ids = {str(pk) for pk in unused}
    return [choice for choice in choices if choice["id"] in ids]
