"""Exact, contiguous wording and whole-text alignment on the same tokens."""

import re

from text.analysis.shared import WORD

MAX_SOURCES = 50
MAX_CHARACTERS = 100_000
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


def alignment_ratio(left, right):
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
    return 2 * row.bit_count() / (len(left) + len(right))
