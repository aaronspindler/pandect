"""Build author-disjoint partitions before sampling labeled pairs."""

import random
from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations, product

from text.analysis.deterministic import has_sufficient_writing
from text.analysis.pair_linguistics import DocumentGroups, copy_groups, prepare_document
from text.analysis.pair_methods import MAX_DOCUMENT_CHARS
from text.analysis.shared import WORD

SPLITS = ("training", "calibration", "test")
MAX_DOCUMENTS = 4_000
MAX_TOTAL_CHARS = 4_000_000
MAX_PAIRS = 1_000
MESSAGE_GENRES = {
    "message",
    "sms",
    "chat",
    "text message",
    "email",
    "instant message",
    "direct message",
}


@dataclass(frozen=True)
class Example:
    document: object
    author: str
    conversation: str
    topic: str
    genre: str
    recipient: str | None = None
    event: str | None = None
    is_message: bool = False


@dataclass(frozen=True)
class WritingSample:
    documents: tuple
    groups: frozenset
    author: str
    topic: str
    genre: str
    recipients: frozenset
    events: frozenset
    is_message: bool

    @property
    def words(self):
        return sum(d.words for d in self.documents)


def label(record, field):
    value = record.get(field)
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ValueError(f"Supply a nonempty {field} label of at most 256 characters.")
    return value.strip()


def read_examples(corpus):
    if not isinstance(corpus, dict):
        raise ValueError("Supply a JSON object describing the labeled corpus.")
    metadata = {k: label(corpus, k) for k in ("population", "version", "language")}
    metadata["provenance"] = corpus.get("provenance")
    if metadata["provenance"] not in ("verified", "attributed", "synthetic"):
        raise ValueError(
            "Declare the corpus provenance as verified, attributed, or synthetic."
        )
    declared = corpus.get("message_genres", [])
    if (
        not isinstance(declared, list)
        or len(declared) > 100
        or any(
            not isinstance(v, str) or not v.strip() or len(v) > 256 for v in declared
        )
    ):
        raise ValueError("Supply message_genres as a list of genre labels.")
    message_genres = MESSAGE_GENRES | {v.strip().casefold() for v in declared}
    metadata["message_genres"] = sorted(message_genres)
    rows = corpus.get("documents")
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_DOCUMENTS:
        raise ValueError(f"Supply between 1 and {MAX_DOCUMENTS} corpus documents.")
    ids = set()
    examples = []
    size = 0
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Each corpus document must be an object.")
        identifier = label(row, "id")
        if identifier in ids:
            raise ValueError("Corpus document IDs must be unique.")
        ids.add(identifier)
        source = row.get("text")
        if not isinstance(source, str) or len(source) > MAX_DOCUMENT_CHARS:
            raise ValueError(f"Each document is limited to {MAX_DOCUMENT_CHARS} chars.")
        size += len(source)
        if size > MAX_TOTAL_CHARS:
            raise ValueError(f"The corpus is limited to {MAX_TOTAL_CHARS} characters.")
        doc = prepare_document(identifier, source, exclusions=row.get("exclusions", ()))
        genre = label(row, "genre")
        is_message = (
            genre.casefold() in message_genres or row.get("recipient") is not None
        )
        if is_message and metadata["provenance"] == "verified":
            label(row, "author_reference")
            if row.get("event") is not None:
                label(row, "event_reference")
        examples.append(
            Example(
                doc,
                *(label(row, k) for k in ("author", "conversation", "topic")),
                genre,
                label(row, "recipient") if row.get("recipient") is not None else None,
                label(row, "event") if row.get("event") is not None else None,
                is_message,
            )
        )
    return metadata, sorted(examples, key=lambda e: e.document.id)


def source_groups(examples):
    """Link entire conversations and copy-linked passages before choosing samples."""
    sources = DocumentGroups(len(examples))
    conversations = {}
    copies = copy_groups([e.document for e in examples])
    for i, example in enumerate(examples):
        sources.join(i, copies[i])
        sources.join(i, conversations.setdefault(example.conversation, i))
    return {e.document.id: sources.find(i) for i, e in enumerate(examples)}


def partition(examples, seed, *, folds=False):
    names = ("fold_a", "fold_b") if folds else SPLITS
    weights = (1, 1) if folds else (3, 1, 1)
    source_group = source_groups(examples)
    groups = DocumentGroups(len(examples))
    authors = {}
    for i, example in enumerate(examples):
        groups.join(i, source_group[example.document.id])
        groups.join(i, authors.setdefault(example.author, i))
    components = defaultdict(list)
    for i, example in enumerate(examples):
        components[groups.find(i)].append(example)
    if len(components) < len(names):
        raise ValueError(
            "Too few independent author/conversation/passage groups to split."
        )

    ordered = list(components.values())
    rng = random.Random(seed)
    rng.shuffle(ordered)
    ordered.sort(key=lambda group: -len({e.author for e in group}))
    by_split = {s: [] for s in names}
    author_counts = dict.fromkeys(names, 0)
    weights = dict(zip(names, weights, strict=True))
    for group in ordered:
        name = min(names, key=lambda s: author_counts[s] / weights[s])
        by_split[name].extend(group)
        author_counts[name] += len({e.author for e in group})
    return by_split, source_group


def enough_writing(sample):
    distinct = {
        match.group().casefold()
        for doc in sample.documents
        for segment in doc.segments
        for match in WORD.finditer(segment)
    }
    return has_sufficient_writing(
        {"words": sample.words, "unique_words": len(distinct)}
    )


