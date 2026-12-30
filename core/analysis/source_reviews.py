"""Review one cited source pair at a time, without inferring other links."""

from django import forms
from django.core.paginator import Paginator
from django.db.models import F
from django.urls import reverse
from django.utils.dateparse import parse_datetime

from core.analysis.catalogue import raw_finding_item
from core.analysis.errors import AnalysisError
from core.analysis.navigation import finding_url
from core.analysis.operations import OPERATIONS
from core.analysis.published import latest_successful_run_id, successful_results
from core.analysis.source_resolution import resolve_active_inputs
from core.models import AnalysisReview


class SourceReviewForm(forms.Form):
    decision = forms.ChoiceField(
        label="Do these sources depend on common material?",
        choices=[
            ("accepted", "Accept a shared source"),
            ("rejected", "Reject a shared source"),
            ("unresolved", "Leave unresolved"),
        ],
        widget=forms.RadioSelect,
    )
    comment = forms.CharField(
        label="Evidence for this decision",
        max_length=4000,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Cite the passage, reported common source or contrary evidence.",
    )


class ReuseReviewForm(forms.Form):
    decision = forms.ChoiceField(
        label="Do the outlined regions show visual reuse?",
        choices=[
            ("accepted", "Accept visual reuse"),
            ("rejected", "Reject visual reuse"),
            ("unresolved", "Leave unresolved"),
        ],
        widget=forms.RadioSelect,
    )


REVIEW_FORMS = {
    "source_dependence": SourceReviewForm,
    "image_similarity": ReuseReviewForm,
}


def current_comparisons(case, operation="source_dependence", *, include_history=False):
    versions = [OPERATIONS[operation].version]
    if operation == "source_dependence" and include_history:
        # A rules upgrade must not erase a reviewer's earlier warning.
        versions.append("1")
    results = successful_results(case).filter(
        run__operation=operation,
        run__method_version__in=versions,
        run_id=latest_successful_run_id(case, "run__equivalence_key"),
    )
    if operation == "image_similarity":
        return results.filter(
            data__items__0__label="Possible visual reuse",
            findings__case=case,
            findings__item_index=0,
            findings__hidden_from_catalogue=False,
        )
    return results.filter(run__status="complete")


def _difference_side(source, start, end):
    text = source.text
    if (
        type(start) is not int
        or type(end) is not int
        or not 0 <= start <= end <= len(text)
    ):
        return None
    # When one version has no text here, open the surrounding words instead.
    low, high = (
        (start, end) if start < end else (max(0, start - 30), min(len(text), end + 30))
    )
    links = []
    if source.derived_run_id:
        # Offsets in the concatenated extraction include a separator between
        # passages. Cite the adjacent entries if only that separator differs.
        ranges = source.anchor(start=low, end=high)["extraction_ranges"]
        if not ranges:
            ranges = source.anchor(start=max(0, low - 1), end=min(len(text), high + 1))[
                "extraction_ranges"
            ]
        for entry in ranges:
            index = entry["finding_index"]
            page = next(
                (a["page"] for a in entry["original_anchors"] if a.get("page")), None
            )
            label = f"Page {page}" if page else f"Entry {index + 1}"
            url = finding_url(source.item.case_id, source.derived_run_id, index)
            links.append((label, url))
    else:
        query = {"passage": f"{low}-{high}"}
        if source.attachment:
            query["audio_attachment"] = source.attachment.pk
        url = reverse(
            "core:evidence:detail",
            args=[source.item.case_id, source.kind, source.item.pk],
            query=query,
            fragment="cited-passage",
        )
        links.append(("Open passage" if start < end else "Open context", url))
    before = text[max(0, start - 81) : start].rsplit("\n", 1)[-1]
    after = text[end : end + 81].split("\n", 1)[0]
    return {
        "title": source.item.title,
        "start": start,
        "end": end,
        "before": "…" + before[-80:] if len(before) > 80 else before,
        "changed": text[start:end],
        "after": after[:80] + "…" if len(after) > 80 else after,
        "links": links,
    }


def _add_differences(request, context, item, sources):
    differences = item.get("differences")
    if not differences:
        return
    if not isinstance(differences, list) or len(item["source_ids"]) != 2:
        context["unavailable_differences"] = True
        return
    left, right = (sources[key] for key in item["source_ids"])
    page = Paginator(differences, 10).get_page(request.GET.get("difference_page"))
    history = context["review_query"].copy()
    if page.number > 1:
        history["difference_page"] = page.number
    reader = finding_url(
        context["case"].pk, context["run"].pk, item["index"], history=history
    ).partition("#")[0]
    rows = []
    for number, offsets in enumerate(page, page.start_index()):
        if not isinstance(offsets, list) or len(offsets) != 4:
            break
        pair = [
            _difference_side(left, *offsets[:2]),
            _difference_side(right, *offsets[2:]),
        ]
        if not all(pair):
            break
        rows.append(
            {
                "number": number,
                "sides": pair,
                "origin": f"{reader}#difference-{number}",
            }
        )
    if len(rows) != len(page):
        context["unavailable_differences"] = True
        return
    context["differences"] = rows
    context["difference_page"] = page


