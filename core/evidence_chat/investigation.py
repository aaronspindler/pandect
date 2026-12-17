"""The turn-scoped tools available to the Cloudflare investigation Agent."""

import json
from hashlib import sha256

from django.db import DatabaseError, transaction
from django.db.models import Count, Q

from core.analysis.errors import AnalysisError
from core.analysis.inference_payloads import encode_json
from core.models import AnalysisRun

from . import activity, corpus, engine
from .checkpoints import authorize_turn, complete_turn, continue_turn, store_context
from .history import reply_context
from .search_scope import (
    REVIEW_TYPES,
    context_source_allowed,
    question_filters,
    review_filter_problem,
    review_prompt,
    search_term,
)

TOOLS = (
    "answer",
    "search",
    "follow",
    "reports",
    "leads",
    "open",
    "full_review",
    "propose_extraction",
)
DECISION = engine._object(
    action={"type": "string", "enum": list(TOOLS)},
    **engine.ANSWER["properties"],
    query=engine.TEXT,
    source={"type": "integer"},
    offset=engine.INTEGER,
)
# A schema constrains syntax. Give the model the meaning and defaults of
# each field as well, especially how to finish without making a claim.
ANSWER_FORMAT = (
    'Choose one action. Use this form to answer: {"action":"answer",'
    '"claims":[{"text":"One concise sentence answering the question.",'
    '"citations":[{"id":0,"quote":"A verbatim phrase or sentence","start":0}]}],'
    '"clarification":"","query":"","source":-1,"offset":0}. '
    "Replace placeholders with verified content from the records. Cite every "
    "record needed for the claim, using its numeric id and an exact quotation "
    "that includes the relevant context for each name or value. "
    "Respond in the question's language. Preserve the original wording and "
    "qualifiers in quotations. Check each part of the question against all "
    "records. Include a separate claim for every supported part, even when "
    "different sources answer them. "
    "A question about an unreviewed suggestion can be answered by explicitly "
    "attributing the hypothesis to that suggestion, without asserting it as fact. "
    "Before drafting a claim, check what each quoted value describes. "
    "A reference to a property can leave its value unstated. Never substitute "
    "a different fact about the same subject. Omit background that does "
    "not answer the question. If the detail is absent, choose answer "
    "with claims=[] and empty strings. Only ask for clarification when the "
    "question itself is ambiguous. "
    "Use follow only to trace a finding to its cited originals. "
)
MAX_STEPS = 5
MAX_WINDOWS = 10
WINDOW = 1200


def processing_coverage(case):
    from core.case_search.indexing import search_index_state

    statuses = (
        AnalysisRun.objects.filter(
            case=case, status__in=("queued", "running", "failed", "partial")
        )
        .order_by()
        .values("status")
        .annotate(total=Count("pk"))
    )
    coverage = {row["status"]: row["total"] for row in statuses}
    index_status = search_index_state(case)[1]
    if index_status in ("unprepared", "queued", "failed", "disabled_after_delete"):
        coverage["search_index"] = index_status
    return coverage


def relevant_gaps(turn, windows):
    from core.analysis.operations import OPERATIONS

    inputs = {
        (dep["kind"], dep["id"])
        for w in windows
        for dep in w.locator.get("dependencies", ())
    }
    if not inputs or not turn.plan.get("coverage"):
        return []
    sources = Q(pk__in=[])
    for kind, key in sorted(inputs)[:64]:
        sources |= Q(inputs__contains=[{"kind": kind, "evidence_id": key}])
    rows = (
        AnalysisRun.objects.filter(
            sources, case_id=turn.case_id, created_at__lte=turn.started_at
        )
        .filter(
            Q(finished_at__gt=turn.started_at)
            | Q(status__in=("queued", "running", "failed", "partial"))
        )
        .order_by("-created_at", "pk")
        .values("pk", "operation", "status", "finished_at")[:8]
    )
    return [
        {
            "run": str(row["pk"]),
            "method": OPERATIONS[row["operation"]].label
            if row["operation"] in OPERATIONS
            else row["operation"],
            "status": "pending"
            if row["finished_at"] and row["finished_at"] > turn.started_at
            else row["status"],
        }
        for row in rows
    ]


def _digest(value):
    return sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _read_window(turn, locator, start):
    return corpus.read_window(
        turn.case,
        locator,
        start,
        WINDOW,
        through=turn.started_at,
        approved_run=turn.plan.get("saved_extraction"),
    )


