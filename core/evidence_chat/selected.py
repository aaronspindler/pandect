"""An investigator's bounded, versioned selection for a new conversation."""

import hashlib
import json
from dataclasses import dataclass
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db.models import OuterRef, Subquery
from django.utils import timezone

from core.analysis.errors import AnalysisError
from core.analysis.navigation import retained_finding_url
from core.analysis.published import latest_successful_run_id
from core.evidence.queries import scoped_evidence
from phone.saved_sessions import saved_row, valid_sessions

from . import corpus
from .engine_counts import LITERAL_QUERY, QUERY, count_terms
from .search_scope import review_filter_problem, review_population, search_filters

MAX_CHOICES = 8
MAX_ENTRIES = 64
MAX_CHARACTERS = 64_000
UNAVAILABLE = (
    "A selection is unavailable, archived, superseded or missing readable text. "
    "Choose current document extractions, saved sessions or findings."
)
TOO_LARGE = (
    "Choose up to 8 items with at most 64 passages, messages and findings "
    "and 64,000 characters including source details. Narrow long session ranges."
)


def check_question(question):
    if len(question) > 2000:
        raise ValidationError("Enter a question of up to 2,000 characters.")
    if (
        review_population(question)
        or review_filter_problem(question)
        or search_filters(question, "UTC")
        or QUERY.fullmatch(" ".join(question.split()))
        or LITERAL_QUERY.fullmatch(question)
        or count_terms(question)
    ):
        raise ValidationError(
            "Ask about this selection without a population review, count or search "
            "filter. Start a new chat for those requests."
        )


def documents(case, *, through=None, saved=False):
    originals = scoped_evidence(case, "document").filter(
        is_archived=False,
        pk=OuterRef("evidence_id"),
        sha256=OuterRef("evidence_sha256"),
    )
    rows = corpus.rows(case, "passage", "", False, through).filter(
        kind="document",
        attachment_id__isnull=True,
        result__run__operation__in=("native_text", "ocr"),
    )
    if not saved:
        rows = rows.filter(
            result__run_id=latest_successful_run_id(
                case, "result__run__equivalence_key"
            )
        )
    return rows.annotate(title=Subquery(originals.values("title")[:1])).filter(
        title__isnull=False
    )


def sessions(case):
    return valid_sessions(case).select_related(
        "grouping__first_person", "grouping__second_person"
    )


def parse_choice(token):
    """Reject unsupported types, ambiguous IDs and non-contiguous ranges."""
    try:
        if not isinstance(token, str) or len(token) > 100:
            raise ValueError
        kind, key, *extra = token.split(":")
        if str(UUID(key)) != key:
            raise ValueError
        if kind == "document" and len(extra) == 1 and str(UUID(extra[0])) == extra[0]:
            return kind, key, extra
        if kind == "finding" and not extra:
            return kind, key, extra
        if kind == "session" and len(extra) == 2:
            first, last = map(int, extra)
            if 0 < first <= last < 2**63 and extra == [str(first), str(last)]:
                if last - first >= MAX_ENTRIES:
                    raise ValidationError(TOO_LARGE)
                return kind, key, (first, last)
        raise ValueError
    except ValueError, TypeError:
        raise ValidationError(
            "Choose a document extraction, a finding or a valid saved message range."
        ) from None


@dataclass
class Selection:
    rows: list
    locators: list

    @property
    def snapshot(self):
        return {
            "version": 1,
            "choices": [row["token"] for row in self.rows],
            "digest": _digest(self.locators),
        }


def _digest(locators):
    # Body verification stamps can advance during a batched review. They are
    # only an optimization, never part of the reviewed content identity.
    payload = [
        {k: v for k, v in loc.items() if k != "verified_body"} for loc in locators
    ]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _session(case, key, bounds, through):
    first, last = bounds
    session = (
        sessions(case)
        .filter(pk=key, message_count__gte=last, grouping__published_at__lte=through)
        .first()
    )
    if not session:
        raise ValidationError(UNAVAILABLE)
    members = list(
        session.members.filter(case=case, ordinal__range=bounds)
        .order_by("ordinal")
        .values_list("message_id", flat=True)
    )
    if len(members) != last - first + 1:
        raise ValidationError(UNAVAILABLE)
    messages = corpus.rows(case, "original", "text-message", False, through).filter(
        pk__in=members, body__regex=r"\S"
    )
    locators = {
        UUID(loc["pk"]): loc
        for loc in corpus.discover(
            case,
            False,
            through=through,
            selected_rows=[("original", "text-message", messages)],
        )
    }
    if len(locators) != len(members):
        raise ValidationError(UNAVAILABLE)
    group = session.grouping
    row = {
        "label": f"{group.first_person} and {group.second_person}",
        "session": True,
        "date": session.first_at,
        "detail": (
            f"Message {first} of {session.message_count}"
            if first == last
            else f"Messages {first}–{last} of {session.message_count}"
        ),
        "url": saved_row(session)["url"],
    }
    return row, [
        locators[pk]
        | {
            "session_id": key,
            "ordinal": position,
            "membership_digest": session.membership_digest,
            "method_version": group.method_version,
        }
        for position, pk in enumerate(members, first)
    ]


