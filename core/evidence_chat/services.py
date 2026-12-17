"""Create and inspect case-shared chat turns using current case permissions."""

from uuid import UUID, uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone

from cases.permissions import get_case, require_verified_email
from core.analysis.errors import AnalysisError
from core.analysis.published import archived_result_ids
from core.evidence.queries import active_at_cutoff, scoped_evidence
from core.evidence.types import KINDS
from core.models import AnalysisResult, ChatMatch, ChatSource, ChatTurn, EvidenceChat

from . import ai, checkpoints, corpus, full_review, selected
from .search_scope import FULL_REVIEW_VERSION, review_restart_code


def _edit_case(actor, case_id, *, lock=True):
    case = get_case(actor, case_id, edit=True, lock=lock)
    require_verified_email(actor, "Verify your email before asking a case question.")
    return case


def submission_route(case, *, turn=None):
    return ai.turn_execution(case)


def _route(case, expected, *, turn=None):
    selected = submission_route(case, turn=turn)
    if expected is not None and selected != expected:
        raise AnalysisError("execution_changed")
    return selected


def _require_idle(chat):
    if chat.turns.filter(status__in=("queued", "running")).exists():
        raise ValidationError("Wait for the current reply before asking a follow-up.")


@transaction.atomic
def submit_turn(
    actor,
    case_id,
    question,
    *,
    submission_id,
    chat_id=None,
    expected_route=None,
    update_of=None,
    selected_evidence=None,
):
    case = _edit_case(actor, case_id)
    if not isinstance(question, str) or not 0 < len(question.strip()) <= 2000:
        raise ValidationError("Enter a question of up to 2,000 characters.")
    question = question.strip()
    if update_of:
        prior = get_object_or_404(
            ChatTurn,
            case=case,
            chat_id=chat_id,
            chat__case=case,
            pk=update_of,
            status="complete",
        )
        if (
            prior.question != question
            or prior.plan.get("selected_evidence") != selected_evidence
        ):
            raise ValidationError("The question to update changed.")
    try:
        submission_id = UUID(str(submission_id))
    except ValueError, TypeError:
        raise ValidationError("The submission reference is invalid.") from None
    submissions = ChatTurn.objects.filter(
        case=case, asked_by=actor, submission_id=submission_id
    )
    existing = submissions.filter(chat__case=case).first()
    if existing:
        correct_chat = (
            str(existing.chat_id) == str(chat_id) if chat_id else existing.ordinal == 1
        )
        if (
            correct_chat
            and existing.question == question
            and existing.plan.get("selected_evidence") == selected_evidence
            and existing.plan.get("updated_from")
            == (str(update_of) if update_of else None)
        ):
            return existing
        raise ValidationError("This submission reference has already been used.")
    from core.case_search.exact import source_revision

    from .engine_counts import count_terms
    from .investigation import processing_coverage

    execution, revision = _route(case, expected_route)
    if chat_id:
        chat = get_object_or_404(EvidenceChat, pk=chat_id, case=case)
        _require_idle(chat)
        previous = chat.turns.order_by("-ordinal").only("ordinal", "plan").first()
        if previous and previous.plan.get("selected_evidence") != selected_evidence:
            raise ValidationError("Start a new chat to change the selected evidence.")
        ordinal = previous.ordinal + 1 if previous else 1
    else:
        chat = EvidenceChat.objects.create(
            case=case, created_by=actor, title=" ".join(question.split())[:160]
        )
        ordinal = 1
    selection = None
    if selected_evidence is not None:
        selected.check_question(question)
        if not isinstance(selected_evidence, dict):
            raise ValidationError("Review the selection again.")
        selection = selected.resolve(case, selected_evidence.get("choices"))
        if selection.snapshot != selected_evidence:
            raise ValidationError("The evidence changed. Review the selection again.")
    plan = {
        "timezone": timezone.get_current_timezone_name(),
        "agent_version": 1,
        "coverage": {} if selection else processing_coverage(case),
        "cutoff_versions": checkpoints.evidence_versions(case),
    }
    if update_of:
        plan["updated_from"] = str(update_of)
    if selection:
        plan.update(
            selected_evidence=selection.snapshot,
            stage="review",
            review_version=FULL_REVIEW_VERSION,
            review_kind="interpretive",
            question=question,
            filters={},
            narrative=True,
        )
    elif count := count_terms(question):
        plan["count_revision"] = source_revision(
            case, body_only=count[1] == "text-message"
        )
    try:
        with transaction.atomic():
            turn = ChatTurn.objects.create(
                case=case,
                chat=chat,
                ordinal=ordinal,
                asked_by=actor,
                question=question,
                submission_id=submission_id,
                execution=execution,
                plan=plan,
                mode="full" if selection else "",
                total=len(selection.locators) if selection else 0,
                approval_revision=revision,
            )
    except IntegrityError:
        if submissions.exists():
            raise ValidationError(
                "This submission reference has already been used."
            ) from None
        raise
    if selection:
        ChatSource.objects.bulk_create(
            [checkpoints.source_row(turn, loc, "pending") for loc in selection.locators]
        )
    checkpoints.enqueue_turn(turn)
    return turn