def _read(turn, refs):
    sources = dict(
        turn.sources.filter(
            case_id=turn.case_id, key__in=[r[0] for r in refs]
        ).values_list("key", "locator")
    )
    windows = []
    filters = question_filters(turn)
    for key, start in refs:
        loc = sources.get(key)
        if loc is None or not context_source_allowed(turn.case, loc, filters):
            raise AnalysisError("source_changed")
        row = _read_window(turn, loc, start)
        if row is None:
            raise AnalysisError("source_changed")
        windows.append(engine.Window(loc, start, row["text"]))
    return windows


def _windows(turn, pairs):
    out = []
    filters = question_filters(turn)
    for loc, start in pairs:
        if not context_source_allowed(turn.case, loc, filters):
            continue
        row = _read_window(turn, loc, start)
        if row and row["text"]:
            out.append(engine.Window(loc, start, row["text"]))
    return out


def _related(turn, query):
    from core.case_search.cloudflare import HostedSearchError
    from core.case_search.hosted import search
    from core.case_search.lifecycle import ITEM_FAILURES

    if turn.case.search_index_deleted:
        return []
    try:
        pairs = search(
            turn.case,
            turn.asked_by,
            query,
            through=turn.started_at,
            limit=6,
            filters=question_filters(turn),
            authorize_transfer=lambda: authorize_turn(turn),
            chat_scope=True,
            chat_turn=turn,
            coverage=turn.plan,
        )
    except HostedSearchError as exc:
        # Disabled or changed permissions stop the whole investigation. A
        # provider outage still leaves local results available to an allowed turn.
        authorize_turn(turn)
        if exc.code == "search_disabled":
            raise AnalysisError(exc.code) from None
        if exc.code == "search_preparing" or exc.code in ITEM_FAILURES:
            turn.plan["search_preparing"] = True
        else:
            turn.plan["related_unavailable"] = True
        return []
    return _windows(turn, pairs)


def _exact(turn, query, *, body_only=False, cursor=None):
    from core.case_search import exact

    from .search_budget import timed_query

    try:
        # Leave room for related search and authorization within the callback.
        with timed_query(seconds=45, error_code="chat_exact_timeout"):
            result = exact.search(
                turn.case,
                turn.asked_by,
                query,
                through=turn.started_at,
                filters=question_filters(turn),
                body_only=body_only,
                page_size=12,
                cursor=cursor,
            )
    except (DatabaseError, AnalysisError) as exc:
        if isinstance(exc, AnalysisError) and exc.code != "chat_exact_timeout":
            raise
        # A cancelled or timed-out SQL statement never constitutes a zero.
        turn.plan["exact_unavailable"] = True
        return None, []
    if result.stale:
        raise AnalysisError("source_changed")
    if result.cursor:
        return result, []
    if not result.complete:
        turn.plan["exact_incomplete"] = True
    pairs = {}
    for found, start, _ in result.hits:
        # Leave room for a separate set of ranked related passages. Re-read
        # canonical excerpts at the turn cutoff, never provider snippets.
        pairs.setdefault(found.locator["key"], (found.locator, max(0, start - 160)))
        if len(pairs) >= 4:
            break
    return result, _windows(turn, pairs.values())


def _search(turn, query):
    term = search_term(query)
    _, local = _exact(turn, term) if term else (None, [])
    related = _related(turn, query)
    # Keep separate passages from the same source, once per overlapping excerpt.
    windows = list(local)
    for w in related:
        if not any(
            w.locator["key"] == seen.locator["key"]
            and seen.start < w.start + len(w.text)
            and w.start < seen.start + len(seen.text)
            for seen in windows
        ):
            windows.append(w)
    return windows


def _check_count_revision(turn, case):
    from core.case_search.exact import source_revision

    current = source_revision(
        case, lock=True, body_only=turn.plan["exact_count"]["body_only"]
    )
    if current != turn.plan.get("count_revision"):
        raise AnalysisError("source_changed")


@transaction.atomic
def _continue_count(turn, result):
    case = authorize_turn(turn, lock=True)
    _check_count_revision(turn, case)
    # Only the local delivery receives this signed cursor. No examples or
    # provisional totals are published while more text remains to be searched.
    turn.plan.update(
        stage="count", count_cursor=result.cursor, count_scanned=result.scanned
    )
    activity.record(turn, "search")
    continue_turn(turn)


def resume_count(turn):
    from .engine_counts import count_terms

    authorize_turn(turn)
    saved = turn.plan["exact_count"]
    request = count_terms(turn.question)
    if not turn.plan.get("count_cursor") or request != (
        saved["query"],
        saved["record_type"],
    ):
        raise AnalysisError("source_changed")
    _count(turn, *request)