def _derived(case, kind, key, extra, through, saved, sources_by_run, *, legacy_text):
    if kind == "document":
        surface = "passage"
        rows = documents(case, through=through, saved=saved).filter(
            result_id=key, evidence_id=extra[0]
        )
    else:
        surface = "finding"
        rows = corpus.rows(case, surface, "", False, through, retained=saved).filter(
            pk=key
        )
    items = list(
        corpus.clipped(
            rows.order_by("item_index", "pk"), corpus.body_field(surface, "")
        )[: MAX_ENTRIES + 1]
    )
    if not items:
        raise ValidationError(UNAVAILABLE)
    item = items[0]
    run = item.result.run
    if len(items) > MAX_ENTRIES or len(run.inputs) > MAX_ENTRIES:
        raise ValidationError(TOO_LARGE)
    if run.pk not in sources_by_run:
        sources_by_run[run.pk] = corpus.result_sources(
            case, item.result, False, through=through
        )
    sources = sources_by_run[run.pk]
    locators = []
    for entry in items:
        material = corpus.material(
            case,
            surface,
            "",
            entry,
            False,
            sources=sources,
            through=through,
            legacy_text=legacy_text,
        )
        if not material:
            raise ValidationError(UNAVAILABLE)
        locators.append(material.locator | {"method_version": run.method_version})
    row = {
        "label": item.title if kind == "document" else locators[0]["label"],
        "detail": (
            f"{'OCR' if run.operation == 'ocr' else 'Extracted text'} · "
            f"{len(items)} passage{'s' if len(items) != 1 else ''}"
            if kind == "document"
            else f"Finding {item.item_index + 1}"
        ),
        "date": item.result.created_at,
        "url": retained_finding_url(case.pk, run, item.item_index),
        "gap": locators[0]["gap"],
    }
    if surface == "finding":
        cited = set(item.canonical_item.get("source_ids", []))
        row["ai_suggestion"] = locators[0].get("origin") == "ai"
        if cited:
            row["source_title"] = next(
                source.item.title for source in sources if str(source.id) in cited
            )
            row["more_sources"] = len(cited) - 1
    return row, locators


def resolve(case, choices, *, through=None, saved=False, legacy_findings=False):
    """Rebuild every selected entry. A changed or missing member invalidates the set."""
    if not isinstance(choices, list) or not choices:
        raise ValidationError("Choose at least one item for this chat.")
    if len(choices) > MAX_CHOICES:
        raise ValidationError(TOO_LARGE)
    through = through or timezone.now()
    selection = Selection([], [])
    sources_by_run = {}
    keys = set()
    for token in choices:
        kind, key, extra = parse_choice(token)
        if kind == "session":
            row, locators = _session(case, key, extra, through)
        else:
            row, locators = _derived(
                case,
                kind,
                key,
                extra,
                through,
                saved,
                sources_by_run,
                legacy_text=saved and legacy_findings and kind == "finding",
            )
        if len(selection.locators) + len(locators) > MAX_ENTRIES:
            raise ValidationError(TOO_LARGE)
        for loc in locators:
            if loc["key"] in keys:
                raise ValidationError(
                    "Remove duplicate entries or overlapping sessions."
                )
            keys.add(loc["key"])
            loc["selection_index"] = len(selection.rows)
            loc["position"] = len(selection.locators)
            selection.locators.append(loc)
        selection.rows.append(row | {"token": token, "version": key[:8]})
    if sum(loc["length"] for loc in selection.locators) > MAX_CHARACTERS:
        raise ValidationError(TOO_LARGE)
    return selection


def checked(turn, *, saved=False):
    snapshot = turn.plan["selected_evidence"]
    retained = list(turn.sources.order_by("locator__position")[: MAX_ENTRIES + 1])
    # Older selections hashed the JSON finding text before origin and review
    # were recorded. Reproduce that format only for a pinned saved reply.
    legacy_findings = saved and any(
        isinstance(src.locator, dict)
        and src.locator.get("surface") == "finding"
        and "origin" not in src.locator
        for src in retained
    )
    try:
        selection = resolve(
            turn.case,
            snapshot["choices"],
            through=timezone.now() if saved else turn.created_at,
            saved=saved,
            legacy_findings=legacy_findings,
        )
    except KeyError, TypeError, ValidationError:
        raise AnalysisError("source_changed") from None
    if (
        snapshot != selection.snapshot
        or len(retained) != turn.total
        or any(
            src.case_id != turn.case_id
            or not isinstance(src.locator, dict)
            or src.key != src.locator.get("key")
            or src.record_key != src.locator.get("record_key")
            or src.evidence_kind != src.locator.get("kind")
            or str(src.evidence_id) != str(src.locator.get("evidence_id"))
            or str(src.result_id) != str(src.locator.get("result_id"))
            for src in retained
        )
        or _digest([src.locator for src in retained]) != snapshot["digest"]
    ):
        raise AnalysisError("source_changed")
    return selection
