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


def _describe_writing(metrics, items, habits, phrases, messages_only):
    """Render observations from the saved sample, including older partial reports."""
    sentences = []
    length = metrics.get("mean_sentence_words")
    source_length = metrics.get("mean_message_words")
    if length:
        if messages_only and (metrics.get("sources_usable") or 0) > 1 and source_length:
            # Every usable message contributes at least one sentence. Below 1.25
            # sentences per message a clear majority must have only one, even
            # with rounding in the two saved averages.
            per_message = source_length / length
            if per_message < 1.25:
                sentences.append("Most messages fit into a single sentence.")
            elif per_message >= 2:
                sentences.append(
                    f"Messages average about {round(per_message):,} sentences apiece."
                )
        unit = "word" if length == 1 else "words"
        if length <= 8:
            sentences.append(f"Sentences are brief on average ({length:g} {unit}).")
        elif length >= 25:
            sentences.append(f"Sentences run long on average ({length:g} words).")
        else:
            sentences.append(f"Sentences average {length:g} words.")
    elif source_length:
        unit = "word" if source_length == 1 else "words"
        source = "message" if messages_only else "source"
        sentences.append(
            f"The usable writing averages {source_length:g} {unit} per {source}."
        )

    rows = {row["label"]: row for row in items}
    punctuation = _counts(rows.get("Punctuation", {}))
    names = {
        ".": "Periods",
        ",": "Commas",
        "!": "Exclamation marks",
        "?": "Question marks",
        "…": "Ellipses",
        "—": "Em dashes",
        ":": "Colons",
        ";": "Semicolons",
    }
    if punctuation:
        mark, count = punctuation[0]
        if (
            mark in names
            and count > 1
            and (len(punctuation) == 1 or count > punctuation[1][1])
        ):
            sentences.append(
                f"{names[mark]} are the most common punctuation "
                f"({count:,} in the sample)."
            )
    elif rows.get("Punctuation", {}).get("values") == {}:
        sentences.append("The usable writing contains no punctuation marks.")

    capitals = rows.get("Capitalization", {}).get("values", {})
    if capitals.get("letters"):
        if capitals.get("uppercase_letters") == capitals["letters"]:
            sentences.append("The writing is entirely in capital letters.")
        elif capitals.get("uppercase_letters") == 0:
            sentences.append("The sample uses no capital letters.")

    boundaries = [
        f"the {label.lower()} “{rows[label]['text']}”"
        for label in ("Greeting", "Sign-off")
        if rows.get(label, {}).get("text")
    ]
    if boundaries:
        sentences.append(f"The sample includes {' and '.join(boundaries)}.")

    shorthand = next((h["terms"] for h in habits if h["label"] == "Abbreviations"), [])
    repeated = [f"“{term['term']}”" for term in shorthand[:2] if term["count"] > 1]
    if repeated:
        sentences.append(f"Recurring shorthand includes {' and '.join(repeated)}.")
    elif phrase := next(
        (p for p in phrases.values() if p["count"] > 1 and p["examples"]),
        None,
    ):
        example = phrase["examples"][0]["match"]
        if len(example) <= 80:
            sentences.append(
                f"The word sequence in “{example}” occurs {phrase['count']:,} times."
            )
    return " ".join(sentences)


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
    insufficient = data.get("outcome", run.status) == "insufficient"
    return {
        "description": ""
        if insufficient
        else _describe_writing(metrics, items, habits, phrases, messages_only),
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
        "insufficient": insufficient,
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
