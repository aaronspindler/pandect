"""Freeze, inspect and verify an exhaustive Evidence Chat review."""

import re
from hashlib import sha256

from django.db import connection, transaction
from django.db.models import Count, Window
from django.db.models.functions import RowNumber

from core.analysis.errors import AnalysisError
from core.analysis.inference_payloads import encode_json
from core.models import ChatMatch, ChatSource

from . import activity, corpus, engine, engine_counts
from .checkpoints import (
    authorize_turn,
    clear_lookup,
    complete_turn,
    continue_turn,
    evidence_versions,
    source_row,
)
from .passage_windows import WINDOW
from .search_scope import FULL_REVIEW_VERSION, question_filters

OVERLAP = 120
REVIEW_BATCH = 4
MANIFEST_BATCH = 64
STRUCTURED_BATCH = 64
LITERAL_CITATIONS_PER_RECORD = 4
PENDING_REVIEW = ("pending", "pending_hit")


def freeze_review(turn, question, filters, *, narrative, literal, scope):
    turn.mode = "full"
    clear_lookup(turn)
    turn.plan.update(
        stage="review",
        review_version=FULL_REVIEW_VERSION,
        explicit_population_review=True,
        question=question,
        filters=filters,
        narrative=narrative,
        review_kind="structured" if filters else "interpretive",
        manifest={"record_type": scope.get("record_type")},
    )
    if literal:
        turn.plan.update(review_kind="literal", literal=literal)
    _freeze_page(turn)


def _manifest_page(turn, case, scope, cursor):
    """Limit candidates before resolving storage, passages and source dependencies."""
    filters = turn.plan["filters"]
    candidates = corpus.candidate_rows(
        case,
        turn.include_archived,
        turn.started_at,
        scope,
        filters.get("kinds"),
        filters
        if engine_counts.is_filtered_count(turn.plan["question"], filters)
        else None,
    )
    selected = []
    remaining = MANIFEST_BATCH
    for surface, kind, queryset in candidates:
        if cursor:
            if cursor[:2] != [surface, kind]:
                continue
            queryset = queryset.filter(pk__gt=cursor[2])
            cursor = None
        keys = list(queryset.order_by("pk").values_list("pk", flat=True)[:remaining])
        if not keys:
            continue
        selected.append((surface, kind, queryset.filter(pk__in=keys)))
        remaining -= len(keys)
        if not remaining:
            return selected, [surface, kind, str(keys[-1])]
    if cursor:
        raise AnalysisError("source_changed")
    return selected, None


def _freeze_page(turn):
    activity.record(turn, "select")
    manifest = turn.plan["manifest"]
    scope = question_filters(turn)
    if record_type := manifest["record_type"]:
        scope["record_type"] = record_type
    nested = connection.in_atomic_block
    with transaction.atomic():
        if not nested:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        case = authorize_turn(turn)
        if manifest.get("restart"):
            pending = turn.sources.filter(case=case, status="pending")
            keys = list(pending.values_list("pk", flat=True)[:MANIFEST_BATCH])
            pending.filter(pk__in=keys).delete()
            if pending.exists():
                authorize_turn(turn, lock=True)
                continue_turn(turn)
                return
            manifest.pop("restart")
        versions = evidence_versions(case)
        if manifest.get("versions", versions) != versions:
            raise AnalysisError("source_changed")
        selected, next_cursor = _manifest_page(
            turn, case, scope, manifest.get("cursor")
        )
        locators = corpus.discover(
            case,
            turn.include_archived,
            through=turn.started_at,
            review=True,
            filters=scope,
            selected_rows=selected,
        )
        ChatSource.objects.bulk_create(
            [source_row(turn, locator, "pending") for locator in locators]
        )
        # Serialize with deletion and reject a changed snapshot. No review or
        # published total may use a partly prepared manifest.
        authorize_turn(turn, lock=True)
        if evidence_versions(case, lock=True) != versions:
            raise AnalysisError("source_changed")
        if next_cursor:
            manifest.update(cursor=next_cursor, versions=versions)
        else:
            turn.plan.pop("manifest")
            turn.total = turn.sources.filter(case=case, status="pending").count()
        continue_turn(turn)


def _checked_review(turn, windows, spans):
    try:
        return engine.review(
            turn,
            lambda _, **kw: authorize_turn(turn, spans, review=True, **kw),
            turn.plan["question"],
            windows,
        )
    except AnalysisError as error:
        if error.code not in (
            "model_content_limit",
            "gateway_input_limit",
        ):
            raise
        if len(windows) == 1:
            return [("uncertain", [])]
        split = len(windows) // 2
        return _checked_review(turn, windows[:split], spans) + _checked_review(
            turn, windows[split:], spans
        )


