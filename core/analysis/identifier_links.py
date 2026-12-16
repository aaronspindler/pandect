"""Direct matches between one cited identifier and reported case records."""

import hashlib
import json
import re

from django.core import signing
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F, Func, Q, Value
from django.db.models.functions import Lower
from django.http import Http404
from django.utils import timezone

from core.analysis.catalogue import project_result, raw_finding_item
from core.analysis.errors import AnalysisError
from core.analysis.navigation import finding_url
from core.analysis.projection import identifier_key
from core.analysis.published import archived_result_ids
from core.analysis.result_validation import validate_output
from core.analysis.source_limits import check_material_size
from core.analysis.source_resolution import (
    SourceResolutionCache,
    resolve_active_inputs,
    resolve_snapshots,
)
from core.analysis.sources import cited_text_range, output
from core.case_search.material import record_material, rows
from core.evidence.citation_navigation import citation_link
from core.models import AnalysisFinding, AnalysisResult, AnalysisReview, AnalysisRun

# A snapshot of a human review, never a runnable check or a searchable fact.
OPERATION = "identifier_link"
MAX_RECORDS = 10
RULES = {
    "phone": "Ignore phone formatting and keep a leading +. No country is assumed.",
    "email": "Lowercase the email domain and preserve the local part.",
    "identifier": "Match the whole identifier with the same case and punctuation.",
}


def _matches(case, kind, value):
    """Limit the database selection before reading any record details."""
    if kind == "phone":
        if not re.fullmatch(r"\+?[0-9]{7,15}", value):
            return
        people = (
            rows(case, "record", "person")
            .alias(
                number=Func(
                    F("phone_number"),
                    Value(r"[ ().-]"),
                    Value(""),
                    Value("g"),
                    function="regexp_replace",
                )
            )
            .filter(number=value, phone_number__regex=r"^\+?[0-9(][0-9 ().-]*$")
        )
        for person in people[: MAX_RECORDS + 1]:
            yield "person", "Phone", person.phone_number, person
    elif kind == "email":
        people = (
            rows(case, "record", "person")
            .alias(mailbox=Lower("email"))
            .filter(
                mailbox=value.lower(), email__startswith=value.rsplit("@", 1)[0] + "@"
            )
        )
        for person in people[: MAX_RECORDS + 1]:
            yield "person", "Email", person.email, person
    else:
        vehicles = rows(case, "record", "vehicle").filter(
            Q(vin=value) | Q(license_plate=value)
        )
        for vehicle in vehicles[: MAX_RECORDS + 1]:
            field = "VIN" if vehicle.vin == value else "License plate"
            yield "vehicle", field, value, vehicle
        accounts = rows(case, "social", "person").filter(username=value)
        for account in accounts[: MAX_RECORDS + 1]:
            yield "social", f"{account.platform} username", account.username, account


def _records(case, kind, value):
    records = []
    for target, field, raw, record in _matches(case, kind, value):
        surface, record_kind = (
            ("social", "person") if target == "social" else ("record", target)
        )
        found = record_material(
            case, surface, record_kind, record, 0, 0, omit_notes=True
        )
        label = record.person if target == "social" else record
        url = found.url
        if target == "social":
            url = f"{url.partition('#')[0]}?account={record.pk}#account-{record.pk}"
        records.append(
            {
                "locator": found.locator,
                "label": f"{label} · {str(record.pk)[:8]}",
                "field": field,
                "raw": raw,
                "url": url,
            }
        )
        if len(records) > MAX_RECORDS:
            break
    return records


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _verified(row, finding, group):
    """Use the authoritative item and the source verified by the comparison reader."""
    item = finding.raw_item
    if (
        not row.get("identifier_input")
        or not isinstance(item, dict)
        or not isinstance(item.get("values", {}), dict)
    ):
        return False
    raw = item.get("text")
    kind, value = identifier_key("entities", item)
    if not (
        isinstance(raw, str)
        and 0 < len(raw) <= 254
        and raw == item.get("values", {}).get("raw", raw)
        and kind == group["match_kind"]
        and value == finding.match_key
        and group["match_version"] == "identifier-strings.v1"
        and hashlib.sha256(value.encode()).hexdigest() == group["match_digest"]
    ):
        return False
    return bool(row.get("passage") or row.get("extraction_verified"))