def validate_retry(case, turn, selected_route, *, lock=False):
    """Check a failed turn for display and again under the case lock on retry."""
    if turn.include_archived:
        raise ValidationError("Ask a new question to use active evidence.")
    if code := review_restart_code(turn):
        raise AnalysisError(code)
    if turn.plan.get("count_revision") and turn.error_code == "source_changed":
        raise ValidationError(
            "Case material changed. Ask the question again to count current evidence."
        )
    if "selected_evidence" in turn.plan:
        selected.checked(turn)
    if turn.chat.turns.filter(ordinal__gt=turn.ordinal).exists():
        raise ValidationError("Ask the question again at the end of this chat.")
    _require_idle(turn.chat)
    if selected_route[:2] != (
        turn.execution,
        turn.approval_revision,
    ):
        raise ValidationError(
            "AI settings changed. Ask a new question using the current settings."
        )
    # The worker continues under the person who asked the question. Revoked
    # requesters can never be revived by a collaborator retrying a delivery.
    try:
        _edit_case(turn.asked_by, case.pk, lock=lock)
    except Http404, PermissionDenied:
        raise ValidationError(
            "The original investigator has lost access. Ask a new question."
        ) from None


@transaction.atomic
def retry_turn(actor, case_id, chat_id, turn_id, *, expected_route=None):
    case = _edit_case(actor, case_id)
    turn = get_object_or_404(
        ChatTurn.objects.select_for_update(of=("self",)),
        pk=turn_id,
        case=case,
        chat_id=chat_id,
        chat__case=case,
    )
    if turn.status != "failed":
        return turn
    validate_retry(case, turn, _route(case, expected_route, turn=turn), lock=True)
    if (manifest := turn.plan.get("manifest")) and manifest.get(
        "versions"
    ) != checkpoints.evidence_versions(case, lock=True):
        # Discard the provisional inventory in bounded deliveries. Selection
        # will then resume from the original cutoff with the same filters.
        turn.plan["manifest"] = {
            "record_type": manifest["record_type"],
            "restart": True,
        }
    turn.status = "queued"
    turn.delivery_token = uuid4()
    turn.error_code = ""
    turn.completed_at = None
    turn.save(
        update_fields=["status", "delivery_token", "error_code", "completed_at", "plan"]
    )
    checkpoints.enqueue_turn(turn)
    return turn


@transaction.atomic
def recover_interrupted_delivery(turn_id, reviewed_token):
    """Replace a confirmed delivery under the original requester's current access."""
    turn = ChatTurn.objects.select_related("asked_by").get(pk=turn_id)
    case = _edit_case(turn.asked_by, turn.case_id)
    turn = ChatTurn.objects.select_for_update().get(
        pk=turn_id, case=case, chat__case=case
    )
    if (
        turn.status not in {ChatTurn.Status.QUEUED, ChatTurn.Status.RUNNING}
        or turn.delivery_token != reviewed_token
    ):
        raise AnalysisError("chat_delivery_changed")
    ai.check_execution(turn, case)
    if "selected_evidence" in turn.plan:
        selected.checked(turn)
    turn.delivery_token = uuid4()
    turn.save(update_fields=["delivery_token"])
    checkpoints.enqueue_turn(turn)


def _citation(case, source, ref, *, read=None):
    if not isinstance(ref, dict) or source is None:
        return None
    start, end, quote = ref.get("start"), ref.get("end"), ref.get("quote")
    if (
        type(start) is not int
        or start < 0
        or not isinstance(quote, str)
        or not quote
        or end != start + len(quote)
    ):
        return None
    from core.case_search.exact import origin_label

    citation = corpus.cite(
        case, source.locator, start, quote, read=read, with_attribution=True
    )
    if citation:
        loc = source.locator
        citation["origin"] = origin_label(loc)
        if (
            loc["surface"] in ("finding", "passage")
            and loc["kind"] in KINDS
            and loc["evidence_id"]
        ):
            citation["original_url"] = reverse(
                "core:evidence:detail", args=[case.pk, loc["kind"], loc["evidence_id"]]
            )
    return citation


