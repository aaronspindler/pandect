import csv
import json
from datetime import date
from io import StringIO

from django.test import SimpleTestCase
from django.utils.safestring import mark_safe

from core.evidence.packet_output import PacketExhibit, exhibit_schedule, render_packet


class PacketOutputTests(SimpleTestCase):
    def test_redacting_the_excerpt_does_not_remove_other_appearances(self):
        for title, citation, count in (
            ("Rowan Vale", "Page 2", 3),
            ("Interview", "Rowan Vale", 1),
            ("Interview", "Page 2", 0),
        ):
            with self.subTest(title=title, citation=citation):
                html = render_packet(
                    "Handoff",
                    [
                        PacketExhibit(
                            title, "Name withheld", None, "Supporting", citation
                        ),
                        PacketExhibit("Reply", "Declined", None, "Contrary"),
                    ],
                )
                self.assertEqual(html.count("Rowan Vale"), count)

    def test_schedule_quotes_complete_rows_and_marks_formula_like_text(self):
        for value in (
            "=2+2",
            " +3",
            "-9",
            "@user",
            "\tname",
            "\rnote",
            "\nitem",
            "\ufeff＝42",
            "\u200b＋1",
            "－9",
            "＠quay",
        ):
            with self.subTest(value=value):
                exhibit = PacketExhibit(
                    value,
                    value + ', "name"\nnext',
                    None,
                    "Unresolved material",
                    citation=value,
                )
                outputs = exhibit_schedule(
                    value, [exhibit], {"number": 3, "cutoff": date(2026, 9, 21)}
                )
                rows = list(csv.DictReader(StringIO(outputs["csv"], newline="")))
                self.assertEqual(len(rows), 1)
                (exact,) = json.loads(outputs["json"])
                for key in ("brief_title", "title", "excerpt", "citation"):
                    self.assertTrue(rows[0][key].startswith("Text · "))
                    self.assertEqual(rows[0][key], "Text · " + exact[key])
                self.assertEqual(exact["excerpt"], exhibit.excerpt)
                self.assertEqual(exact["role"], "Unresolved material")

    def test_chronology_keeps_exhibit_references_after_sorting_dates(self):
        checksum = "a" * 64
        html = render_packet(
            "Selected correspondence",
            [
                PacketExhibit(
                    "Later response",
                    "I did not go",
                    date(2026, 5, 2),
                    "Contrary material",
                ),
                PacketExhibit(
                    "Undated statement", "I attended", None, "Source excerpt"
                ),
                PacketExhibit(
                    "Earlier plan",
                    "I may attend",
                    date(2026, 5, 1),
                    "Source excerpt",
                    citation="Page 3, first paragraph",
                    source_sha256=checksum,
                ),
            ],
        )
        index, rest = html.split('<section aria-labelledby="packet-chronology">')
        chronology, exhibits = rest.split('<section aria-labelledby="packet-exhibits">')
        self.assertLess(
            index.index('href="#exhibit-1"'), index.index('href="#exhibit-3"')
        )
        self.assertLess(
            chronology.index('href="#exhibit-3"'), chronology.index('href="#exhibit-1"')
        )
        self.assertLess(
            chronology.index('href="#exhibit-1"'), chronology.index('href="#exhibit-2"')
        )
        self.assertIn('<time datetime="2026-05-01">', chronology)
        self.assertIn("Undated", chronology)
        self.assertLess(
            exhibits.index('id="exhibit-1"'), exhibits.index('id="exhibit-3"')
        )
        self.assertIn("Contrary material", exhibits)
        self.assertIn("Page 3, first paragraph", exhibits)
        self.assertEqual(exhibits.count(checksum), 1)

    def test_disclosure_strings_appear_only_as_literal_text(self):
        markup = mark_safe('<img src="https://example.test/private">')
        html = render_packet(
            markup,
            [
                PacketExhibit(
                    markup,
                    f"First line\n[redacted]\n{markup}",
                    None,
                    markup,
                    citation=markup,
                )
            ],
        )

        self.assertNotIn("<img", html)
        self.assertNotIn("<script", html)
        self.assertIn('href="#exhibit-1"', html)
        self.assertIn(
            "First line\n[redacted]\n&lt;img src=&quot;https://example.test/private&quot;&gt;",
            html,
        )
        self.assertNotIn("Retained source SHA-256", html)