def _check_extractions(case, pairs):
    """Only hydrate the cited extraction versions, within the shared material limit."""
    derived = [
        (row, finding)
        for row, finding in pairs
        if row.get("identifier_input", {}).get("result_id")
    ]
    if not derived:
        return
    selections = [row["identifier_input"] for row, _ in derived]
    try:
        check_material_size(case, selections)
    except ValidationError:
        return
    cache = SourceResolutionCache(case, active_only=True)
    cache.prepare(selections)
    for row, finding in derived:
        try:
            (source,) = resolve_snapshots([row["identifier_input"]], case, cache=cache)
        except AnalysisError, ValidationError, Http404:
            continue
        row["extraction_verified"] = cited_text_range(
            source, finding.raw_item, "entities"
        )


def _reviews(case, group):
    return AnalysisReview.objects.filter(
        case=case,
        result__case=case,
        result__run__case=case,
        result__run__operation=OPERATION,
        result__run__status="complete",
        item_index__lt=MAX_RECORDS,
        result__run__parameters__contains={
            "_group": group["match_digest"],
            "_kind": group["match_kind"],
        },
    ).select_related("reviewed_by__historical_attribution")


def review_history(case, group, request, comparison):
    history = (
        _reviews(case, group)
        .exclude(result_id__in=archived_result_ids(case))
        .annotate(
            run_id=F("result__run_id"), proposal=F("result__run__parameters___proposal")
        )
    )
    page = Paginator(history, 25).get_page(request.GET.get("reviews"))
    params = request.GET.copy()
    params["reviews"] = page.number
    origin = f"{request.path}?{params.urlencode()}"
    visible = {row["proposal"]: row for row in comparison if row.get("links")}
    for review in page:
        row = visible.get(review.proposal) if isinstance(review.proposal, str) else None
        if row and review.item_index < len(row["links"]):
            review.record = row["links"][review.item_index]["label"]
            review.source = row["sources"][0]["title"]
        review.url = citation_link(
            finding_url(case.pk, review.run_id, review.item_index),
            f"{origin}#review-{review.pk}",
            case.pk,
            "Back to comparison",
        )
    return page


def add_links(case, group, findings, comparison, actor):
    """Evaluate a single page and fetch the latest decisions in one query."""
    kind = group["match_kind"]
    if kind not in RULES:
        return
    group["check_links"] = True
    pairs = list(zip(comparison, findings, strict=True))
    _check_extractions(case, pairs)
    verified = [(row, f) for row, f in pairs if _verified(row, f, group)]
    if not verified:
        return
    value = verified[0][1].match_key
    records = _records(case, kind, value)
    group.update(
        normalized=value,
        rule=RULES[kind],
        records=records[:MAX_RECORDS],
        overflow=len(records) > MAX_RECORDS,
    )
    if not records or group["overflow"]:
        return
    versions = [record["locator"] for record in records]
    for row, finding in verified:
        row["headline"] = finding.raw_item["text"]
        row["proposal"] = _fingerprint(
            [
                str(finding.result_id),
                finding.item_index,
                finding.raw_item,
                row["identifier_input"],
                versions,
            ]
        )
    current = (
        _reviews(case, group)
        .annotate(
            proposal=F("result__run__parameters___proposal"),
        )
        .filter(proposal__in=[row["proposal"] for row, _ in verified])
        .order_by("result_id", "item_index", "-created_at", "pk")
        .distinct("result_id", "item_index")
    )
    latest = {(review.proposal, review.item_index): review for review in current}
    signer = signing.Signer(salt=OPERATION)
    for row, finding in verified:
        proposal = row["proposal"]
        reviews = [latest.get((proposal, i)) for i in range(len(records))]
        revision = [str(review.pk) if review else "" for review in reviews]
        row["reviewed"] = any(reviews)
        row["links"] = [
            record
            | {
                "review": reviews[index],
                "reason": "Exact match"
                if finding.raw_item["text"] == record["raw"]
                else "Match after normalization",
                "revision": signer.signature(
                    f"{actor.pk}:{proposal}:{index}:{revision}"
                ),
            }
            for index, record in enumerate(records)
        ]