def same_event(left, right):
    return (
        len(left.events) == 1
        and None not in left.events
        and left.events == right.events
    )


def different_recipients(left, right):
    return (
        None not in left.recipients | right.recipients
        and left.recipients.isdisjoint(right.recipients)
    )


def build_samples(examples, source_group, size, rng):
    """Use each original once in a homogeneous bundle of distinct source groups."""
    by_writer = defaultdict(lambda: defaultdict(list))
    for row in examples:
        by_writer[row.author, row.topic, row.genre][
            source_group[row.document.id]
        ].append(row)
    samples = []
    for (author, topic, genre), group_rows in by_writer.items():
        queues = list(group_rows.items())
        rng.shuffle(queues)
        for _, rows in queues:
            rng.shuffle(rows)
        # Taking from the largest remaining groups avoids stranding unused documents.
        while len(queues) >= size:
            queues.sort(key=lambda entry: -len(entry[1]))
            chosen = queues[:size]
            rows = [rows.pop() for _, rows in chosen]
            samples.append(
                WritingSample(
                    tuple(row.document for row in rows),
                    frozenset(g for g, _ in chosen),
                    author,
                    topic,
                    genre,
                    frozenset(row.recipient for row in rows),
                    frozenset(row.event for row in rows),
                    any(row.is_message for row in rows),
                )
            )
            queues = [entry for entry in queues if entry[1]]
    return samples


def sample_pairs(samples, *, seed, max_pairs):
    """Rotate among writers/dyads before taking additional pairs from a writer."""
    by_author = defaultdict(list)
    for sample in samples:
        by_author[sample.author].append(sample)
    rng = random.Random(seed)
    authors = sorted(by_author)
    rng.shuffle(authors)
    positive = [(a, a) for a in authors]
    # Traverse shuffled circle-schedule rounds. Each writer appears at most once
    # per round, including when max_pairs permits only a fraction of all dyads.
    circle = list(authors)
    known_events = any(None not in s.events for s in samples)
    if len(circle) % 2:
        circle.append(None)

    def dyads():
        for _ in range(len(circle) - 1):
            for a, b in zip(
                circle[: len(circle) // 2],
                reversed(circle[len(circle) // 2 :]),
                strict=True,
            ):
                if a is not None and b is not None:
                    yield a, b
            circle[1:] = [circle[-1], *circle[1:-1]]

    def candidates(a, b, same_author):
        # Visit all admissible topic combinations in random order without storing
        # n^2 document pairs. Bucket by topic for guaranteed hard-pair coverage.
        left = by_author[a]
        right = by_author[b]
        if same_author:
            source = combinations(left, 2)
        else:
            source = product(left, right)
        hard, other = [], []
        counts = [0, 0]
        context_candidate = None
        context_choices = 0
        limit = max_pairs // 2
        for x, y in source:
            if x.groups.isdisjoint(y.groups):
                difficult = (x.topic != y.topic) == same_author
                if (
                    difficult
                    and known_events
                    and x.is_message
                    and y.is_message
                    and (
                        different_recipients(x, y) if same_author else same_event(x, y)
                    )
                ):
                    context_choices += 1
                    if rng.randrange(context_choices) == 0:
                        context_candidate = x, y
                group = hard if difficult else other
                counts[difficult] += 1
                if len(group) < limit:
                    group.append((x, y))
                else:
                    i = rng.randrange(counts[difficult])
                    if i < limit:
                        group[i] = (x, y)
        rng.shuffle(hard)
        rng.shuffle(other)
        if context_candidate is not None:
            if context_candidate in hard:
                hard.remove(context_candidate)
            elif len(hard) >= limit:
                hard.pop()
            hard.append(context_candidate)
        return hard, other

    def draw(keys, same_author):
        # A dyad contributes a second pair only after trying every eligible dyad.
        # Keep a bounded number of queues and reserve a place for a hard example.
        limit = max_pairs // 2
        active = []
        have_hard = False
        for a, b in keys:
            hard, other = candidates(a, b, same_author)
            if not (hard or other):
                continue
            if len(active) == limit:
                if hard and not have_hard:
                    active[-1] = (hard, other)
                    have_hard = True
                if have_hard:
                    break
            else:
                active.append((hard, other))
                have_hard |= bool(hard)
                if len(active) == limit and have_hard:
                    break
        active.sort(key=lambda queues: not queues[0])
        pairs = []
        n_hard = 0
        while active and len(pairs) < limit:
            for hard, other in active:
                if hard and (not other or n_hard * 2 <= len(pairs)):
                    pairs.append(hard.pop())
                    n_hard += 1
                elif other:
                    pairs.append(other.pop())
                if len(pairs) == limit:
                    break
            active = [(h, o) for h, o in active if h or o]
        return pairs

    pos, neg = draw(positive, True), draw(dyads(), False)
    n = min(len(pos), len(neg))
    return [*pos[:n], *neg[:n]]


def generate_pairs(examples, source_group, *, seed, max_pairs, bundle_size=1):
    if type(max_pairs) is not int or not 4 <= max_pairs <= MAX_PAIRS:
        raise ValueError(f"Use between 4 and {MAX_PAIRS} pairs per partition.")
    if type(bundle_size) is not int or bundle_size not in (1, 2, 4, 8):
        raise ValueError("Choose a bundle size of 1, 2, 4, or 8.")
    samples = build_samples(examples, source_group, bundle_size, random.Random(seed))
    return sample_pairs(samples, seed=seed, max_pairs=max_pairs)
