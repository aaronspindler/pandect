"""Publish a verified graph inside the caller’s case import transaction."""

from itertools import batched, groupby
from uuid import UUID

from django.apps import apps
from django.db import connection, models

from core.analysis.catalogue_policy_v1 import materialize_catalogue_visibility
from core.analysis.report_index import measurements_v1, timing_values_v1
from core.analysis.report_suggestions_v1 import backfill_reports
from core.models import AnalysisFinding, AnalysisReportIndex
from core.storage import case_storage_key

from .transfer_attribution import import_actors
from .transfer_counts import rebind_counts
from .transfer_graph_schema import FIELDS
from .transfer_large_records import DiskRecords
from .transfer_records import (
    ACTOR,
    BATCH,
    DAILY,
    PAIR,
    GraphError,
    available_replies,
    record_fields,
    record_model,
)
from .transfer_validation import file_index, validate_data, validated_instances


def _insert_batches(items, record_sizes):
    if record_sizes is None:
        yield from batched(items, BATCH, strict=False)
        return
    group = []
    size = 0
    for item in items:
        item_size = record_sizes.encoded_size(str(item.pk))
        if group and (len(group) == BATCH or size + item_size > 8 * 1024 * 1024):
            yield group
            group = []
            size = 0
        group.append(item)
        size += item_size
    if group:
        yield group


def _raw_insert(label, items, record_sizes=None):
    model = record_model(label)
    query = model._base_manager.all()
    fields = model._meta.local_concrete_fields
    for batch in _insert_batches(items, record_sizes):
        # This calls the pinned Django INSERT builder with raw fields. In
        # particular, auto_now(_add) must not replace source capture times.
        query._insert(batch, fields, raw=True, using=connection.alias)


def _pair_receivers(instances, case):
    pair_ids = {}
    for source in instances[PAIR].values():
        pair, _created = record_model(PAIR).objects.get_or_create(
            case=case,
            first_person_id=source.first_person_id,
            second_person_id=source.second_person_id,
        )
        pair_ids[source.pk] = pair.pk
    return pair_ids


def _publication_rows(label, instances, files, actor_ids, pair_ids):
    fields = record_fields(label)
    file_fields = [
        field.attname for field in fields if isinstance(field, models.FileField)
    ]
    actor_fields = [
        field.attname
        for field in fields
        if isinstance(field, models.ForeignKey)
        and field.related_model._meta.label_lower == ACTOR
    ]
    for item in instances[label].values():
        for name in file_fields:
            descriptor = getattr(item, name)
            if descriptor:
                setattr(item, name, files[descriptor.name])
        for name in actor_fields:
            key = getattr(item, name)
            if key is not None:
                setattr(item, name, actor_ids[str(key)])
        if label == "core.chatturn" and item.plan.get("exact_count"):
            # No source installation stamp may grant access while another
            # count is being checked against the new case.
            item.plan = {**item.plan, "count_revision": None}
        if label == DAILY:
            item.pair_id = pair_ids[item.pair_id]
        yield item


def insert(graph, owner, name, files):
    """Insert one verified case in the caller's publication transaction."""
    if not connection.in_atomic_block:
        raise RuntimeError("Case transfer publication requires a transaction.")
    if type(name) is not str or not name.strip() or len(name) > 255:
        raise GraphError("Invalid destination case name.")
    validate_data(name)
    instances = validated_instances(graph)
    descriptors = file_index(graph["files"])
    if (
        set(files) != descriptors.keys()
        or len(set(files.values())) != len(files)
        or any(
            not case_storage_key(
                key, UUID(graph["case_id"]), model_name=descriptors[pk]["model"]
            )
            for pk, key in files.items()
        )
    ):
        raise GraphError("The import has an invalid final file inventory.")
    for label, unavailable in groupby(
        graph["unavailable"], key=lambda row: row["model"]
    ):
        identifiers = (row["id"] for row in unavailable)
        for chunk in batched(identifiers, BATCH, strict=False):
            if record_model(label)._base_manager.filter(pk__in=chunk).exists():
                raise GraphError(
                    "A historical source conflicts with this installation."
                )
    case = instances["cases.case"][UUID(graph["case_id"])]
    case.owner = owner
    case.name = name
    case.external_ai_enabled = False
    # Self-links and current-generation links can point to a later insert.
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL DEFERRED")
    _raw_insert("cases.case", [case])
    case._state.adding = False
    case._state.db = connection.alias
    actor_ids = import_actors(case, graph["actors"])
    graph_records = graph["records"]
    disk = isinstance(graph_records, DiskRecords)
    pair_ids = {}
    for label in FIELDS:
        if label in {"cases.case", PAIR}:
            continue
        if label == DAILY:
            pair_ids = _pair_receivers(instances, case)
        _raw_insert(
            label,
            _publication_rows(label, instances, files, actor_ids, pair_ids),
            graph_records.get(label) if disk else None,
        )
    if "core.analysisfinding" in graph_records:
        materialize_catalogue_visibility(AnalysisFinding.objects.filter(case=case))
    backfill_reports(apps, using=connection.alias, imported_case_id=case.pk)

    def report_indexes():
        for result in instances["core.analysisresult"].values():
            metrics = result.data.get("metrics")
            yield AnalysisReportIndex(
                result_id=result.pk,
                text=measurements_v1(result.run.operation, metrics),
                timing_values=timing_values_v1(result.run.operation, metrics),
            )

    for batch in batched(report_indexes(), BATCH, strict=False):
        AnalysisReportIndex.objects.bulk_create(batch)
    # Fallible checks run before the caller records a successful receipt.
    connection.check_constraints()
    expected = rebind_counts(
        case,
        owner,
        graph["available_replies"],
        graph.get("available_count_annotations", ()),
    )
    if available_replies(case.pk) != expected:
        raise GraphError("A retained reply changed availability during import.")
    return case