def require_anchor(case, run, sources):
    """Reopen the exact identifier before reading or exporting a saved review."""
    refs = run.parameters.get("finding_refs", [])
    if len(refs) != 1:
        raise AnalysisError("source_unavailable")
    item = (
        AnalysisFinding.objects.filter(
            case=case,
            result__case=case,
            result__run__case=case,
            result__run__operation="entities",
            result_id=refs[0]["result_id"],
            item_index=refs[0]["item_index"],
        )
        .annotate(item=raw_finding_item())
        .values_list("item", flat=True)
        .first()
    )
    if (
        not item
        or _fingerprint(item) != run.parameters.get("_item")
        or not any(cited_text_range(source, item, "entities") for source in sources)
    ):
        raise AnalysisError("source_changed")


def _retain(case, actor, row, finding, group):
    """Freeze one occurrence and all competing records atomically with the decision."""
    now = timezone.now()
    ref = {"result_id": str(finding.result_id), "item_index": finding.item_index}
    run = AnalysisRun(
        case=case,
        requested_by=actor,
        operation=OPERATION,
        method_version="1",
        parameters={
            "_group": group["match_digest"],
            "_kind": group["match_kind"],
            "_proposal": row["proposal"],
            "_item": _fingerprint(finding.raw_item),
            "finding_refs": [ref],
        },
        inputs=row["identifier_run"].inputs,
        started_at=now,
        finished_at=now,
        stage=AnalysisRun.Stage.PUBLICATION,
        progress=100,
        status=AnalysisRun.Status.COMPLETE,
    )
    sources = resolve_active_inputs(run, case)
    source = next(s for s in sources if s.id == row["identifier_input"]["id"])
    records = row["links"]
    items = [
        {
            "label": f"Possible link to {link['label']}",
            "report_only": True,
            "text": finding.raw_item["text"],
            "source_ids": [source.id],
            "anchors": finding.raw_item["anchors"],
            "finding_citations": [ref | {"quote": finding.raw_item["text"]}],
            "values": {
                "Reason": f"{link['reason']} · {link['field']} · {link['raw']}",
                "Normalized value": group["normalized"],
                "Normalization": group["rule"],
                "Other matching records": [
                    f"{other['label']} · {other['field']} · {other['raw']}"
                    for other in records
                    if other != link
                ],
                "Extraction version": row["identifier_run"].method_version,
                "Coverage": "Partial" if row["partial"] else "One cited occurrence",
            },
        }
        for link in records
    ]
    data = output(
        "Possible links at the time of review",
        items=items,
        warnings=[
            "A decision applies only to this occurrence. "
            "Identity and ownership remain unverified.",
            *([row["warning"]] if row["warning"] else []),
        ],
    )
    validate_output(data, sources)
    run.save()
    result = AnalysisResult.objects.create(
        case=case,
        run=run,
        data=data,
        provenance={
            "operation": OPERATION,
            "method_version": run.method_version,
            "source_inputs": run.inputs,
            "match_version": group["match_version"],
            "records": [record["locator"] for record in records],
        },
    )
    project_result(result)
    return result


@transaction.atomic
def save_review(case, actor, row, finding, group, revision, decision):
    links = row.get("links", [])
    for index, link in enumerate(links):
        if link["revision"] != revision:
            continue
        review = link["review"]
        if review and review.decision == decision:
            return True
        prior = next((entry["review"] for entry in links if entry["review"]), None)
        if prior:
            result = prior.result
            resolve_active_inputs(result.run, case)
        else:
            result = _retain(case, actor, row, finding, group)
        AnalysisReview.objects.create(
            case=case,
            result=result,
            item_index=index,
            reviewed_by=actor,
            decision=decision,
        )
        return True
    return False