def _read_review_spans(turn, pending, filters, *, literal=False):
    """Read nearby excerpts once and retain their shared verification span."""
    work = []
    readable = []
    spans = []
    for source in pending:
        slots = REVIEW_BATCH - len(readable)
        if not filters and not slots:
            break
        gap = "" if filters else source.gap
        start = source.locator.get("metadata_start", 0) if filters else source.cursor
        piece = corpus.read_window(
            turn.case,
            source.locator,
            start,
            1200 if filters else WINDOW + (slots - 1) * (WINDOW - OVERLAP),
            include_archived=turn.include_archived,
            review=True,
            literal=literal,
            through=turn.started_at,
        )
        windows = []
        if piece is None:
            gap = "This source version could no longer be read."
        elif text := piece["text"]:
            if "verified_body" in piece:
                source.locator["verified_body"] = piece["verified_body"]
            span = engine.Window(source.locator, start, text)
            spans.append(span)
            if filters:
                windows.append(span)
            else:
                # Read and hash one contiguous span per source while retaining
                # the provider's existing excerpt size and overlap.
                for offset in range(0, len(text), WINDOW - OVERLAP):
                    excerpt = text[offset : offset + WINDOW]
                    windows.append(
                        engine.Window(
                            source.locator,
                            start + offset,
                            excerpt,
                            literal_ranges=piece.get("literal_ranges", ()),
                        )
                    )
                    if offset + len(excerpt) == len(text):
                        break
            readable.extend(windows)
        work.append((source, windows, gap))
    return work, readable, spans


def _literal_batch(term, windows):
    records = [
        {
            "text": window.text,
            "start": window.start,
            "length": window.locator["length"],
            "ranges": window.literal_ranges,
        }
        for window in windows
    ]
    identities = [(w.locator["key"], w.locator["version"]) for w in windows]
    digest = sha256(encode_json([identities, records, term])).hexdigest()
    return {"literal": term, "batch": digest, "records": records}


def _literal_citations_in_window(window, expected, left, right):
    """Reproduce the Worker's capped, ordered matches, including negative results."""
    citations = []
    cursor = 0
    while match := expected.search(window.text, cursor):
        start, end = window.start + match.start(), window.start + match.end()
        clipped = (left and match.start() == 0 and window.start) or (
            right and match.end() == len(window.text) and end < window.locator["length"]
        )
        if clipped or not any(
            first <= start and end <= last for first, last in window.literal_ranges
        ):
            # An ineligible span can overlap the first eligible value.
            cursor = match.start() + 1
            continue
        citations.append({"start": start, "end": end, "quote": match[0]})
        if len(citations) == LITERAL_CITATIONS_PER_RECORD:
            break
        cursor = match.end()
    return citations


def _literal_results(reply, batch, windows):
    if reply.get("batch") != batch["batch"]:
        raise AnalysisError("source_changed")
    rows = reply.get("offsets")
    if not isinstance(rows, list) or len(rows) != len(windows):
        raise AnalysisError("model_result_structure")
    term = batch["literal"]
    left = r"(?<!\w)" if re.match(r"\w", term[0]) else ""
    right = r"(?!\w)" if re.match(r"\w", term[-1]) else ""
    expected = re.compile(left + re.escape(term) + right, re.IGNORECASE)
    outcomes = []
    for window, offsets in zip(windows, rows, strict=True):
        if not isinstance(offsets, list) or len(offsets) > LITERAL_CITATIONS_PER_RECORD:
            raise AnalysisError("model_result_structure")
        citations = _literal_citations_in_window(window, expected, left, right)
        if any(type(offset) is not int for offset in offsets) or offsets != [
            hit["start"] - window.start for hit in citations
        ]:
            raise AnalysisError("model_quote_mismatch")
        outcomes.append(("match" if citations else "miss", citations))
    return outcomes