def add_reviews(request, context):
    case, result, items = context["case"], context["result"], context["items"]
    operation = context["run"].operation
    if operation == "image_similarity" and (
        not context["focused_finding"] or items[0]["label"] != "Possible visual reuse"
    ):
        return
    reviews = result.reviews.filter(
        case=case, item_index__in=[item["index"] for item in items]
    )
    latest = {
        row.item_index: row
        for row in reviews.select_related("reviewed_by__historical_attribution")
        .order_by("item_index", "-created_at", "id")
        .distinct("item_index")
    }
    sources = {source.id: source for source in context["sources"]}
    for item in items:
        item["source_review"] = latest.get(item["index"])
        if operation == "image_similarity":
            continue
        for link in item["sources"]:
            source = sources[link["id"]]
            link["original"] = source.attachment or source.item
            acquisition = result.data["acquisitions"][source.id]
            link["reported_source"] = acquisition["source"]
            link["partial_extraction"] = acquisition["partial_extraction"]
            if stamp := acquisition["collected_at"]:
                link["collected"] = parse_datetime(stamp)
            imported = getattr(source.item, "communication_context", None)
            if (
                imported
                and imported.case_id == case.pk
                and imported.message_id == source.item.pk
                and imported.source_document.case_id == case.pk
                and not imported.source_document.is_archived
                and imported.source_document.sha256 == imported.source_sha256
            ):
                link["imported"] = imported
    if not context["focused_finding"]:
        return
    if operation == "source_dependence":
        _add_differences(request, context, items[0], sources)
    context["historical_comparison"] = (
        not current_comparisons(case, operation).filter(pk=result.pk).exists()
    )
    context["review_form"] = REVIEW_FORMS[operation]()
    if current := items[0]["source_review"]:
        context["earlier_reviews"] = Paginator(
            reviews.exclude(pk=current.pk).select_related(
                "reviewed_by__historical_attribution"
            ),
            25,
        ).get_page(request.GET.get("review_page"))


def add_claim_warnings(case, result, items):
    """Warn only for a reviewed direct link covering the quoted support."""
    citations = {
        anchor["source_id"]: anchor
        for item in result.data.get("items", [])
        if item["label"] in {"Source claim", "Potentially supporting"}
        for anchor in item.get("anchors", [])
        if "start" in anchor and "end" in anchor
    }
    if len(citations) < 2:
        return
    # At most six claim inputs. Fetch only the latest review for each ordered pair.
    decisions = (
        AnalysisReview.objects.filter(
            case=case, result__in=current_comparisons(case, include_history=True)
        )
        .annotate(pair=raw_finding_item())
        .annotate(pair_ids=F("pair__source_ids"))
        .filter(pair_ids__contained_by=list(citations))
        .order_by("pair_ids", "-created_at", "id")
        .distinct("pair_ids")
        .select_related("result__run")
        .defer("result__data", "result__provenance", "comment")
    )
    seen = set()
    available = {}
    for review in sorted(decisions, key=lambda row: row.created_at, reverse=True):
        pair = frozenset(review.pair_ids)
        if pair in seen or len(pair) != 2:
            continue
        seen.add(pair)
        if review.decision != AnalysisReview.Decision.ACCEPTED:
            continue
        # A shared footer has no bearing on a claim elsewhere in the document.
        anchors = review.pair["anchors"]
        if any(
            "start" in anchor
            and (
                anchor["end"] <= citations[anchor["source_id"]]["start"]
                or anchor["start"] >= citations[anchor["source_id"]]["end"]
            )
            for anchor in anchors
        ):
            continue
        run = review.result.run
        if any(
            {key: value for key, value in entry.items() if key != "extraction_sha256"}
            not in result.run.inputs
            for entry in run.inputs
            if entry["id"] in pair
        ):
            continue
        if run.pk not in available:
            try:
                resolve_active_inputs(run, case)
            except AnalysisError:
                available[run.pk] = False
            else:
                available[run.pk] = True
        if not available[run.pk]:
            continue
        for item in items:
            if item["label"] == "Potentially supporting" and pair.intersection(
                item["source_ids"]
            ):
                item.setdefault(
                    "dependency_url", finding_url(case.pk, run.pk, review.item_index)
                )
