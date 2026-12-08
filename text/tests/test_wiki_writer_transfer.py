import json
from collections import Counter
from io import BytesIO
from zipfile import ZipFile

from django.test import SimpleTestCase

from scripts.prepare_wiki_writer_transfer import DIRECTORY, _cohort, exchange_groups


class WikiWriterTransferTests(SimpleTestCase):
    def test_preserves_actual_parent_and_text_and_skips_ineligible_replies(self):
        def comment(key, speaker, parent=None, text="A discussion.", header=False):
            return {
                "id": key,
                "speaker": speaker,
                "conversation_id": "thread",
                "meta": {"is_section_header": header},
                "text": text,
                "reply-to": parent,
                "timestamp": 15,
            }

        text = "  Still here!\n\nTwo paragraphs. 🐱 "
        rows = [
            comment("s", "Section Editor", header=True),
            comment("p", "Parent Editor", "s"),
            comment("g", "Reply Editor", "p", text),
            comment("t", "Parent Editor", "p"),
            comment("ip", "192.0.2.23", "p"),
            comment("bot", "CleanupBot", "p"),
            comment("m", "Reply Editor", "p", "[REPLY_TO: header] A valid claim."),
            comment("sig", "Reply Editor", "p", "A valid claim. (talk)"),
            comment("name", "Reply Editor", "p", "I am Reply_Editor"),
            comment("pname", "Reply Editor", "p", "I replied to Parent Editor"),
            comment("q", "Reply Editor", "p", "> a borrowed paragraph"),
            comment("other", "Other Editor"),
            comment("cross", "Reply Editor", "other"),
        ]
        rows[-2]["conversation_id"] = "different"
        data = BytesIO()
        with ZipFile(data, "w") as z:
            z.writestr(DIRECTORY + "conversations.json", '{"thread":{"page_id":1}}')
            z.writestr(DIRECTORY + "utterances.jsonl", "\n".join(map(json.dumps, rows)))
        with ZipFile(data) as archive:
            groups = exchange_groups(archive)
        self.assertEqual(
            dict(groups),
            {"Reply Editor": {(1, "thread", "Parent Editor"): [(15, "g", "p", text)]}},
        )

    def test_reproducible_rosters_require_independent_pages_partners_and_threads(self):
        groups = {}
        for i in range(24):
            writer = f"writer-{i}"
            groups[writer] = {
                (f"page-{j}", f"thread-{i}-{j}", f"partner-{i}-{j}"): [
                    (k, str(k), "parent", "Test wording") for k in range(2 + j)
                ]
                for j in range(4)
            }
        one, people, threads = _cohort(groups, set(), set())
        two, more_people, more_threads = _cohort(groups, people, threads)
        self.assertEqual(len(people), 48)
        self.assertEqual(len(more_people), 96)
        self.assertEqual(len(threads), 36)
        self.assertEqual(len(more_threads), 72)
        self.assertTrue({r["author"] for r in one}.isdisjoint(r["author"] for r in two))
        self.assertEqual(set(Counter(r["author"] for r in one).values()), {12})
        self.assertNotIn("wiki-page:page-0", {r["topic"] for r in one})
        self.assertEqual(one, _cohort(dict(reversed(groups.items())), set(), set())[0])
        self.assertFalse(_cohort(groups, more_people, more_threads)[0])