def review_batch(turn, *, literal_result=None):
    if "manifest" in turn.plan:
        if literal_result is not None:
            raise AnalysisError("source_changed")
        return _freeze_page(turn)
    filters = turn.plan["filters"]
    literal = turn.plan.get("literal")
    order = "locator__position" if "selected_evidence" in turn.plan else "pk"
    pending = list(
        turn.sources.filter(case=turn.case_id, status__in=PENDING_REVIEW).order_by(
            order
        )[: STRUCTURED_BATCH if filters else REVIEW_BATCH]
    )
    if not pending:
        if turn.plan.get("narrative"):
            _draft_review(turn)
        verify_batch(turn)
        return
    work, readable, spans = _read_review_spans(
        turn, pending, filters, literal=bool(literal)
    )
    activity.record(turn, "review", spans)
    outcomes = []
    if filters:
        evaluated = engine_counts.evaluate(
            turn.case, pending, filters, through=turn.started_at
        )
        for source, windows, _ in work:
            if windows:
                w = windows[0]
                outcome = evaluated.get(source.evidence_id, "miss")
                citations = []
                if outcome == "match":
                    citations.append(
                        {
                            "start": w.start,
                            "end": w.start + len(w.text),
                            "quote": w.text,
                        }
                    )
                outcomes.append((outcome, citations))
    elif literal and readable:
        batch = _literal_batch(literal, readable)
        if literal_result is None:
            authorize_turn(turn, spans, review=True)
            return batch
        outcomes = _literal_results(literal_result, batch, readable)
    elif literal_result is not None:
        raise AnalysisError("source_changed")
    elif readable:
        outcomes = _checked_review(turn, readable, spans)

    with transaction.atomic():
        # Permission and every excerpt are rechecked under the case lock;
        # stale deliveries cannot advance a cursor or publish any match.
        case = authorize_turn(turn, spans, lock=True, review=True)
        counts, seen = _literal_citations(turn, work) if literal else ({}, set())
        verified = iter(outcomes)
        hits = []
        for source, windows, gap in work:
            matched = source.status == "pending_hit"
            for _ in windows:
                outcome, refs = next(verified)
                matched |= outcome == "match"
                if outcome == "uncertain":
                    gap = (
                        "This record has no known time in the requested timezone."
                        if filters
                        else "Some material could not be interpreted for this question."
                    )
                for ref in refs:
                    if literal:
                        key = source.pk, ref["start"], ref["end"]
                        count = counts.get(source.record_key, 0)
                        if count >= LITERAL_CITATIONS_PER_RECORD or key in seen:
                            continue
                        counts[source.record_key] = count + 1
                        seen.add(key)
                    hits.append(
                        ChatMatch(
                            case=case,
                            turn=turn,
                            source=source,
                            start=ref["start"],
                            end=ref["end"],
                            quote=ref["quote"],
                        )
                    )
            source.gap = gap
            consumed = source.cursor
            if windows:
                last = windows[-1]
                consumed = (source.cursor if filters else last.start) + len(last.text)
            if not filters and windows and consumed < source.locator["length"]:
                source.cursor = max(source.cursor + 1, consumed - OVERLAP)
                if literal and matched:
                    source.status = "pending_hit"
            else:
                source.cursor = consumed
                source.status = (
                    "match"
                    if matched or source.hits.filter(case=case, turn=turn).exists()
                    else "gap"
                    if gap
                    else "miss"
                )
                turn.reviewed += 1
                turn.gaps += bool(gap)
        ChatMatch.objects.bulk_create(hits, ignore_conflicts=True)
        ChatSource.objects.bulk_update(
            [source for source, _, _ in work], ("status", "gap", "cursor", "locator")
        )
        continue_turn(turn)


def _literal_citations(turn, work):
    """Keep one shared citation budget across all surfaces of a record."""
    hits = turn.hits.filter(
        case_id=turn.case_id,
        source__case_id=turn.case_id,
        source__turn=turn,
        source__record_key__in={source.record_key for source, _, _ in work},
    )
    counts = dict(hits.values_list("source__record_key").annotate(Count("pk")))
    room = [
        source.pk
        for source, _, _ in work
        if counts.get(source.record_key, 0) < LITERAL_CITATIONS_PER_RECORD
    ]
    seen = set(hits.filter(source_id__in=room).values_list("source_id", "start", "end"))
    return counts, seen


def _draft_review(turn):
    """Give a narrative request a cited answer and retain the entire match ledger."""
    examples = turn.hits.filter(
        case_id=turn.case_id, source__turn=turn, source__case_id=turn.case_id
    ).select_related("source")
    if "selected_evidence" in turn.plan:
        # Take one hit per choice before taking further passages or messages.
        # A finding can share an original with a selected document or message.
        group = "source__locator__selection_index"
        examples = examples.annotate(
            sample_order=Window(
                RowNumber(),
                partition_by=group,
                order_by=["source__locator__position", "start", "pk"],
            )
        ).order_by("sample_order", group)
    else:
        examples = examples.order_by("source__record_key", "start", "pk").distinct(
            "source__record_key"
        )
    windows = [
        engine.Window(hit.source.locator, hit.start, hit.quote) for hit in examples[:8]
    ]
    if windows:
        activity.record(turn, "summary", windows)

        def authorize_examples(fragments, **kwargs):
            return authorize_turn(turn, fragments, **kwargs)

        draft, used = engine.representative_answer(
            turn,
            authorize_examples,
            turn.plan["question"],
            windows,
        )
        authorize_turn(turn, used)
        turn.plan["draft"] = draft
        turn.plan["examples"] = len(used)


