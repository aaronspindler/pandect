"""Count observable writing habits within exact, uninterrupted source ranges."""

import re
from collections import Counter
from dataclasses import dataclass
from statistics import fmean

from text.analysis.deterministic import SPELLING_VARIANTS
from text.analysis.shared import FUNCTION_WORDS, WORD


@dataclass(frozen=True)
class Feature:
    family: str
    label: str
    denominator: str


@dataclass(frozen=True)
class Measurement:
    count: int
    denominator: int
    occurrence: tuple[int, int] | None
    opportunity: tuple[int, int] | None


# A listed choice has an opportunity only where one of its forms occurs.
SPELLINGS = dict(zip(SPELLING_VARIANTS[::2], SPELLING_VARIANTS[1::2], strict=True))
CONTRACTIONS = {
    "can't": "cannot",
    "don't": "do not",
    "wouldn't": "would not",
    "we're": "we are",
}
FEATURES = {
    f"function.{word}": Feature("function", f"Function word “{word}”", "words")
    for word in sorted(FUNCTION_WORDS)
}
CHOICES = {}
for family, choices in (("spelling", SPELLINGS), ("contraction", CONTRACTIONS)):
    for form, alternative in choices.items():
        CHOICES[f"{family}.{form}"] = (form, alternative)
        FEATURES[f"{family}.{form}"] = Feature(
            family,
            f"“{form}” among “{form}” / “{alternative}”",
            f"{form} / {alternative}",
        )

FEATURES.update(
    {
        "capital.initial": Feature("capital", "Initial capital", "words with case"),
        "capital.all": Feature(
            "capital", "All capitals", "words with at least two cased letters"
        ),
        **{
            f"punctuation.{key}": Feature("punctuation", label, "punctuation runs")
            for key, label in {
                "mixed": "Mixed question and exclamation marks",
                "exclamation": "Repeated exclamation marks",
                "question": "Repeated question marks",
                "ellipsis": "Ellipsis",
                "comma": "Single comma",
            }.items()
        },
        **{
            f"word_length.{key}": Feature("word_length", label, "words")
            for key, label in (
                ("short", "Words of 1–3 letters"),
                ("medium", "Words of 4–7 letters"),
                ("long", "Words of 8 or more letters"),
            )
        },
        **{
            f"sentence_length.{key}": Feature("sentence_length", label, "sentences")
            for key, label in (
                ("short", "Sentences of 1–6 words"),
                ("medium", "Sentences of 7–15 words"),
                ("long", "Sentences of 16 or more words"),
            )
        },
    }
)
PUNCTUATION = re.compile(r"[.!?,:;…！？。，]+")
SENTENCE_END = re.compile(r"(?<![.!?…。！？])[.!?…。！？]+(?=\s|$)|\r?\n[ \t]*\r?\n")


def _choice_patterns():
    choices = {}
    for family, variants in (("contraction", CONTRACTIONS), ("spelling", SPELLINGS)):
        for form, alternative in variants.items():
            first = re.escape(form).replace("'", "['’]")
            other = re.escape(alternative).replace(r"\ ", "[ \\t]+")
            choices[f"{family}.{form}"] = re.compile(
                rf"(?<![\w'’])(?:(?P<counted>{first})|{other})(?![\w'’])", re.I
            )
    return choices


CHOICE_PATTERNS = _choice_patterns()


def _length_bin(size, short, medium):
    if size <= short:
        return "short"
    if size <= medium:
        return "medium"
    return "long"


def _punctuation_type(value):
    value = value.translate(str.maketrans("！？，", "!?,"))
    if set(value) == {"?", "!"}:
        return "mixed"
    if len(value) >= 2 and set(value) == {"!"}:
        return "exclamation"
    if len(value) >= 2 and set(value) == {"?"}:
        return "question"
    if set(value) == {"…"} or (len(value) >= 3 and set(value) == {"."}):
        return "ellipsis"
    if value == ",":
        return "comma"
    return None


def measure(text, ranges):
    counts = Counter()
    examples = {}

    def observe(key, span):
        counts[key] += 1
        examples.setdefault(key, span)

    for start, end in ranges:
        for word in WORD.finditer(text, start, end):
            value = word.group()
            span = word.span()
            observe("words", span)
            folded = value.casefold()
            if folded in FUNCTION_WORDS:
                observe(f"function.{folded}", span)
            length = sum(char.isalpha() for char in value)
            observe(f"word_length.{_length_bin(length, 3, 7)}", span)
            cased_letters = sum(char.lower() != char.upper() for char in value)
            if cased_letters:
                observe("words with case", span)
                if value[0].isupper():
                    observe("capital.initial", span)
            if cased_letters >= 2:
                observe("words with at least two cased letters", span)
                if value.isupper():
                    observe("capital.all", span)

        for key, pattern in CHOICE_PATTERNS.items():
            for choice in pattern.finditer(text, start, end):
                observe(FEATURES[key].denominator, choice.span())
                if choice["counted"] is not None:
                    observe(key, choice.span())

        for run in PUNCTUATION.finditer(text, start, end):
            observe("punctuation runs", run.span())
            if kind := _punctuation_type(run.group()):
                observe(f"punctuation.{kind}", run.span())

        cursor = start
        for boundary in SENTENCE_END.finditer(text, start, end):
            _sentence(text, cursor, boundary.end(), observe)
            cursor = boundary.end()
        _sentence(text, cursor, end, observe)

    return {
        key: Measurement(
            counts[key],
            counts[spec.denominator],
            examples.get(key),
            examples.get(spec.denominator),
        )
        for key, spec in FEATURES.items()
    }, counts["words"]


def _sentence(text, start, end, observe):
    words = list(WORD.finditer(text, start, end))
    if words:
        span = (words[0].start(), words[-1].end())
        observe("sentences", span)
        observe(f"sentence_length.{_length_bin(len(words), 6, 15)}", span)


def style_distance(document_a, document_b):
    """Mean absolute rate gap within, then across, observed feature families."""
    differences = {}
    for key, spec in FEATURES.items():
        left, right = document_a.style[key], document_b.style[key]
        if (
            left.denominator
            and right.denominator
            and (key in CHOICES or left.count or right.count)
        ):
            gap = abs(left.count / left.denominator - right.count / right.denominator)
            differences.setdefault(spec.family, []).append(gap)
    return (
        fmean(fmean(group) for group in differences.values()) if differences else None
    )
