"""Exact, contiguous wording and whole-text alignment on the same tokens."""

import re

from text.analysis.shared import WORD

MAX_SOURCES = 50
MAX_CHARACTERS = 100_000
MAX_TOKENS = 5_000
MIN_ALIGNMENT = 0.85
TOKEN = re.compile(rf"{WORD.pattern}|\d+")


def encode(words, alphabet):
    """One character per distinct token makes string offsets token offsets.

    The alphabet is shared by the selection, bounded to 100,000 input characters.
    Keep the original regex matches separately for citation offsets.
    """
    return "".join(
        alphabet.setdefault(word.group().casefold(), chr(len(alphabet)))
        for word in words
    )


def longest_run(left, right, minimum):
    """Prefer the earliest left start, then the earliest right start, on ties."""
    best = None
    size = minimum
    for start in range(len(left)):
        # Only look for a run that can improve on the best seen so far.
        # Across all starts there are at most len(left) successful extensions.
        while start + size <= len(left) and size <= len(right):
            other = right.find(left[start : start + size])
            if other == -1:
                break
            best = start, other, size
            size += 1
        else:
            break
    return best


def alignment_ratio(left, right, *, rows=None):
    """Twice the longest common subsequence length over both token counts.

    Use the bit-parallel LCS recurrence. A set bit marks a column where the
    current row's length increases. Subtraction selects the first available
    match after each previous increase, without a quadratic table of cells.
    """
    positions = {}
    for index, token in enumerate(right):
        positions[token] = positions.get(token, 0) | (1 << index)
    row = 0
    for token in left:
        matches = row | positions.get(token, 0)
        row = matches & ~(matches - ((row << 1) | 1))
        if rows is not None:
            rows.append(row)
    return 2 * row.bit_count() / (len(left) + len(right))


def aligned_words(left, right, rows):
    """Trace one longest ordered sequence through the saved bit rows."""
    i, j = len(left) - 1, len(right) - 1
    pairs = []
    while i >= 0 and j >= 0:
        if left[i].group().casefold() == right[j].group().casefold():
            pairs.append((left[i], right[j]))
            i -= 1
            j -= 1
        elif rows[i] & (1 << j):
            # Removing the right word would shorten the best alignment.
            i -= 1
        else:
            j -= 1
    return reversed(pairs)


def _with_punctuation(text, start, end):
    # A currency sign just before the first token belongs in the comparison.
    while start and not text[start - 1].isspace() and not text[start - 1].isalnum():
        start -= 1
    while end < len(text) and not text[end].isspace() and not text[end].isalnum():
        end += 1
    return start, end


def literal_differences(left, right, spans, matched):
    """Ranges between equal words, including punctuation, case and units."""
    a, end_a = _with_punctuation(left, *spans[0])
    b, end_b = _with_punctuation(right, *spans[1])
    changes = []

    def compare(i, j):
        start, other = a, b
        if left[start:i] == right[other:j]:
            return
        # Leave a zero-width interval where only the other record has text.
        while (
            start < i
            and other < j
            and left[start] == right[other]
            and not left[start].isalnum()
        ):
            start += 1
            other += 1
        while (
            start < i
            and other < j
            and left[i - 1] == right[j - 1]
            and not left[i - 1].isalnum()
        ):
            i -= 1
            j -= 1
        changes.append([start, i, other, j])

    for first, second in matched:
        if first.group() != second.group():
            continue
        compare(first.start(), second.start())
        a, b = first.end(), second.end()
    compare(end_a, end_b)
    return changes