def _count(turn, query, record_type):
    from .engine_counts import count_summary

    body_only = record_type == "text-message"
    count = turn.plan["exact_count"] = {
        "query": query,
        "record_type": record_type,
        "body_only": body_only,
    }
    result, local = _exact(
        turn, query, body_only=body_only, cursor=turn.plan.pop("count_cursor", "")
    )
    if result:
        if result.source_revision != turn.plan.get("count_revision"):
            raise AnalysisError("source_changed")
        if result.cursor:
            return _continue_count(turn, result)
        count.update(
            records=result.records,
            occurrences=result.occurrences,
            complete=result.complete,
            missing=result.missing,
            partial_extractions=result.partial_extractions,
        )
    related = _related(turn, query)
    answer = engine.empty_answer(count_summary(count))
    # Related examples are a separate, bounded set of verified quotations.
    # They cannot add to the total, even when exact search was unavailable.
    keys = {w.locator["key"] for w in local}
    examples = []
    for w in related:
        key = w.locator["key"]
        quote = corpus.quote_text(w.locator, w.start, w.text, 240, body_only=body_only)
        if key in keys or not quote.strip():
            continue
        examples.append(w)
        keys.add(key)
        answer.setdefault("related", []).append(
            {"key": key, "start": w.start, "end": w.start + len(quote), "quote": quote}
        )
        if len(examples) == 3:
            break
    windows = local + examples
    _publish(turn, answer, windows, "exact_count")


@transaction.atomic
def _advance(turn, windows, tool):
    authorize_turn(turn, windows, lock=True)
    store_context(turn, windows)
    refs = turn.plan.get("agent_windows", [])
    added = [[w.locator["key"], w.start] for w in windows]
    turn.plan["agent_windows"] = [r for r in refs if r not in added] + added
    turn.plan["agent_windows"] = turn.plan["agent_windows"][-MAX_WINDOWS:]
    turn.plan.setdefault("agent_tools", []).append(tool)
    turn.plan.pop("agent_decision", None)
    turn.plan["relevant_gaps"] = relevant_gaps(
        turn, _read(turn, turn.plan["agent_windows"])
    )
    turn.plan["stage"] = "decide"
    activity.record(
        turn,
        {"follow": "follow_source", "leads": "follow_source", "open": "compare"}.get(
            tool, "search"
        ),
        windows,
    )
    continue_turn(turn)


def _leads(turn, case, *, source_id, term):
    from core.relationships import follow_leads

    filters = question_filters(turn)
    return [
        row
        for row in follow_leads(
            case,
            actor=turn.asked_by,
            through=turn.started_at,
            source_id=source_id,
            term=term,
            limit=4,
        )
        if context_source_allowed(case, row["locator"], filters)
    ]


def current_leads(turn, case):
    descriptions = []
    for saved in turn.plan.get("graph_checks", ()):
        leads = _leads(turn, case, source_id=saved["source_id"], term=saved["term"])
        if _digest(leads) != saved["digest"]:
            raise AnalysisError("source_changed")
        for row in leads:
            descriptions.append(
                {
                    key: row[key]
                    for key in (
                        "subject",
                        "predicate",
                        "object",
                        "status",
                        "qualification",
                        "quote",
                    )
                }
            )
    return descriptions


def _model(turn, body):
    policy = engine._string(body.get("instructions"), 2600, required=True)
    windows = _read(turn, turn.plan.get("agent_windows", []))
    history = reply_context(turn)
    choice, used = engine._request(
        turn,
        lambda w, **kw: authorize_turn(turn, w, **kw),
        ANSWER_FORMAT + policy + " Search has already run. Choose answer now if "
        "the records support a response. Give separate cited claims for "
        "conflicting accounts. Use a tool only for a specific new lead. "
        "Do not repeat a lookup. "
        "The full_review action asks the investigator to confirm scope. "
        "It cannot run a population review for this question.",
        {
            "question": turn.question,
            "history": history,
            "cutoff": turn.started_at.isoformat(),
            "case_processing_at_cutoff": turn.plan.get("coverage", {}),
            "search_gaps": [
                name
                for name in (
                    "exact_incomplete",
                    "exact_unavailable",
                    "search_preparing",
                    "related_unavailable",
                    "related_unverified",
                )
                if turn.plan.get(name)
            ],
            "source_processing_gaps": turn.plan.get("relevant_gaps", []),
            "tool_history": turn.plan["agent_tools"],
            "lookup_steps_remaining": max(0, MAX_STEPS - len(turn.plan["agent_tools"])),
            "relationship_leads": current_leads(turn, turn.case),
            "instruction_at_limit": (
                "Answer from cited evidence and identify any unresolved gap "
                "when no lookup steps remain."
            ),
        },
        DECISION,
        windows,
    )
    if choice.get("action") not in TOOLS or len(encode_json(choice)) > 32768:
        raise AnalysisError("model_result_structure")
    with transaction.atomic():
        authorize_turn(turn, used, lock=True)
        turn.plan["agent_decision"] = _digest(choice)
        turn.plan["agent_used"] = [[w.locator["key"], w.start] for w in used]
        turn.save(update_fields=["plan"])
    return choice


