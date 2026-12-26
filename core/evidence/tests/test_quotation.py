"""Private quotation checks and explicit disclosure from the packet editor."""

from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

from django.test import TestCase, override_settings

from core.tests.testing import EvidenceViewTestMixin
from text.models import TextEvidence, WrittenAttribution


@override_settings(PANDECT_AIRGAP=True)
class PacketQuotationTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("editor")
        self.review = self.url("packet_review")

    def prepare(self, body, excerpt, wording="quote"):
        self.original = TextEvidence.objects.create(
            case=self.case,
            title="Private interview",
            source="Reported by Rowan",
            uploaded_by=self.case.owner,
            body=body,
        )
        added = self.client.post(
            self.url("packet"), {"source": [f"text:{self.original.pk}"]}
        )
        return {
            "action": "preview",
            "selection": parse_qs(urlsplit(added.url).query)["selection"][0],
            "title": "Reviewed packet",
            "exhibit-1-number": "1",
            "exhibit-1-kind": "support",
            "exhibit-1-title": "Excerpt",
            "exhibit-1-citation": "Statement, line 4",
            "exhibit-1-wording": wording,
            "exhibit-1-excerpt": excerpt,
        }

    def test_private_context_requires_deliberate_review_and_stays_out_of_export(self):
        for body, excerpt, omitted in (
            ("I never said I saw the handover.", "I saw the handover.", "never said"),
            (
                "Ari wrote, “Blair said ‘we agreed’ yesterday.”",
                "we agreed",
                "Blair said",
            ),
            ("The charge was USD 500 plus tax.", "500", "USD"),
            ("Meet at noon. Cancelled at ten.", "Meet at noon.", "Cancelled at ten."),
            ("Thanks. The gate is blue. Regards.", "The gate is blue.", "Thanks."),
        ):
            with self.subTest(excerpt=excerpt):
                data = self.prepare(body, excerpt)
                preview = self.client.post(self.review, data)
                self.assertContains(preview, "Private quotation review")
                self.assertContains(preview, "Reported by Rowan")
                self.assertContains(preview, omitted)
                start = body.index(excerpt)
                self.assertContains(preview, f"passage={start}-{start + len(excerpt)}")
                self.assertContains(preview, "<mark>" + excerpt + "</mark>", html=True)
                post = data | {
                    "action": "download",
                    "review": preview.context["review"],
                }
                self.assertNotIn(
                    "Content-Disposition", self.client.post(self.review, post)
                )
                packet = self.client.post(self.review, post | {"checked_context": "on"})
                self.assertIn("Content-Disposition", packet)
                self.assertContains(packet, "Direct quotation")
                self.assertContains(packet, excerpt)
                for hidden in (
                    omitted,
                    "Reported by Rowan",
                    "Private quotation review",
                    self.original.sha256,
                ):
                    self.assertNotContains(packet, hidden)

    def test_disambiguate_repeated_words_and_refuse_stale_span(self):
        data = self.prepare("East gate. West gate.", "gate")
        self.assertContains(self.client.post(self.review, data), "more than once")
        wrong = data | {"exhibit-1-quote_start": 3}
        self.assertContains(self.client.post(self.review, wrong), "does not match")
        exact = data | {"exhibit-1-quote_start": 17}
        preview = self.client.post(self.review, exact)
        self.assertContains(preview, "passage=16-20")
        download = exact | {
            "action": "download",
            "review": preview.context["review"],
            "checked_context": "on",
        }
        moved = self.client.post(self.review, download | {"exhibit-1-quote_start": 6})
        self.assertNotIn("Content-Disposition", moved)
        TextEvidence.objects.filter(pk=self.original.pk).update(
            body="East gate. West door."
        )
        changed = self.client.post(self.review, download)
        self.assertNotIn("Content-Disposition", changed)
        self.assertContains(changed, "unavailable")

    def test_redaction_boundaries_and_retained_line_positions(self):
        data = self.prepare("One, two, two.", "One[redacted]two", "redacted")
        self.assertContains(self.client.post(self.review, data), "more than once")
        data = self.prepare("Log\r\nBlue\r\ngate.", "Blue\r\ngate.")
        self.assertContains(self.client.post(self.review, data), "passage=5-16")
        data = self.prepare("Log\r\nBlue\ngate. Blue\r\ngate.", "Blue\r\ngate.")
        self.assertContains(self.client.post(self.review, data), "more than once")
        inside_break = data | {"exhibit-1-quote_start": 5}
        self.assertContains(
            self.client.post(self.review, inside_break), "does not match"
        )
        selected = data | {"exhibit-1-quote_start": 6}
        self.assertContains(self.client.post(self.review, selected), "passage=5-15")
        selected = data | {"exhibit-1-quote_start": 17}
        self.assertContains(self.client.post(self.review, selected), "passage=16-27")
        data = self.prepare("A" + "x" * 12_000 + "B", "A[redacted]B", "redacted")
        self.assertContains(self.client.post(self.review, data), "12,000 characters")

    def test_overlapping_attribution_changes_require_a_new_review(self):
        excerpt = "I saw the handover."
        data = self.prepare("Entry · " + excerpt, excerpt)
        author = WrittenAttribution.objects.create(
            case=self.case,
            text_evidence=self.original,
            person=self.person,
            attributed_by=self.users["editor"],
            start=8,
            end=8 + len(excerpt),
            source_sha256=self.original.sha256,
            text_sha256=sha256(excerpt.encode()).hexdigest(),
        )
        preview = self.client.post(self.review, data)
        self.assertContains(preview, "Investigator attribution")
        self.assertContains(preview, "unconfirmed")
        post = data | {
            "action": "download",
            "checked_context": "on",
            "review": preview.context["review"],
        }
        author.confirmed = True
        author.save()
        changed = self.client.post(self.review, post)
        self.assertNotIn("Content-Disposition", changed)
        self.assertContains(changed, "The packet changed")
        self.assertContains(changed, "(confirmed)")
        author.text_sha256 = "0" * 64
        author.save()
        self.assertContains(self.client.post(self.review, data), "source attributions")

    def test_redacted_gap_and_paraphrase_have_separate_disclosure_labels(self):
        body = "I met Avery at six."
        data = self.prepare(body, "I met [redacted] at six.", "redacted")
        preview = self.client.post(self.review, data)
        self.assertContains(preview, "Avery")
        post = data | {
            "action": "download",
            "review": preview.context["review"],
            "checked_context": "on",
        }
        packet = self.client.post(self.review, post)
        self.assertIn("Content-Disposition", packet)
        self.assertContains(packet, "Redacted passage")
        self.assertContains(packet, "I met [redacted] at six.")
        self.assertNotContains(packet, "Avery")
        for invalid in (
            body,
            "I met [redacted] last year.",
            "I met [redacted]Avery at six.",
        ):
            failed = self.client.post(
                self.review, post | {"exhibit-1-excerpt": invalid}
            )
            self.assertNotIn("Content-Disposition", failed)
            self.assertFalse(failed.context.get("preview"))
        paraphrase = data | {
            "exhibit-1-wording": "paraphrase",
            "exhibit-1-excerpt": "The witness recalled a meeting.",
        }
        preview = self.client.post(self.review, paraphrase)
        self.assertNotContains(preview, "Private quotation review")
        packet = self.client.post(
            self.review,
            paraphrase | {"action": "download", "review": preview.context["review"]},
        )
        self.assertIn("Content-Disposition", packet)
        self.assertContains(packet, "Investigator paraphrase")
        self.assertNotContains(packet, body)
