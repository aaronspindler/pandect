"""Filter existing record browsers and source pickers by current case material."""

from collections import defaultdict
from dataclasses import dataclass, field

from django.db.models import F, Func, Q, TextField, Value
from django.db.models.functions import Length
from django.urls import reverse
from django.utils import timezone

from cases.permissions import semantic_search_allowed
from core.analysis.errors import AnalysisError
from core.evidence.queries import active_at_cutoff, scoped_evidence, text_sha256
from core.evidence.types import KINDS
from core.evidence_chat.search_budget import timed_query

from .cloudflare import HostedSearchError
from .notices import search_notice


def literal_query(value):
    """Keep the investigator's exact spacing, but ignore a blank search."""
    value = value[:200]
    return value if value.strip() else ""


@dataclass
class Discovery:
    evidence: dict = field(default_factory=lambda: defaultdict(set))
    findings: dict = field(default_factory=dict)
    records: dict = field(default_factory=lambda: defaultdict(set))
    excerpts: dict = field(default_factory=dict)
    notice: str = ""
    index: dict | None = None
    deferred: dict = field(default_factory=dict)
    # Original lists may show the first linked excerpt. Analysis choices need
    # the actual transcript, extraction version or accepted address candidate.
    source_hits: dict = field(default_factory=lambda: defaultdict(dict))

    def load_excerpts(self, case, actor, query, tokens):
        """Re-open only the visible local originals for bounded, anchored snippets."""
        if not self.deferred:
            return
        from . import exact

        keys = defaultdict(set)
        for token in tokens:
            if token.count(":") == 1 and not self.match(token):
                kind, key = token.split(":")
                keys[kind].add(key)
        if keys:
            matches = exact.iter_hits(
                case,
                actor,
                query,
                surfaces={"original"},
                source_keys={"original": keys},
                bounded=True,
            )
            _collect(case, self, matches, query, literal=True, snippets_only=True)

    def match(self, token):
        kind, key, *_ = token.split(":")
        return self.source_hits.get((kind, key), {}).get(token)

    def choice_match(self, token, related):
        """Keep version-specific matches separate from a cited parent."""
        if hit := self.match(token):
            return "Exact matches", hit
        hit = related.match(token) if related else None
        if token.count(":") == 1:
            # A higher-ranked finding can cite a selectable original that
            # also ranked independently. Keep the finding's label and link.
            key = tuple(token.split(":"))
            context = self.excerpts.get(key) or (related and related.excerpts.get(key))
            if context and context != hit:
                return "Originals cited by matching material", context
        if hit:
            return "Related sources", hit
        return "Other sources on matching records", None


def passage_url(case, found, start, text, query):
    loc = found.locator
    if loc["surface"] == "original" and loc["kind"] == "text":
        # A mixed text/metadata chunk can link to the original portion only.
        original = text[: max(0, loc["metadata_start"] - 1 - start)]
        if original and (
            len(original) == len(text) or query.casefold() in original.casefold()
        ):
            return reverse(
                "core:evidence:detail",
                args=(case.pk, "text", loc["pk"]),
                query={"passage": f"{start}-{start + len(original)}"},
                fragment="cited-passage",
            )
    return found.url


def _source_token(material, original):
    loc = material.locator
    if loc["surface"] == "original":
        return original
    if loc["surface"] == "attachment":
        return f"{original}:{loc['pk']}"
    if loc["surface"] == "passage":
        return f"{original}:{material.attachment_id or '-'}:{loc['result_id']}"
    if loc["surface"] == "finding" and material.geocode_candidate is not None:
        return f"{original}:-:{loc['result_id']}:{material.geocode_candidate}"
    return None


def _picker_originals(locator):
    from core.evidence_chat.corpus import original_keys

    if locator["surface"] in {"original", "attachment", "passage", "finding", "note"}:
        return original_keys(locator)
    return set()


def last_hit_adds_one_choice(hits):
    """Dropping a duplicate citation cannot free a slot for another original."""
    last = _picker_originals(hits[-1][0].locator)
    return len(last) == 1 and all(
        last.isdisjoint(_picker_originals(member.locator)) for member, _, _ in hits[:-1]
    )