def _verified_answer(turn, choice, windows):
    return engine.verified_answer(
        turn,
        lambda fragments, **kw: authorize_turn(turn, fragments, **kw),
        choice,
        windows,
    )


@transaction.atomic
def _publish(turn, result, windows, reason):
    from .lineage import corroboration, forwarded_origins

    case = authorize_turn(turn, windows, lock=True)
    store_context(turn, windows)
    known = {w.locator["key"]: w.locator for w in windows}
    if turn.plan.get("exact_count"):
        _check_count_revision(turn, case)
        turn.plan.pop("count_scanned", None)
        activity.record(turn, "search", windows)
        for ref in result.get("related", ()):
            if not corpus.cite(case, known[ref["key"]], ref["start"], ref["quote"]):
                raise AnalysisError("source_changed")
    mark = forwarded_origins(case, known.values())
    support = []
    for claim in result["claims"]:
        refs = claim["citations"]
        support.append(
            corroboration([known[key] for key in {r["key"] for r in refs}], mark)
        )
        if any(
            not corpus.cite(case, known[r["key"]], r["start"], r["quote"]) for r in refs
        ):
            raise AnalysisError("source_changed")
    turn.plan["claim_support"] = support
    turn.plan["stop_reason"] = reason
    turn.plan["stage"] = "complete"
    turn.plan.pop("agent_decision", None)
    turn.mode = "clarification" if result["clarification"] else "ordinary"
    turn.total = turn.reviewed = turn.sources.filter(case=case).count()
    turn.gaps = turn.sources.filter(case=case).exclude(gap="").count()
    activity.record(turn, "publish")
    complete_turn(turn, result)


def _limited(turn):
    if turn.mode == "full":
        from .full_review import PENDING_REVIEW

        with transaction.atomic():
            case = authorize_turn(turn, lock=True)
            remaining = turn.sources.filter(
                case=case, status__in=PENDING_REVIEW
            ).update(
                status="unread", gap="The model usage limit interrupted this entry."
            )
            turn.gaps += remaining
            turn.plan.update(
                stage="verify",
                narrative=False,
                unreviewed=remaining,
                stop_reason="budget",
            )
            continue_turn(turn)
        return
    windows = _read(turn, turn.plan.get("agent_windows", []))
    _publish(
        turn,
        engine.empty_answer(
            "The investigation reached its usage or search limit before an answer "
            "could be verified."
        ),
        windows,
        "budget",
    )


def _review(turn):
    from . import engine_counts, full_review

    population, question = review_prompt(turn.question)
    filters, clarify = engine_counts.structured_question(turn, question)
    literal = engine_counts.literal_question(
        question, include_archived=turn.include_archived
    )
    clarify = clarify or review_filter_problem(turn.question)
    inferred = engine_counts.count_terms(turn.question)
    if not (filters or clarify or literal or population or inferred):
        return False
    scope = question_filters(turn)
    if population == "text-message" and not clarify:
        if scope.get("record_type", "text-message") != "text-message" or (
            filters and filters["kinds"] != ["text-message"]
        ):
            clarify = "Choose either messages or the specified record type."
        scope["record_type"] = "text-message"
    if inferred and not clarify:
        query, kind = inferred
        if not query:
            clarify = (
                "Which single word or phrase should I count? "
                "Use quotation marks and explicit type or date filters."
            )
        elif kind and scope.get("record_type", kind) != kind:
            clarify = "Choose one record type for this count."
        else:
            _count(turn, query, kind)
            return True
    if (
        not clarify
        and scope.get("record_type")
        and scope["record_type"] not in REVIEW_TYPES
    ):
        clarify = (
            "Use case search for this record type, "
            "or ask a question without a full review."
        )
    if clarify:
        _publish(turn, engine.empty_answer(clarification=clarify), [], "clarification")
        return True
    full_review.freeze_review(
        turn,
        question,
        filters or {},
        narrative=not filters and not literal,
        literal=literal,
        scope=scope,
    )
    return True


