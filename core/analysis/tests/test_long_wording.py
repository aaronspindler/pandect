"""Use invented records to distinguish ordered reuse from short shared phrases."""

from django.test import SimpleTestCase

from core.analysis.source_dependence import compare_sources
from text.analysis.deterministic import copied_text
from text.tests.test_analysis import source


def numbered_pair(length):
    words = [str(1000 + index) for index in range(length)]
    edited = [word if i % 7 != 6 else str(7000 + i) for i, word in enumerate(words)]
    return " ".join(words), " ".join(edited)


def pair(a, b):
    sources = [source(text, source="Test", collected_at=None) for text in (a, b)]
    sources[1].item.case_id = sources[0].item.case_id
    return sources


class OrderedWordingTests(SimpleTestCase):
    def test_light_edits_at_both_lengths_and_the_word_limit(self):
        for length in (700, 1400, 5000):
            with self.subTest(length=length):
                a, b = numbered_pair(length)
                sources = pair(a, b)
                self.assertEqual(bool(copied_text(sources, {})["items"]), length == 700)
                report = compare_sources(sources, {})
                (item,) = report["items"]
                self.assertEqual(item["label"], "Shared wording")
                self.assertEqual(item["values"]["Difference scope"], "Whole texts")
                self.assertEqual(len(item["differences"]), length // 7)
                for text, anchor in zip((a, b), item["anchors"], strict=True):
                    self.assertEqual(
                        text[anchor["start"] : anchor["end"]],
                        "1000 1001 1002 1003 1004 1005",
                    )
                for i, (start, end, other, stop) in enumerate(item["differences"]):
                    self.assertEqual(a[start:end], str(1006 + 7 * i))
                    self.assertEqual(b[other:stop], str(7006 + 7 * i))
                self.assertEqual(report["metrics"]["Wording pairs compared"], 1)
                self.assertEqual(report["metrics"]["Wording pairs skipped"], 0)
                self.assertEqual(
                    report["metrics"]["Wording method"], "passage-rules-v3"
                )

    def test_large_repeated_runs_and_multiple_edits_remain_reconstructible(self):
        left = "The author did not approve $600 for this order. " + "ledger " * 1400
        right = (
            "The author did approve €900 for this order. "
            + "ledger " * 1399
            + "invoice "
        )
        (item,) = compare_sources(pair(left, right), {})["items"]
        changes = item["differences"]
        self.assertEqual(len(changes), 3)
        rebuilt = left
        for a, b, c, d in reversed(changes):
            rebuilt = rebuilt[:a] + right[c:d] + rebuilt[b:]
        self.assertEqual(rebuilt, right)

    def test_reversal_unrelated_template_and_short_input(self):
        a, _ = numbered_pair(1400)
        b = " ".join(str(8000 + i) for i in range(1400))
        for other in (" ".join(reversed(a.split())), b):
            (item,) = compare_sources(pair(a, other), {})["items"]
            self.assertEqual(item["label"], "Origin unresolved")
            self.assertNotIn("differences", item)
        header = "Record this notice in the local archive after signing"
        (item,) = compare_sources(pair(f"{header}. {a}", f"{header}! {b}"), {})["items"]
        self.assertEqual(item["values"]["Difference scope"], "Shared passage only")
        self.assertEqual(item["values"]["Ordered token alignment"], "0.64%")
        self.assertEqual(
            item["differences"],
            [[len(header), len(header) + 1, len(header), len(header) + 1]],
        )
        short = compare_sources(pair(a, "Very short."), {})
        self.assertEqual(short["metrics"]["Wording pairs skipped"], 1)

    def test_alignment_near_the_cutoff_does_not_overstate_the_scope(self):
        for common, a, b, display, scope in (
            (439, 77, 78, "<85%", "Shared passage only"),
            (17, 3, 3, "85.00%", "Whole texts"),
        ):
            with self.subTest(common=common):
                start = "shared " * common
                sources = pair(start + "left " * a, start + "right " * b)
                (item,) = compare_sources(sources, {})["items"]
                self.assertEqual(item["values"]["Ordered token alignment"], display)
                self.assertEqual(item["values"]["Difference scope"], scope)

    def test_literal_changes_include_case_units_punctuation_and_negation(self):
        first, _ = numbered_pair(1400)
        for left, right, expected_a, expected_b in (
            ("Pay 600 now", "Pay 900 now", "600", "900"),
            ("On 20/03/2024", "On 21/03/2024", "20", "21"),
            ("Pay $75 now", "Pay €75 now", "$", "€"),
            ("Pay 12.75 now", "Pay 12,75 now", ".", ","),
            ("They did not agree", "They did agree", "not ", ""),
            ("Load 4 kg today", "Load 4 g today", "kg", "g"),
            ("Read ABC now", "Read abc now", "ABC", "abc"),
            ("Final.", "Final!", ".", "!"),
        ):
            a, b = f"{first} {left}", f"{first} {right}"
            with self.subTest(left=left):
                sources = pair(a, b)
                (item,) = compare_sources(sources, {})["items"]
                ((start, end, other, stop),) = item["differences"]
                self.assertEqual(a[start:end], expected_a)
                self.assertEqual(b[other:stop], expected_b)
                (reversed_item,) = compare_sources(sources[::-1], {})["items"]
                self.assertEqual(
                    reversed_item["differences"], [[other, stop, start, end]]
                )