def inspect_turn(turn, *, read=None, for_annotation=False):
    """Resolve source links against active evidence without changing saved replies."""
    from .history import recalled_sources_available

    if turn.status != "complete":
        return {}
    if turn.chat.case_id != turn.case_id or review_restart_code(turn):
        return None
    if turn.plan.get("exact_count"):
        from core.case_search.exact import source_revision

        saved = turn.plan.get("count_revision")
        body_only = turn.plan["exact_count"]["body_only"]
        if saved != source_revision(turn.case, body_only=body_only):
            # An investigator can still open a note they just added to this
            # count. Verify the prior corpus and every citation, and never
            # expose the old total to the reader or to another model call.
            if (
                not for_annotation
                or body_only
                or saved != source_revision(turn.case, notes_through=turn.created_at)
            ):
                return None
    read = read or corpus.read_saved_window
    selection = None
    if "selected_evidence" in turn.plan:
        try:
            selection = selected.checked(turn, saved=True)
        except AnalysisError:
            return None
    if not recalled_sources_available(turn, read):
        return None
    if "recorded_selection" in turn.plan:
        from . import recorded

        try:
            if not recorded.available(turn):
                return None
        except AnalysisError as exc:
            if exc.code != "chat_budget_exhausted":
                raise
            return None
    if turn.mode == "full" and not selection:
        # Aggregates depend on misses as well as matches. Check membership in
        # PostgreSQL so reading a total need not fetch every frozen passage.
        originals = Q(
            evidence_kind="finding", evidence_id__isnull=True, result_id__isnull=False
        )
        for kind in KINDS:
            originals |= Q(
                evidence_kind=kind,
                evidence_id__in=active_at_cutoff(
                    scoped_evidence(turn.case, kind), kind, None
                ).values("pk"),
            )
        results = AnalysisResult.objects.filter(case=turn.case, run__case=turn.case)
        available = (
            Q(case_id=turn.case_id)
            & originals
            & (Q(result_id__isnull=True) | Q(result_id__in=results.values("pk")))
        )
        manifest = turn.sources.exclude(status="context")
        if manifest.exclude(
            available
            & ~Q(result_id__in=archived_result_ids(turn.case, include_imports=True))
        ).exists():
            return None
    if run_id := turn.plan.get("saved_extraction"):
        if not AnalysisResult.objects.filter(
            case=turn.case,
            run_id=run_id,
            run__case=turn.case,
            run__operation="native_text",
        ).exists():
            return None
    answer = full_review.review_answer(turn, turn.answer) if selection else turn.answer
    resolved = []
    claims = answer.get("claims", [])
    keys = {ref["key"] for claim in claims for ref in claim["citations"]}
    keys.update(ref["key"] for ref in answer.get("related", ()))
    sources = {
        source.key: source
        for source in turn.sources.filter(case_id=turn.case_id, key__in=keys)
    }
    # Clarifications and suggested next checks can draw on an excerpt even
    # when no claim quotes it. Withhold them if that context becomes invalid.
    for source in turn.sources.filter(status="context").exclude(key__in=keys):
        if (
            source.case_id != turn.case_id
            or read(turn.case, source.locator, 0, 1) is None
        ):
            return None
    for claim in claims:
        citations = [
            _citation(turn.case, sources.get(ref["key"]), ref, read=read)
            for ref in claim["citations"]
        ]
        if not citations or any(c is None for c in citations):
            return None
        resolved.append(
            {
                "text": claim["text"],
                "citations": citations,
                "hypothesis": any(
                    c["origin"] == "Unreviewed AI hypothesis" for c in citations
                ),
                "quotes_original": any(
                    sources[ref["key"]].locator["surface"] == "original"
                    for ref in claim["citations"]
                ),
            }
        )
    related = [
        _citation(turn.case, sources.get(ref["key"]), ref, read=read)
        for ref in answer.get("related", ())
    ]
    if any(c is None for c in related):
        return None
    if for_annotation:
        return {}
    return {
        **({"selected_rows": selection.rows} if selection else {}),
        "claims": resolved,
        "related": related,
        "summary": answer.get("summary", ""),
        "clarification": answer.get("clarification", ""),
        "lead": answer.get("lead", ""),
    }


def reply_available(turn, *, read=None, for_annotation=False):
    return (
        turn.status == "complete"
        and inspect_turn(turn, read=read, for_annotation=for_annotation) is not None
    )


def match_page(turn, page):
    hits = (
        ChatMatch.objects.filter(
            case_id=turn.case_id,
            turn=turn,
            source__case_id=turn.case_id,
            source__turn=turn,
            turn__chat__case_id=turn.case_id,
            turn__status="complete",
        )
        .select_related("source")
        .order_by("source__record_key", "source__key", "start", "end")
    )
    result = Paginator(hits, 25).get_page(page)
    rows = []
    for hit in result:
        citation = _citation(
            turn.case,
            hit.source,
            {"start": hit.start, "end": hit.end, "quote": hit.quote},
            read=corpus.read_saved_window,
        )
        rows.append(
            {
                "record_key": hit.source.record_key,
                "citations": [citation] if citation else [],
            }
        )
    result.object_list = rows
    return result


def gap_page(turn, page):
    sources = (
        turn.sources.filter(
            case_id=turn.case_id,
            turn__chat__case_id=turn.case_id,
            turn__status="complete",
        )
        .exclude(gap="")
        .order_by("record_key", "key")
    )
    result = Paginator(sources, 25).get_page(page)
    rows = []
    for source in result:
        window = corpus.read_saved_window(turn.case, source.locator, 0, 1)
        rows.append(
            {
                "label": window["label"] if window else "Unavailable source",
                "url": window["url"] if window else "",
                "gap": source.gap,
            }
        )
    result.object_list = rows
    return result
