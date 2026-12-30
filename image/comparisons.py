"""Return from a retained image pair to the same selection in Images."""

from urllib.parse import urlencode
from uuid import UUID

from django.core.paginator import Paginator
from django.db.models import OuterRef, Q, Subquery

from core.analysis.catalogue import raw_finding_item
from core.analysis.errors import AnalysisError
from core.analysis.navigation import retained_finding_url
from core.analysis.published import archived_result_ids, successful_results
from core.analysis.sightings import saved_group, validate_current_sighting
from core.analysis.source_resolution import SourceResolutionCache, resolve_inputs
from core.evidence.navigation import collection_params
from core.models import AnalysisArtifact, AnalysisFinding, AnalysisReview
from core.parser_contract import valid_region
from image.analysis.presentation import preview_rectangle, previews_by_result


def _comparisons(case, item):
    decision = AnalysisReview.objects.filter(
        case=case, result=OuterRef("pk"), item_index__isnull=True
    ).values("decision")[:1]
    return (
        successful_results(case)
        .filter(
            run__inputs__2__isnull=True,
            run__inputs__contains=[
                {"kind": "image", "evidence_id": str(item.pk), "sha256": item.sha256}
            ],
        )
        .alias(group_decision=Subquery(decision))
        .filter(
            Q(run__operation="image_similarity")
            | Q(
                run__operation="sighting_group",
                run__status="complete",
                group_decision="accepted",
            )
        )
        .exclude(findings__hidden_from_catalogue=True)
        .exclude(
            pk__in=archived_result_ids(
                case, archived_inputs={"image": Q(is_archived=True)}
            )
        )
        .select_related("run")
        .order_by("-run__created_at", "-run_id")
    )


def valid_comparison(run, result):
    """Check one result against both original files before showing the pair."""
    items = result.data.get("items", [])
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return False
    item = items[0]
    if (
        not item.get("label")
        or len(run.inputs) != 2
        or any(entry["kind"] != "image" for entry in run.inputs)
        or run.inputs[0]["evidence_id"] == run.inputs[1]["evidence_id"]
    ):
        return False
    if run.method_version == "1":
        return True
    values = item.get("values")
    anchors = item.get("anchors")
    ids = [entry["id"] for entry in run.inputs]
    digests = [entry["sha256"] for entry in run.inputs]
    if (
        ids[0] == ids[1]
        or item.get("source_ids") != ids
        or not isinstance(values, dict)
        or [values.get(f"Image {n} SHA-256") for n in (1, 2)] != digests
    ):
        return False
    if item["label"] != "Possible visual reuse":
        if anchors != [{"source_id": key} for key in ids]:
            return False
        if run.status == "unsupported":
            return item["label"] == "Unsupported retained input"
        if digests[0] == digests[1]:
            return item["label"] == "Exact byte match"
        return item["label"] == "Image comparison inconclusive"
    return (
        digests[0] != digests[1]
        and run.status in ("complete", "partial")
        and isinstance(anchors, list)
        and len(anchors) == 2
        and all(
            isinstance(anchor, dict)
            and anchor.get("source_id") == key
            and anchor.get("coordinate_space") == "oriented_image"
            and valid_region(anchor.get("region"))
            for key, anchor in zip(ids, anchors, strict=True)
        )
    )


def _pair(case, run, cache):
    if run.operation == "image_similarity":
        sources = resolve_inputs(run, case, cache=cache)
        if not valid_comparison(run, run.result):
            raise AnalysisError("source_unavailable")
        return sources, run.result.data["items"][0]["label"]
    _, values, sources = saved_group(case, run, cache=cache)
    validate_current_sighting(run, case, sources)
    if not plate_pair(case, values["links"]):
        raise AnalysisError("source_unavailable")
    return sources, "Sighting accepted for review"


def plate_pair(case, links):
    """Keep plate rectangles in the original pixel order used by the saved previews."""
    if len(links) != 1:
        return []
    endpoints = links[0]["endpoints"]
    selected = Q(pk__in=[])
    for endpoint in endpoints:
        ref = endpoint.get("finding", {})
        anchor = endpoint.get("anchor")
        if (
            not isinstance(anchor, dict)
            or not isinstance(ref, dict)
            or ref.get("method") != "plate_ocr"
            or anchor.get("coordinate_space") != "original_unoriented_pixels"
            or not valid_region(anchor.get("region"))
        ):
            return []
        selected |= Q(result_id=ref["result_id"], item_index=ref["item_index"])
    visible = AnalysisFinding.objects.filter(
        selected,
        case=case,
        result__case=case,
        result__run__case=case,
        result__run__operation="plate_ocr",
        hidden_from_catalogue=False,
    )
    readings = {
        (str(pk), index): item
        for pk, index, item in visible.annotate(item=raw_finding_item()).values_list(
            "result_id", "item_index", "item"
        )
    }
    if len(readings) != 2:
        return []
    for endpoint in endpoints:
        ref = endpoint["finding"]
        item = readings.get((ref["result_id"], ref["item_index"]))
        if (
            not isinstance(item, dict)
            or item.get("source_ids") != [endpoint["source_id"]]
            or item.get("anchors") != [endpoint["anchor"]]
            or item.get("text") != endpoint.get("reading")
        ):
            return []
    previews = previews_by_result(
        case,
        AnalysisArtifact.objects.filter(
            case=case,
            result_id__in=[key for key, _ in readings],
            metadata={},
        ),
    )
    regions = []
    for endpoint in endpoints:
        result_id = UUID(endpoint["finding"]["result_id"])
        preview = previews[result_id].get((endpoint["source_id"], None))
        if not preview:
            return []
        regions.append(
            preview | preview_rectangle(endpoint["anchor"]["region"], preview)
        )
    return regions


def saved_comparisons(case, item, query):
    """Resolve files on demand, on one page only, including inconclusive runs."""
    if item.is_archived or "comparison_page" not in query:
        return {}
    results = _comparisons(case, item)
    page = Paginator(results, 5).get_page(query["comparison_page"])
    params = dict(collection_params(query).items()) | {
        "kind": "image",
        "evidence": item.pk,
        "comparison_page": page.number,
    }
    cache = SourceResolutionCache(case, with_content=False, active_only=True)
    checked = []
    for result in page:
        try:
            resolve_inputs(result.run, case, cache=cache, require_current_review=False)
        except AnalysisError:
            continue
        checked.append(result.pk)
    # A later file probe can outlive an earlier image or review. Refresh the
    # catalogue and pinned rows together without performing another storage read.
    cache = SourceResolutionCache(
        case, with_content=False, active_only=True, check_files=False
    )
    rows = []
    for result in results.filter(pk__in=checked):
        run = result.run
        try:
            sources, label = _pair(case, run, cache)
        except AnalysisError:
            continue
        images = {
            source.item.pk: source.item for source in sources if source.kind == "image"
        }
        if len(sources) != 2 or len(images) != 2 or item.pk not in images:
            continue
        del images[item.pk]
        (peer,) = images.values()
        origin = urlencode(params | {"comparison": run.pk})
        rows.append(
            {
                "id": f"image-comparison-{run.pk}",
                "peer": peer.title,
                "label": label,
                "date": run.created_at,
                "url": retained_finding_url(
                    case.pk, run, 0, history={"return_evidence": origin}
                ),
            }
        )
    return {"comparisons": rows, "comparison_page": page}