def _collect(case, result, passages, query, *, literal, snippets_only=False):
    # Search material also reads the catalogue that calls this filter.
    from core.evidence_chat.corpus import quote_text

    from . import exact

    for material, start, text in passages:
        locator = material.locator
        snippet = (
            exact.excerpt(material, start, text, size=240)
            if literal
            else {"excerpt": quote_text(locator, start, text, 240)}
        )
        surface = locator["surface"]
        if surface in ("record", "trip"):
            key = locator["kind"] if surface == "record" else "trip"
            result.records[key].add(locator.get("evidence_id") or locator["pk"])
        origin = exact.origin_label(locator)
        caption = locator["label"].removeprefix(f"{origin} · ")
        if surface == "finding":
            result.findings.setdefault(locator["pk"], snippet["excerpt"])
            # Origin already supplies attribution and the current review decision.
            if locator.get("origin") in ("ai", "derived"):
                caption = locator["label"].partition(" · ")[2]
                if snippet["excerpt"].startswith(
                    (f"Finding: {caption}", f"Suggestion: {caption}")
                ):
                    caption = ""
        # A finding can cite several originals at the same search rank.
        for original in sorted(_picker_originals(locator)):
            kind, key = original.split(":", 1)
            if not snippets_only:
                result.evidence[kind].add(key)
            match = {
                **snippet,
                "ai": locator.get("origin") == "ai",
                "caption": caption,
                "label": locator["label"],
                "origin": origin,
                "message": material.message,
                "url": passage_url(case, material, start, text, query),
            }
            result.excerpts.setdefault((kind, key), match)
            if token := _source_token(material, original):
                result.source_hits[kind, key].setdefault(token, match)
    return result


def _direct_matches(case, kind, query, through):
    """Keep broad original-text matches in PostgreSQL until a page is selected.

    Only use fields whose complete, separate values are literal search ranges.
    Expanded Unicode folds and screenshot dependencies need the canonical reader.
    """
    from .exact import fold

    rows = active_at_cutoff(scoped_evidence(case, kind), kind, through)
    fields = [
        "title",
        "source",
        "source_url",
        "description",
        "source_description",
        "sha256",
    ]
    if kind in ("text", "text-message"):
        fields.append("body")
    if kind == "text":
        rows = rows.filter(sha256=text_sha256("body"))
    if kind == "text-message":
        rows = rows.filter(screenshot_context__isnull=True)
    values = Func(
        Value("\n"),
        *(F(name) for name in fields),
        function="concat_ws",
        output_field=TextField(),
    )
    return (
        rows.alias(original_values=values, folded=fold(values))
        .alias(folded_length=Length("folded"))
        .filter(
            folded__contains=query.casefold(), folded_length=Length("original_values")
        )
        .order_by()
        .values("pk")
    )


def discover(case, actor, query, *, kind="", records=False):
    """Never use a partial list of matches as an exhaustive keyword filter."""
    if not query:
        return Discovery()
    if actor is None:
        return Discovery(notice="Sign in to search this case.")
    try:
        with timed_query(error_code="search_collection_timeout"):
            return _discover(case, actor, query, kind, records)
    except AnalysisError as error:
        if error.code != "search_collection_timeout":
            raise
        return Discovery(
            notice=(
                "The local search did not finish. The keyword filter is off. "
                "Use case search to continue checking all text."
            )
        )


def _discover(case, actor, query, kind, records):
    from . import exact

    def collect(surfaces, source_keys=None):
        progress = exact.Result("", "")
        matches = exact.iter_hits(
            case,
            actor,
            query,
            filters={"record_type": kind},
            surfaces=surfaces,
            source_keys=source_keys,
            bounded=True,
            progress=progress,
        )
        _collect(case, result, matches, query, literal=True)
        if progress.position:
            raise AnalysisError("search_collection_timeout")

    surfaces = {"original", "attachment", "passage", "finding", "trip", "note"}
    if records:
        surfaces = {"record", "social"}
    elif kind == "finding":
        surfaces = {"finding"}
    result = Discovery()
    direct = {}
    if "original" in surfaces and "\n" not in query and "\x00" not in query:
        through = timezone.now()
        for candidate in KINDS:
            if kind and kind != candidate:
                continue
            direct[candidate] = _direct_matches(case, candidate, query, through)
        # The full reader verifies all remaining fields, including transcript
        # anchors, timestamps, reported senders and linked document context.
        remaining = {
            key: KINDS[key]
            .objects.filter(case=case)
            .exclude(pk__in=selected)
            .order_by()
            .values("pk")
            for key, selected in direct.items()
        }
        collect({"original"}, {"original": remaining})
        surfaces.remove("original")
    collect(surfaces)
    for candidate, selected in direct.items():
        if additional := result.evidence.get(candidate):
            selected = (
                scoped_evidence(case, candidate)
                .filter(Q(pk__in=selected) | Q(pk__in=additional))
                .order_by()
                .values("pk")
            )
        result.evidence[candidate] = selected
    result.deferred = direct
    return result


def related_sources(case, actor, query, *, kind=""):
    """Run only on an explicit picker search. Never use ranked IDs as a count."""
    from .hosted import hits
    from .indexing import search_index_status

    if not query or actor is None or not semantic_search_allowed(case):
        return None
    result = Discovery(index=search_index_status(case))
    try:
        matches = hits(
            case,
            actor,
            query,
            limit=50,
            filters={"record_type": kind},
            interactive=True,
            coverage=result.index,
        )
    except HostedSearchError as exc:
        result.notice = search_notice(exc.code)
        return result
    return _collect(case, result, matches, query, literal=False)