def verify_batch(turn):
    """Verify outside the case lock and pin the revisions at publication."""
    activity.record(turn, "verify")
    case = authorize_turn(turn)
    versions = evidence_versions(case)
    accounted = turn.sources.filter(case=case).exclude(status="context")
    candidates = accounted.order_by("pk")
    if turn.plan.get("unreviewed"):
        # An untouched entry has supplied no model input, claim or match.
        # The saved reply still validates its manifest membership in PostgreSQL.
        candidates = candidates.exclude(status="unread", cursor=0)
    cursor = turn.plan.get("verified_through")
    if cursor and turn.plan.get("verify_versions") == versions:
        candidates = candidates.filter(pk__gt=cursor)
    page = list(candidates[:STRUCTURED_BATCH])
    for source in page:
        valid = corpus.read_window(
            case,
            source.locator,
            0,
            1,
            include_archived=turn.include_archived,
            through=turn.started_at,
        )
        if valid is None and source.status != "gap":
            raise AnalysisError("source_changed")
    with transaction.atomic():
        authorize_turn(turn, lock=True)
        current_versions = evidence_versions(case, lock=True)
        turn.plan["stage"] = "verify"
        turn.plan["verify_versions"] = current_versions
        if current_versions != versions:
            turn.plan.pop("verified_through", None)
            continue_turn(turn)
        elif len(page) == STRUCTURED_BATCH:
            turn.plan["verified_through"] = str(page[-1].pk)
            continue_turn(turn)
        else:
            _finish_review(turn, accounted)


def _finish_review(turn, accounted):
    if (
        turn.reviewed + turn.plan.get("unreviewed", 0) != turn.total
        or accounted.filter(status__in=PENDING_REVIEW).exists()
    ):
        raise AnalysisError("source_changed")
    records = accounted.filter(status="match").values("record_key").distinct().count()
    if turn.plan.get("unreviewed"):
        # A long source can have durable cited hits even when its later excerpts
        # were outside the approved generation budget.
        records = (
            turn.hits.filter(case=turn.case, source__turn=turn, source__case=turn.case)
            .values("source__record_key")
            .distinct()
            .count()
        )
    turn.plan.setdefault("stop_reason", "review_complete")
    turn.plan["matched_records"] = records
    turn.plan["stage"] = "complete"
    total_records = accounted.values("record_key").distinct().count()
    if turn.plan["filters"]:
        summary = f"{records} matching records in the reviewed scope."
    else:
        summary = (
            f"The review identified {records} distinct matching records "
            f"among {total_records} reviewed."
        )
    if turn.plan.get("unreviewed"):
        summary = (
            f"The review reached its model usage limit. Fully reviewed "
            f"{turn.reviewed} of {turn.total} source entries. "
            f"{records} distinct records have cited matches."
        )
        turn.plan["stop_reason"] = "budget"
    if turn.gaps:
        unit = "source entry" if turn.gaps == 1 else "source entries"
        summary += f" Coverage is incomplete for {turn.gaps} {unit}."
    draft = turn.plan.pop("draft", None) or engine.empty_answer()
    if n := turn.plan.get("examples"):
        unit = "quotation" if "selected_evidence" in turn.plan else "matching record"
        if n != 1:
            unit += "s"
        if "selected_evidence" in turn.plan and not draft.get("claims"):
            summary += f" No answer was verified from {n} representative {unit}."
        else:
            summary += f" The narrative uses {n} representative {unit}."
    if draft.get("summary"):
        summary += " " + draft["summary"]
    draft["summary"] = summary
    complete_turn(turn, review_answer(turn, draft))


def review_answer(turn, answer):
    """Keep unchecked model prose out of new, resumed and saved selections."""
    lead = "Review the sources with incomplete coverage." if turn.gaps else ""
    if "selected_evidence" in turn.plan:
        if not lead and not answer.get("claims"):
            lead = "Ask a more specific question about the selected evidence."
        return answer | {"lead": lead, "clarification": ""}
    return answer | {"lead": answer.get("lead") or lead}
