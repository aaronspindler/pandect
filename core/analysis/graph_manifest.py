"""Resolve and compare case-local graph manifests against current originals."""

import json
import re
from collections import Counter, defaultdict
from hashlib import sha256
from math import isfinite
from time import monotonic

from django.db.models import F, OuterRef, Subquery

from core.analysis.errors import AnalysisError
from core.analysis.findings import finding_row
from core.analysis.graph import _checked_citations, _cited_sources
from core.analysis.graph_leads import graph_findings
from core.analysis.navigation import retained_finding_url
from core.analysis.operations import OPERATIONS
from core.analysis.source_resolution import SourceResolutionCache
from core.evidence.types import CALL_KINDS, LOCATION_KINDS
from core.models import AnalysisFindingSource, AnalysisReview
from core.parsers import MAX_BYTES, preview_slot
from core.storage import verify_file_contents

MAX_LINKS = 100
MAX_POSITIONS = 1000
MAX_MANIFEST_BYTES = 256 * 1024
FORMAT = "pandect-graph-v1"


def digest(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _coordinates(anchor):
    # Never serialize a raw anchor. It can contain evidence text, filenames or URLs.
    fields = (
        "page",
        "start",
        "end",
        "line",
        "source_row",
        "finding_index",
        "start_ms",
        "end_ms",
    )
    row = {k: anchor[k] for k in fields if type(anchor.get(k)) is int}
    for name in ("start_seconds", "end_seconds"):
        pos = anchor.get(name)
        if type(pos) in (int, float) and 0 <= pos <= 1_000_000_000 and isfinite(pos):
            row[name] = pos
    if "region" in anchor:
        row["region"] = anchor["region"]
        if anchor.get("coordinate_space") in (
            "original_unoriented_pixels",
            "oriented_image",
        ):
            row["coordinate_space"] = anchor["coordinate_space"]
    return row


def _position(anchor):
    row = _coordinates(anchor)
    if parts := anchor.get("extraction_ranges"):
        row["extraction_ranges"] = [
            {
                k: part[k]
                for k in ("finding_index", "start", "end")
                if type(part.get(k)) is int
            }
            | {
                "original_anchors": [
                    _coordinates(original) for original in part["original_anchors"]
                ]
            }
            for part in parts
        ]
    return row


def _edge(finding, run, row, source, warning):
    record = source.attachment or source.item
    return {
        "finding": str(finding.pk),
        "run": str(run.pk),
        "result": str(finding.result_id),
        "number": finding.item_index + 1,
        "method": OPERATIONS[run.operation].label,
        "operation": run.operation,
        "basis": "AI suggestion" if row["ai_suggestion"] else "Derived finding",
        "relation": "cites",
        "direction": "finding-to-original",
        "source": str(source.id),
        "kind": source.kind,
        "original": str(source.item.pk),
        "attachment": str(source.attachment.pk) if source.attachment else None,
        "checksum": record.sha256,
        "audio_checksum": getattr(record, "audio_sha256", "") or None,
        "extraction": str(source.derived_result_id)
        if source.derived_result_id
        else None,
        "anchors": [
            _position(a)
            for a in finding.raw_item.get("anchors", [])
            if a["source_id"] == source.id
        ],
        "low_score": row["low_ocr_score"],
        "check_run": bool(warning),
    }


def _valid_reference(source):
    # Only canonical source keys and digests may enter the offline files.
    record = source.attachment or source.item
    checksums = (record.sha256, getattr(record, "audio_sha256", "") or record.sha256)
    return re.fullmatch(
        r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", source.id
    ) and all(re.fullmatch("[0-9a-f]{64}", value) for value in checksums)


def checked_findings(case, actor, keys, *, history):
    """Resolve the union once. A changed input removes the whole dependent finding."""
    candidates = graph_findings(case, show_leads=True, history=history).filter(
        pk__in=keys
    )
    if AnalysisFindingSource.objects.filter(case=case, finding__in=candidates)[
        MAX_LINKS * (2 if history else 1) :
    ].exists():
        raise AnalysisError("handoff_limit")
    # A sighting decision covers its whole result. Other decisions are item-specific.
    reviews = AnalysisReview.objects.filter(case=case, result_id=OuterRef("result_id"))
    candidates = candidates.annotate(
        item_review=Subquery(
            reviews.filter(item_index=OuterRef("item_index")).values("decision")[:1]
        ),
        group_review=Subquery(
            reviews.filter(item_index__isnull=True).values("decision")[:1]
        ),
        previous=F("result__run__previous_run_id"),
    ).order_by("pk")
    available = {}
    files = {}
    remaining = MAX_BYTES

    def verified(source):
        nonlocal remaining
        if not _valid_reference(source):
            return False
        record = source.attachment or source.item
        if not getattr(record, "file", None):
            return True
        key = (record._meta.label, record.pk)
        if key not in files:
            remaining -= record.byte_size
            if remaining < 0:
                raise AnalysisError("handoff_limit")
            try:
                verify_file_contents(
                    record,
                    case.pk,
                    checksum=getattr(record, "audio_sha256", "") or record.sha256,
                    deadline=deadline,
                )
                files[key] = True
            except AnalysisError as error:
                if error.code not in {"source_changed", "source_unavailable"}:
                    raise
                files[key] = False
        return files[key]

    cache = SourceResolutionCache(case, active_only=True, check_files=False)
    with preview_slot(actor.pk, case.pk):
        deadline = monotonic() + 2
        for finding, run, sources, warning, by_id in _checked_citations(
            case, candidates, cache, show_leads=True
        ):
            if not by_id or run.operation not in OPERATIONS:
                continue
            anchors = finding.raw_item.get("anchors", [])
            count = len(anchors) + sum(
                1 + len(part["original_anchors"])
                for anchor in anchors
                for part in anchor.get("extraction_ranges", [])
            )
            if count > MAX_POSITIONS:
                raise AnalysisError("handoff_limit")
            # A call attachment or message pins a serialized record as well
            # as any media. Recheck those fields even for whole-record links.
            full = {s.id for s in sources if s.attachment or s.kind == "text-message"}
            try:
                if full:
                    _cited_sources(run, full, cache)
                if any(
                    sha256(s.item.original_bytes()).hexdigest() != s.item.sha256
                    for s in sources
                    if s.kind in CALL_KINDS or s.kind in LOCATION_KINDS
                ):
                    continue
            except AnalysisError, AttributeError, KeyError, TypeError, ValueError:
                continue
            if finding.relationship is not None:
                review = finding.relationship.decision
            elif run.operation == "sighting_group":
                review = finding.group_review
            else:
                review = finding.item_review
            if review is not None and review not in AnalysisReview.Decision.values:
                continue
            if not all(verified(s) for s in sources):
                continue
            row = finding_row(
                finding.raw_item, finding.item_index, case, run, sources=sources
            )
            edges = [
                _edge(finding, run, row, s, warning)
                for s in sorted(sources, key=lambda source: source.id)
            ]
            available[str(finding.pk)] = {
                "links": edges,
                "url": retained_finding_url(
                    case.pk, run, finding.item_index, show_weak=True
                ),
                "digest": digest(edges),
                "review": review or "unreviewed",
                "previous": str(finding.previous) if finding.previous else None,
            }
    return available


def selection_references(available):
    return {
        key: {"digest": row["digest"], "review": row["review"]}
        for key, row in available.items()
    }


def _eligible(edge, accepted_only):
    return edge["review"] == "accepted" or (
        not accepted_only and edge["basis"] == "Derived finding"
    )


def encode_manifest(manifest):
    return json.dumps(manifest, indent=2)


def build_manifest(case, revision, available):
    links = []
    originals = defaultdict(set)
    held = held_ai = 0
    for key, ref in revision.references.items():
        row = available.get(key)
        if not row or ref["digest"] != row["digest"]:
            continue
        reviewed = [edge | {"review": ref["review"]} for edge in row["links"]]
        if not _eligible(reviewed[0], revision.accepted_only):
            held += 1
            if reviewed[0]["basis"] == "AI suggestion":
                held_ai += 1
            continue
        for edge in reviewed:
            originals[_original(edge)].add(key)
            links.append(edge)
    manifest = {
        "format": FORMAT,
        "case": str(case.pk),
        "selection": str(revision.selection),
        "version": revision.number,
        "accepted_only": revision.accepted_only,
        "coverage": {
            "findings": len({edge["finding"] for edge in links}),
            "links": len(links),
            "originals": len(originals),
            "shared": sum(len(s) > 1 for s in originals.values()),
            "held": held,
            "held_ai": held_ai,
        },
        "links": links,
    }
    if (
        len(links) > MAX_LINKS
        or len(encode_manifest(manifest).encode()) > MAX_MANIFEST_BYTES
    ):
        raise AnalysisError("handoff_limit")
    return manifest


def _original(edge):
    return (edge["kind"], edge["original"], edge["attachment"])


def _decision_key(edge):
    return edge["result"] if edge["operation"] == "sighting_group" else edge["finding"]


def compare_manifests(before, after, available):
    """Do not infer a replacement by similar text, filename or list order."""
    changes = {"Links": [], "Citations": [], "Review decisions": []}
    matches = set()
    strict = before["accepted_only"] or after["accepted_only"]
    left = [e for e in before["links"] if _eligible(e, strict)]
    right = [e for e in after["links"] if _eligible(e, strict)]

    def add(section, action, old=None, new=None):
        sides = []
        if old:
            sides.append(("Earlier", old))
        if new:
            sides.append(("Later", new))
        changes[section].append({"action": action, "sides": sides})

    def unmatched(action, *, old=None, new=None):
        for section in ("Links", "Citations"):
            add(section, action, old, new)

    def compare(old, new):
        for section, fields in (
            ("Links", ("finding", "relation", "direction")),
            ("Citations", ("source", "extraction", "anchors", "checksum")),
        ):
            if any(old[k] != new[k] for k in fields):
                add(section, "Changed", old, new)
        matches.add((_decision_key(old), _decision_key(new)))

    prior = {(e["finding"], e["source"]): e for e in left}
    additions = []
    for edge in right:
        old = prior.pop((edge["finding"], edge["source"]), None)
        if old:
            compare(old, edge)
        else:
            additions.append(edge)

    # Only join a uniquely matched, explicitly reprocessed citation to the
    # same acquisition. New, unrelated findings remain additions and removals.
    old_by_run = defaultdict(list)
    new_by_run = defaultdict(list)
    for edge in prior.values():
        old_by_run[edge["run"], edge["operation"], _original(edge)].append(edge)
    for edge in additions:
        previous = available[edge["finding"]]["previous"]
        new_by_run[previous, edge["operation"], _original(edge)].append(edge)
    for key, edges in new_by_run.items():
        if len(edges) == len(old_by_run.get(key, [])) == 1:
            compare(old_by_run.pop(key)[0], edges[0])
        else:
            for edge in edges:
                unmatched("Added", new=edge)
    for group in old_by_run.values():
        for edge in group:
            unmatched("Removed", old=edge)

    # A single review can cover several citations. Only carry it across a
    # one-to-one correction, never a split or merge of reviewed findings.
    earlier = {_decision_key(e): e for e in left}
    later = {_decision_key(e): e for e in right}
    matches.update((key, key) for key in earlier.keys() & later.keys())
    old_counts = Counter(old for old, _ in matches)
    new_counts = Counter(new for _, new in matches)
    for old_key, new_key in sorted(matches):
        if old_counts[old_key] != 1 or new_counts[new_key] != 1:
            continue
        old, new = earlier.pop(old_key), later.pop(new_key)
        if old["review"] != new["review"]:
            action = "Changed"
            if old["review"] == "unreviewed":
                action = "Added"
            if new["review"] == "unreviewed":
                action = "Removed"
            add("Review decisions", action, old, new)
    for edge in earlier.values():
        if edge["review"] != "unreviewed":
            add("Review decisions", "Removed", old=edge)
    for edge in later.values():
        if edge["review"] != "unreviewed":
            add("Review decisions", "Added", new=edge)
    return changes
