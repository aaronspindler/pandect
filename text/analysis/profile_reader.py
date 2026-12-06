"""Read a saved writing profile and pair its counts with its retained examples."""

from urllib.parse import urlencode, urlsplit

from django.urls import reverse

from core.analysis.navigation import query_suffix, retained_finding_url, run_url
from core.evidence.citation_navigation import citation_link
from core.evidence.source_clocks import date_only_message_dates
from phone.conversations import message_url
from phone.forms import ConversationSearchForm
from text.analysis.attributed_sources import source_batches
from text.analysis.shared import WORD

PHRASE_ENTRY = "Repeated three-word phrases"
EXAMPLE_LIMIT = 6


def _phrase_entry(items):
    return next(
        (
            (index, row)
            for index, row in enumerate(items)
            if row["label"] == PHRASE_ENTRY
        ),
        (None, {}),
    )


def _anchors(row):
    source_ids = set(row.get("source_ids", ()))
    return [
        anchor
        for anchor in row.get("anchors", ())[:EXAMPLE_LIMIT]
        if isinstance(anchor, dict)
        and isinstance(anchor.get("source_id"), str)
        and anchor["source_id"] in source_ids
    ]


def attributed_example_sources(case, scope, inputs, data):
    """Recheck original bytes only for the saved phrase anchors on this read."""
    _, row = _phrase_entry(data.get("items", ()))
    cited = {anchor["source_id"] for anchor in _anchors(row)}
    return [
        source
        for batch in source_batches(
            case, scope, (s for s in inputs if s["id"] in cited)
        )
        for source in batch
    ]


def _example(body, anchor, phrases):
    start, end = anchor.get("start"), anchor.get("end")
    if (
        type(start) is not int
        or type(end) is not int
        or not 0 <= start < end <= len(body)
    ):
        return None
    # A long punctuation gap can separate three short words. Keep excerpts bounded.
    if end - start > 320:
        return None
    words = [
        word
        for word in WORD.finditer(body, max(0, start - 2), min(len(body), end + 2))
        if word.start() < end and word.end() > start
    ]
    if len(words) != 3 or words[0].start() != start or words[-1].end() != end:
        return None
    term = " ".join(word.group().casefold() for word in words)
    if term not in phrases:
        return None
    left, right = max(0, start - 70), min(len(body), end + 70)
    return term, {
        "before": ("…" if left else "") + body[left:start],
        "match": body[start:end],
        "after": body[end:right] + ("…" if right < len(body) else ""),
    }


def _counts(row):
    return sorted(
        (
            (term, count)
            for term, count in row.get("values", {}).items()
            if type(count) is int and count > 0
        ),
        key=lambda pair: (-pair[1], pair[0]),
    )


def writing_profile(case, run, data, sources, history):
    """The saved outcome, units and counts apply even when examples are absent."""
    items = data.get("items", ())
    index, row = _phrase_entry(items)
    phrases = {
        term: {"term": term, "count": count, "examples": []}
        for term, count in _counts(row)
    }
    anchors = _anchors(row)
    cited = {anchor["source_id"] for anchor in anchors}
    originals = {
        source.id: source
        for source in sources
        if source.id in cited
        and source.kind in {"text", "text-message"}
        and not source.derived_result_id
        and not source.attachment
    }
    message_ids = [s.item.pk for s in originals.values() if s.kind == "text-message"]
    dates = date_only_message_dates(case, message_ids) if message_ids else {}
    origin = run_url(case.pk, run.pk) + query_suffix(history)
    for anchor in anchors:
        source = originals.get(anchor["source_id"])
        if source is None or not (found := _example(source.text, anchor, phrases)):
            continue
        term, example = found
        item = source.item
        url = source.original_url
        link_label = "Open original"
        sent_at = search_url = None
        if source.kind == "text-message":
            sent_at = None if item.pk in dates else item.occurred_at
            if item.recipient_id:
                url = message_url(case, item)
                link_label = "View in conversation"
                literal = example["match"]
                if len(literal) <= ConversationSearchForm.base_fields["q"].max_length:
                    search_url = (
                        urlsplit(url)
                        ._replace(query=urlencode({"q": literal}), fragment="")
                        .geturl()
                    )
        else:
            url = reverse(
                "core:evidence:detail",
                args=[case.pk, source.kind, item.pk],
                query={"passage": f"{anchor['start']}-{anchor['end']}"},
                fragment="cited-passage",
            )
        phrases[term]["examples"].append(
            example
            | {
                "title": item.title,
                "sent_at": sent_at,
                "reported_day": dates.get(item.pk),
                "url": citation_link(url, origin, case.pk, "Back to writing profile"),
                "link_label": link_label,
                "search_url": citation_link(
                    search_url, origin, case.pk, "Back to writing profile"
                ),
            }
        )

    metrics = data.get("metrics", {})
    messages_only = all(source["kind"] == "text-message" for source in run.inputs)
    habits = []
    for entry in items:
        if entry["label"] in {"Abbreviations", "Spelling variants"}:
            terms = [
                {"term": term, "count": count} for term, count in _counts(entry)[:3]
            ]
            if terms:
                habits.append({"label": entry["label"], "terms": terms})
    return {
        "phrases": list(phrases.values()),
        "cited_phrases": [phrase for phrase in phrases.values() if phrase["examples"]],
        "has_conversation_search": any(
            example["search_url"]
            for phrase in phrases.values()
            for example in phrase["examples"]
        ),
        "phrase_data_available": index is not None,
        "phrase_details_url": retained_finding_url(case.pk, run, index, history=history)
        if index is not None
        else None,
        "insufficient": data.get("outcome", run.status) == "insufficient",
        "selected": metrics.get("sources_selected"),
        "usable": metrics.get("sources_usable"),
        "words": metrics.get("words"),
        "metrics": [
            {"label": label, "value": metrics[key]}
            for key, label in (
                (
                    "mean_message_words",
                    "Words per message" if messages_only else "Words per source",
                ),
                ("mean_sentence_words", "Words per sentence"),
                ("punctuation_per_100_words", "Punctuation marks per 100 words"),
            )
            if metrics.get(key) is not None
        ],
        "habits": habits,
    }