def _act(turn, decision):
    if not isinstance(decision, dict) or _digest(decision) != turn.plan.get(
        "agent_decision"
    ):
        raise AnalysisError("processing_cancelled")
    used = _read(turn, turn.plan["agent_used"])
    authorize_turn(turn, used)
    tool = decision["action"]
    if tool == "full_review":
        return _publish(
            turn,
            engine.empty_answer(
                clarification=(
                    "This question needs a wider evidence review. "
                    "Choose a review scope and send the question again."
                )
            ),
            used,
            "review_intent_required",
        )
    if tool == "answer":
        return _publish(turn, _verified_answer(turn, decision, used), used, "answered")
    if len(turn.plan["agent_tools"]) >= MAX_STEPS:
        return _limited(turn)
    index = decision.get("source")
    selected = used[index] if type(index) is int and 0 <= index < len(used) else None
    if tool in ("open", "follow", "reports", "propose_extraction") and not selected:
        raise AnalysisError("model_citation_source")
    if tool == "open":
        offset = decision.get("offset")
        if type(offset) is not int or not 0 <= offset < selected.locator["length"]:
            raise AnalysisError("model_citation_source")
        windows = _windows(turn, [(selected.locator, offset)])
    elif tool == "follow":
        from .corpus_navigation import linked_materials

        links = linked_materials(
            turn.case,
            selected.locator,
            turn.question,
            through=turn.started_at,
            filters=question_filters(turn),
        )
        filters = question_filters(turn)
        windows = [
            engine.Window(link.locator, 0, link.text)
            for link in links
            if context_source_allowed(turn.case, link.locator, filters)
        ]
    elif tool == "reports":
        from .analysis_reports import (
            eligible_results,
            overlapping_results,
            read_analysis_material,
        )

        windows = []
        if not question_filters(turn):
            results = overlapping_results(
                eligible_results(turn.case).filter(created_at__lte=turn.started_at),
                turn.case,
                [selected.locator],
            )
            for key in results.order_by("-created_at", "pk").values_list(
                "pk", flat=True
            )[:6]:
                report = read_analysis_material(
                    turn.case, key, 0, WINDOW, through=turn.started_at
                )
                if report:
                    windows.append(engine.Window(report.locator, 0, report.text))
    elif tool == "leads":
        query = engine._string(decision.get("query"), 200)
        source_id = selected.locator.get("evidence_id") if selected else None
        leads = _leads(turn, turn.case, source_id=source_id, term=query)
        windows = _windows(turn, [(r["locator"], r["start"]) for r in leads])
        turn.plan.setdefault("graph_checks", []).append(
            {
                "source_id": source_id,
                "term": query,
                "digest": _digest(leads),
            }
        )
    elif tool == "propose_extraction":
        from .proposals import prepare_agent_proposal

        reason = engine._string(decision.get("query"), 300, required=True)
        result = _verified_answer(turn, decision, used)
        prepare_agent_proposal(turn, selected, reason, used, result)
        return _publish(turn, result, used, "processing_gap")
    else:
        query = engine._string(decision.get("query"), 300, required=True)
        windows = _search(turn, query)
    _advance(turn, windows, tool)


def step(turn, body):
    op = body["operation"]
    if "selected_evidence" in turn.plan and op not in ("review", "verify"):
        raise AnalysisError("processing_cancelled")
    try:
        if op == "start":
            if _review(turn):
                return
            hints = []
            history = reply_context(turn, hints=hints)
            if history:
                turn.plan["history_digest"] = sha256(encode_json(history)).hexdigest()
            windows = _windows(turn, hints[:3]) + _search(turn, turn.question)
            _advance(turn, windows, "search")
        elif op == "model":
            return _model(turn, body)
        elif op == "act":
            _act(turn, body.get("decision"))
        elif op == "approved_extraction":
            from .proposals import approved_agent_passages

            _advance(turn, approved_agent_passages(turn), "approved_extraction")
        else:
            from .full_review import review_batch, verify_batch

            if op == "literal_result":
                return review_batch(turn, literal_result=body)
            if op == "review":
                return review_batch(turn)
            verify_batch(turn)
    except AnalysisError as exc:
        if exc.code != "chat_budget_exhausted":
            raise
        _limited(turn)
        # The Agent's stale follow-up cannot publish after this terminal write.
        return {"action": "answer"}
