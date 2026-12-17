from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from core.case_search import conversations, exact, hosted, indexing, lifecycle, material
from core.case_search.cloudflare import HostedSearchError
from core.case_search.tests.fixtures import indexed, search_chunk
from core.evidence.retention import set_evidence_archive
from core.evidence_chat import corpus
from core.models import HostedSearchItem, HostedSearchSource
from core.tests.testing import EvidenceViewTestMixin
from people.models import Person
from phone.models import TextMessageEvidence


class ConversationSearchTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.recipient = Person.objects.create(case=self.case, first_name="Quinn")
        self.owner = self.users["owner"]
        self.start = datetime(2025, 3, 1, 10, 1, tzinfo=UTC)

    def message(self, body, minute, reply=False, **overrides):
        participants = (self.person, self.recipient)
        sender, recipient = reversed(participants) if reply else participants
        return TextMessageEvidence.objects.create(
            **{
                "case": self.case,
                "uploaded_by": self.owner,
                "title": "Test",
                "sender": sender,
                "recipient": recipient,
                "body": body,
                "occurred_at": self.start + timedelta(minutes=minute),
                **overrides,
            }
        )

    def test_all_records_keeps_individual_citations_in_a_grouped_passage(self):
        first = self.message("The lobby is open.", 0)
        second = self.message("Meet you there.", 1, reply=True)
        filters = {"record_type": "", "start": None, "end": None}
        with indexed(self.case, [(*conversations.MESSAGE, first.pk)]):
            source = HostedSearchItem.objects.get().source
            group = material.read(self.case, source, filters=filters)
            self.assertEqual(
                [hit.locator["pk"] for hit, _, _ in group.matches(group.text)],
                [str(first.pk), str(second.pk)],
            )
            counts, _ = material.source_coverage(self.case, source.index)
            self.assertEqual(counts["indexed"], 2)
            self.assertIsNone(
                material.read(self.case, source, filters={"record_type": "document"})
            )
            self.assertEqual(
                [quote for _, _, quote in group.matches(group.text)],
                [first.body, second.body],
            )

    def test_ranks_passages_before_limiting_individual_sources(self):
        batch = [self.message("OK.", i) for i in range(11)]
        first = self.message("Meet me at arrivals.", 11, reply=True)
        second = self.message("Arrivals at noon.", 40)
        last = self.message("Thanks.", 41, reply=True)
        with indexed(
            self.case,
            [(*conversations.MESSAGE, item.pk) for item in (first, second)],
        ):
            ranked = hosted.passages(self.case, self.owner, "arrivals", limit=2)
            self.assertEqual([len(group) for group in ranked], [12, 2])
            self.assertEqual(
                [found.locator["pk"] for found, _, _ in ranked[0]],
                [str(m.pk) for m in [*batch, first]],
            )
            picks = hosted.hits(self.case, self.owner, "arrivals", limit=2)
            chat = hosted.search(
                self.case, self.owner, "arrivals", limit=2, chat_scope=True
            )
            expected = [str(first.pk), str(second.pk)]
            self.assertEqual([hit[0].locator["pk"] for hit in picks], expected)
            self.assertEqual([loc["pk"] for loc, _ in chat], expected)
            self.login("viewer")
            url = reverse("core:search:results", args=[self.case.pk])
            response = self.client.get(url, {"q": "arrivals"})
            self.assertContains(response, "2 ranked passages returned.")
            self.assertContains(response, "2 occurrences in 2 records.")
            self.assertContains(response, 'class="case-search-passage"', count=2)
            self.assertContains(response, "Conversation · 12 messages")
            top, other = response.context["rows"]
            self.assertEqual(top["preview"], top["messages"][-1])
            self.assertEqual(top["preview"]["excerpt"], first.body)
            self.assertEqual(other["preview"]["excerpt"], second.body)
            self.assertEqual(len(response.context["exact_rows"]), 2)
            for row, message in zip(
                top["messages"] + other["messages"],
                [*batch, first, second, last],
                strict=True,
            ):
                self.assertIn(str(message.pk), row["url"])
                self.assertIn(str(self.case.pk), row["url"])
                self.assertEqual(row["excerpt"], message.body)
                self.assertEqual(row["message"]["sender"], str(message.sender))
                self.assertEqual(
                    row["message"]["instant"], message.occurred_at.isoformat()
                )
            original = self.client.get(top["preview"]["url"])
            back = original.context["citation_back_url"]
            self.assertIn("local_only=1", back)
            self.assertIn("q=arrivals", back)
            repeated = exact.search(self.case, self.owner, "OK.", body_only=True)
            self.assertEqual((repeated.occurrences, repeated.records), (11, 11))

    def test_questions_keep_nearby_context_after_each_passage_gets_a_turn(self):
        other = self.message("The museum owns the original prints.", 0)
        self.message("Noted.", 1, reply=True)
        first = self.message("Afternoon.", 40)
        anchor = self.message("The exhibition closes before our train arrives.", 41)
        detail = self.message("Request an evening viewing.", 42, reply=True)
        self.message("I have the floor plans in a separate envelope.", 43)
        with indexed(
            self.case,
            [(*conversations.MESSAGE, row.pk) for row in (other, first)],
        ):
            chunks = []
            for row in (other, first):
                item = HostedSearchItem.objects.get(source__source_key=row.pk)
                _, text, _ = material.current_upload(self.case, item)
                chunks.append(search_chunk(item.filename, text))
            question = "How could we see the exhibition?"
            with patch(
                "core.case_search.cloudflare.request", return_value={"chunks": chunks}
            ):
                args = self.case, self.owner, question
                full = hosted.passages(*args)
                self.assertEqual(full[1][0][2], first.body)
                chat = hosted.search(*args, chat_scope=True, limit=3)
                self.assertEqual(
                    [(loc["pk"], start) for loc, start in chat],
                    [(str(row.pk), 0) for row in (other, anchor, detail)],
                )
                all_hits = hosted.hits(*args)
                self.assertCountEqual(all_hits, full[0] + full[1])
                keyword = hosted.hits(self.case, self.owner, "museum", limit=3)
                self.assertEqual(keyword[-1][2], "Noted.")

    def test_question_context_can_precede_the_preview(self):
        first = self.message("Please call back.", 0)
        lead = self.message("The studio floods in winter.", 1)
        reply = self.message("We moved the canvases to higher ground.", 2, reply=True)
        self.message("Good.", 3)
        with indexed(self.case, [(*conversations.MESSAGE, first.pk)]):
            item = HostedSearchItem.objects.get()
            _, text, _ = material.current_upload(self.case, item)
            with patch(
                "core.case_search.cloudflare.request",
                return_value={"chunks": [search_chunk(item.filename, text)]},
            ):
                hits = hosted.hits(
                    self.case, self.owner, "Why did the art move?", limit=2
                )
            self.assertEqual([hit[2] for hit in hits], [reply.body, lead.body])

    def test_split_chunks_share_a_turn_for_individual_source_budgets(self):
        first = self.message("At the platform.", 0)
        reply = self.message("Take the express.", 1, reply=True)
        other = self.message("Next stop.", 40)
        self.message("Understood.", 41, reply=True)
        with indexed(
            self.case,
            [(*conversations.MESSAGE, item.pk) for item in (first, other)],
        ):
            keys = {
                item.source.source_key: item.filename
                for item in HostedSearchItem.objects.select_related("source")
            }
            chunks = [
                search_chunk(keys[first.pk], first.body),
                search_chunk(keys[first.pk], reply.body),
                search_chunk(keys[other.pk], other.body),
            ]
            with patch(
                "core.case_search.cloudflare.request", return_value={"chunks": chunks}
            ):
                args = self.case, self.owner, "train"
                ranked = hosted.passages(*args, limit=2)
                self.assertEqual([p[0][2] for p in ranked], [first.body, reply.body])
                picks = hosted.hits(*args, limit=2)
                self.assertEqual([hit[2] for hit in picks], [first.body, other.body])
                chat = hosted.search(*args, limit=2, chat_scope=True)
                self.assertEqual(
                    [loc["pk"] for loc, _ in chat], [str(first.pk), str(other.pk)]
                )
                all_hits = hosted.hits(*args, limit=3)
                self.assertEqual(
                    [hit[2] for hit in all_hits], [first.body, other.body, reply.body]
                )

    def test_no_weak_expansion_without_the_passage_comparison(self):
        first = self.message("We just landed.", 0)
        reply = self.message("We met at the terminal.", 1, reply=True)
        with indexed(self.case, [(*conversations.MESSAGE, first.pk)]):
            item = HostedSearchItem.objects.get()
            exchange = material.read(self.case, item.source, item.start)
            dialogue = exchange.text[: exchange.spans[1][1]]
            metadata = exchange.text[exchange.spans[2][0] :]
            key = item.filename
            leader = search_chunk(key, dialogue, vector=0.35, relevance=0.7)
            rival = search_chunk(key, reply.body, vector=0.39, relevance=0.2)
            args = self.case, self.owner, "Where did they meet?"
            with patch("core.case_search.cloudflare.request") as request:
                request.return_value = {"chunks": [leader, rival]}
                self.assertEqual(hosted.passages(*args), [])
                request.assert_called_once()
                options = request.call_args.kwargs["payload"]["ai_search_options"]
                self.assertEqual(options["retrieval"]["match_threshold"], 0.4)
                self.assertFalse(options["reranking"]["enabled"])
                for query in (
                    "Which terminal did they use?",
                    "Where did they meet at 5?",
                    'Where did they "meet"?',
                    "Where did @they meet?",
                    "airport pickup",
                ):
                    with self.subTest(query=query):
                        self.assertEqual(hosted.hits(self.case, self.owner, query), [])
                        options = request.call_args.kwargs["payload"][
                            "ai_search_options"
                        ]
                        self.assertFalse(options["reranking"]["enabled"])
                        self.assertEqual(options["retrieval"]["match_threshold"], 0.4)

                for chunks in (
                    [leader],
                    [
                        leader,
                        search_chunk(key, reply.body, vector=0.39, relevance=0.69),
                    ],
                    [leader, search_chunk(key, reply.body, vector=0.39, relevance=0.7)],
                    [search_chunk(key, dialogue, vector=0.32, relevance=0.8), rival],
                    [leader] + [rival] * 10,
                    [leader | {"text": metadata}, rival],
                ):
                    with self.subTest(chunks=chunks):
                        request.return_value = {"chunks": chunks}
                        self.assertEqual(hosted.hits(*args), [])

                request.return_value = {"chunks": [search_chunk(key, reply.body)]}
                self.assertTrue(hosted.hits(self.case, self.owner, "Driver's name"))

                # A fabricated winner cannot promote the runner-up.
                request.return_value = {
                    "chunks": [leader | {"text": "fabricated"}, rival]
                }
                coverage = {}
                self.assertEqual(hosted.hits(*args, coverage=coverage), [])
                # A fabricated low-score result is never considered. A forged
                # strong match must still fail verification and flag coverage.
                self.assertFalse(coverage.get("related_unverified"))
                request.return_value["chunks"][0]["scoring_details"] = {
                    "vector_score": 0.7
                }
                self.assertEqual(hosted.hits(*args, coverage=coverage), [])
                self.assertTrue(coverage["related_unverified"])

    def test_weak_context_cannot_be_chosen_by_a_smaller_source_limit(self):
        prompt = self.message("Is that all?", 0)
        reply = self.message("We waited at the hotel.", 1, reply=True)
        neighbour = self.message("All done.", 2)
        with (
            indexed(self.case, [(*conversations.MESSAGE, prompt.pk)]),
            patch("core.case_search.cloudflare.request") as request,
        ):
            item = HostedSearchItem.objects.get()
            exchange = material.read(self.case, item.source, item.start)
            dialogue = exchange.text[: exchange.spans[2][1]]
            leader = search_chunk(item.filename, dialogue, vector=0.36, relevance=0.5)
            rival = search_chunk(item.filename, prompt.body, vector=0.38, relevance=0.1)
            request.return_value = {"chunks": [leader, rival]}
            args = self.case, self.owner, "Where did they wait?"
            self.assertEqual(hosted.passages(*args), [])
            self.assertEqual(hosted.hits(*args), [])
            self.assertEqual(
                hosted.search(
                    *args, chat_scope=True, filters={"record_type": "text-message"}
                ),
                [],
            )
            # A close runner-up outside the first two candidates must still
            # prevent a weak match when the caller wants only one source.
            close = search_chunk(
                item.filename, neighbour.body, vector=0.34, relevance=0.49
            )
            request.return_value = {"chunks": [rival, leader, close]}
            self.assertEqual(hosted.hits(*args, limit=1), [])
            # An ordinary match still supplies the remaining context in turn.
            leader["scoring_details"]["vector_score"] = 0.41
            self.assertEqual(
                [text for _, _, text in hosted.hits(*args)],
                [reply.body, prompt.body, neighbour.body],
            )

    def test_vector_floor_is_inclusive_regardless_of_wording_or_reranking(self):
        prompt = self.message("Meet at eight.", 0)
        reply = self.message("We met in the park.", 1, reply=True)
        with (
            indexed(self.case, [(*conversations.MESSAGE, prompt.pk)]),
            patch("core.case_search.cloudflare.request") as request,
        ):
            key = HostedSearchItem.objects.get().filename
            request.return_value = {
                "chunks": [
                    search_chunk(key, reply.body, vector=0.399, relevance=1.0),
                    search_chunk(key, prompt.body, vector=0.4, relevance=0.0),
                ]
            }
            for query in ("Where did they meet?", "Which location?", "meeting time"):
                with self.subTest(query=query):
                    hits = hosted.hits(self.case, self.owner, query)
                    self.assertEqual([hit[2] for hit in hits], [prompt.body])

    def test_stronger_prompt_does_not_hide_a_separately_ranked_reply(self):
        first = self.message("Have you checked the stamp?", 0)
        reply = self.message("It was posted from Ottawa.", 1, reply=True)
        with indexed(self.case, [(*conversations.MESSAGE, first.pk)]):
            key = HostedSearchItem.objects.get().filename
            chunks = [
                search_chunk(key, reply.body, vector=0.42, relevance=0.8),
                search_chunk(key, first.body, vector=0.64, relevance=0.2),
            ]
            with patch(
                "core.case_search.cloudflare.request", return_value={"chunks": chunks}
            ):
                groups = hosted.passages(
                    self.case, self.owner, "Where did they post it?"
                )
                self.assertEqual(
                    [group[0][2] for group in groups], [first.body, reply.body]
                )

    def test_mixed_chunks_keep_message_order_and_label_metadata(self):
        first = self.message("Outside this chunk", 0)
        second = self.message("South door", 1, reply=True)
        with indexed(self.case, [(*conversations.MESSAGE, first.pk)]):
            item = HostedSearchItem.objects.get()
            exchange = material.read(self.case, item.source, item.start)
            # A chunk can span the final line of dialogue and metadata from
            # the beginning of the exchange. Never attribute one to the other.
            chunk = exchange.text[
                exchange.text.index(second.body) : exchange.spans[2][1]
            ]
            self.login("viewer")
            with patch(
                "core.case_search.cloudflare.request",
                return_value={"chunks": [search_chunk(item.filename, chunk)]},
            ):
                response = self.client.get(
                    reverse("core:search:results", args=[self.case.pk]),
                    {"q": "entrance"},
                    headers={"X-Pandect-Search": "related"},
                )
            [passage] = response.context["rows"]
            details, reply = passage["messages"]
            self.assertTrue(details["message_metadata"])
            self.assertIn(str(first.pk), details["url"])
            self.assertFalse(reply["message_metadata"])
            self.assertIn(str(second.pk), reply["url"])
            self.assertEqual(passage["preview"], reply)
            self.assertContains(response, "Message metadata", count=1)
            self.assertNotContains(response, first.body)

    def test_overlaps_and_filters_leave_only_verified_message_spans(self):
        first = self.message("Wrong day", 0)
        second = self.message("A short quote.", 1, reply=True)
        third = self.message("Last words", 2)
        with indexed(self.case, [(*conversations.MESSAGE, first.pk)]):
            item = HostedSearchItem.objects.get()
            _, upload, _ = material.current_upload(self.case, item)

            def chunk(text):
                return search_chunk(item.filename, text)

            header = upload.split(first.body)[0]
            chunks = [
                chunk(header),
                chunk("fabricated"),
                chunk("short quote."),
                chunk("short quote."),
                chunk(upload[upload.index("short quote.") : upload.index("words")]),
            ]
            with patch(
                "core.case_search.cloudflare.request", return_value={"chunks": chunks}
            ):
                coverage = {}
                passages = hosted.passages(
                    self.case, self.owner, "terminal", limit=2, coverage=coverage
                )
                self.assertTrue(coverage["related_unverified"])
                [(source, offset, text)], [(final, start, partial)] = passages
                self.assertEqual(source.locator["pk"], str(second.pk))
                self.assertEqual((offset, text), (2, "short quote."))
                self.assertEqual(final.locator["pk"], str(third.pk))
                self.assertEqual((start, partial), (0, "Last "))
                [(member, _, _)] = hosted.passages(
                    self.case,
                    self.owner,
                    "terminal",
                    filters={"start": third.occurred_at},
                )[0]
                self.assertEqual(member.locator["pk"], str(third.pk))

    def test_reverse_delivery_repeated_words_and_date_filters_cite_each_speaker(self):
        first = self.message("Which terminal?", 0)
        second = self.message("Three.", 1, reply=True)
        third = self.message("Three.", 2)
        self.message("Later", 40)
        outsider = Person.objects.create(case=self.case, first_name="Different")
        self.message("Different thread", 1, recipient=outsider)
        with indexed(self.case, [(*conversations.MESSAGE, third.pk)]):
            item = HostedSearchItem.objects.get()
            self.assertEqual(item.source.source_key, first.pk)
            _, upload, meta = material.current_upload(self.case, item)
            self.assertIn("Quinn\nThree.", upload)
            self.assertNotIn("Different thread", upload)
            self.assertNotIn("Later", upload)
            self.assertNotIn(str(first.pk), upload)
            self.assertEqual(meta["surface"], "original")
            self.assertEqual(indexing.indexed_sources(item.source.index), 3)
            match = search_chunk(item.filename, "Three.")
            with patch(
                "core.case_search.cloudflare.request",
                return_value={"chunks": [match, match]},
            ):
                hits = hosted.hits(self.case, self.owner, "airport")
                self.assertEqual(
                    [h[0].locator["pk"] for h in hits], [str(second.pk), str(third.pk)]
                )
                for member, start, quote in hits:
                    self.assertEqual((start, quote), (0, "Three."))
                    self.assertIn(member.locator["pk"], member.url)
                    self.assertIsNotNone(
                        corpus.cite(self.case, member.locator, start, quote)
                    )
                hits = hosted.hits(
                    self.case,
                    self.owner,
                    "airport",
                    filters={"start": third.occurred_at},
                )
                self.assertEqual([h[0].locator["pk"] for h in hits], [str(third.pk)])
            literal = exact.search(self.case, self.owner, "Three.", body_only=True)
            self.assertEqual((literal.records, literal.occurrences), (2, 2))
            self.assertEqual(
                exact.search(self.case, self.owner, "Three.\nThree.").records, 0
            )

    def test_unchanged_batch_is_stable_and_changed_member_withdraws_old_version(self):
        messages = [self.message("airport", 0), self.message("arrivals", 2, reply=True)]
        with indexed(
            self.case, [(*conversations.MESSAGE, m.pk) for m in messages]
        ) as publish:
            receipt = HostedSearchItem.objects.get()
            sources = HostedSearchSource.objects.filter(index=receipt.source.index)
            sources.update(dirty=True, offset=0)
            lifecycle.prepare_passages(self.case, sources)
            self.assertEqual(HostedSearchItem.objects.get().pk, receipt.pk)
            self.assertFalse(sources.filter(dirty=True).exists())
            messages[1].title = "Corrected heading"
            messages[1].save(update_fields=["title"])
            self.assertIsNone(material.current_upload(self.case, receipt))
            self.assertEqual(hosted.hits(self.case, self.owner, "airport"), [])
            publish([(*conversations.MESSAGE, messages[1].pk)])
            self.assertEqual(
                HostedSearchItem.objects.get(pk=receipt.pk).status, "delete"
            )
            self.assertEqual(indexing.indexed_sources(receipt.source.index), 2)
            self.assertEqual(len(hosted.hits(self.case, self.owner, "Corrected")), 2)
            set_evidence_archive(
                self.owner, self.case.pk, "text-message", messages[1].pk, archived=True
            )
            self.assertEqual(indexing.indexed_sources(receipt.source.index), 0)
            self.assertFalse(HostedSearchItem.objects.exclude(status="delete").exists())
            with self.assertRaisesMessage(HostedSearchError, "search_preparing"):
                hosted.hits(self.case, self.owner, "arrivals")
            publish([(*conversations.MESSAGE, messages[0].pk)])
            self.assertEqual(indexing.indexed_sources(receipt.source.index), 1)
            self.assertEqual(len(hosted.hits(self.case, self.owner, "airport")), 1)

    def test_long_message_remains_citable_in_separate_windows(self):
        large = self.message("x" * 9100 + "airport", 1)
        self.message("adjacent", 2)
        with indexed(self.case, [(*conversations.MESSAGE, large.pk)]):
            self.assertGreater(HostedSearchItem.objects.count(), 1)
            for receipt in HostedSearchItem.objects.all():
                upload = material.current_upload(self.case, receipt)
                self.assertIsNotNone(upload)
                self.assertLessEqual(len(upload[1]), material.WINDOW)
            ((loc, start),) = hosted.search(self.case, self.owner, "airport")
            self.assertEqual(loc["pk"], str(large.pk))
            self.assertIsNotNone(corpus.cite(self.case, loc, start, "x"))

    def test_chat_interleaves_two_locally_enforced_rankings(self):
        first = self.message("Airport", 0)
        with indexed(
            self.case,
            [(*conversations.MESSAGE, first.pk), ("record", "person", self.person.pk)],
        ):
            chunks = [
                search_chunk(
                    receipt.filename, material.current_upload(self.case, receipt)[1]
                )
                for receipt in HostedSearchItem.objects.order_by("-source__surface")
            ]
            with patch(
                "core.case_search.cloudflare.request", return_value={"chunks": chunks}
            ) as request:
                query = "Where did they meet?"
                hits = hosted.search(self.case, self.owner, query, chat_scope=True)
                self.assertEqual(
                    [loc["surface"] for loc, _ in hits], ["original", "record"]
                )
                options = [
                    c.kwargs["payload"]["ai_search_options"]
                    for c in request.call_args_list
                ]
                self.assertEqual(
                    [opt["retrieval"]["filters"]["surface"]["$in"] for opt in options],
                    [list(hosted.EVIDENCE), list(hosted.INTERPRETATIONS)],
                )
                self.assertEqual(
                    [opt["reranking"]["enabled"] for opt in options], [False, False]
                )
                hosted.search(
                    self.case, self.owner, query, filters={"record_type": "person"}
                )
                people = request.call_args.kwargs["payload"]["ai_search_options"]
                self.assertFalse(people["reranking"]["enabled"])
                self.assertEqual(people["retrieval"]["match_threshold"], 0.4)

    def test_late_long_message_splits_an_existing_group_before_upload(self):
        first = self.message("Which airport?", 0)
        last = self.message("Arrivals", 2, reply=True)
        with indexed(self.case, [(*conversations.MESSAGE, first.pk)]) as publish:
            old = HostedSearchItem.objects.get()
            middle = self.message("x" * 13_000, 1)
            self.assertFalse(hosted.hits(self.case, self.owner, "airport"))
            self.assertIsNone(material.current_upload(self.case, old))
            publish([(*conversations.MESSAGE, m.pk) for m in (middle, first, last)])
            self.assertEqual(HostedSearchItem.objects.get(pk=old.pk).status, "delete")
            self.assertFalse(
                HostedSearchSource.objects.filter(group_leader__isnull=False).exists()
            )
            self.assertEqual(indexing.indexed_sources(old.source.index), 3)

    def _finish_pending(self, index):
        sources = HostedSearchSource.objects.filter(index=index)
        for _ in range(8):
            if not lifecycle.prepare_passages(self.case, sources):
                break
        self.assertFalse(sources.filter(dirty=True).exists())
        for item in HostedSearchItem.objects.filter(source__index=index).exclude(
            status="delete"
        ):
            self.assertIsNotNone(material.current_upload(self.case, item))
            item.status = "completed"
            item.save(update_fields=["status"])

    def test_disjoint_seventeenth_message_subdivides_and_archive_recombines(self):
        initial = [self.message(f"Line {i}", i) for i in range(16)]
        with indexed(self.case, [(*conversations.MESSAGE, initial[0].pk)]):
            old = HostedSearchItem.objects.get()
            index = old.source.index
            late = self.message("Later", 25)
            self.assertEqual(indexing.indexed_sources(index), 0)
            self._finish_pending(index)
            self.assertEqual(indexing.indexed_sources(index), 17)
            self.assertEqual(HostedSearchItem.objects.get(pk=old.pk).status, "delete")
            set_evidence_archive(
                self.owner, self.case.pk, "text-message", late.pk, archived=True
            )
            self._finish_pending(index)
            self.assertEqual(indexing.indexed_sources(index), 16)
            self.assertEqual(
                HostedSearchItem.objects.get(status="completed").pk, old.pk
            )
            set_evidence_archive(
                self.owner, self.case.pk, "text-message", late.pk, archived=False
            )
            self._finish_pending(index)
            self.assertEqual(indexing.indexed_sources(index), 17)

    def test_unordered_same_second_overflow_remains_usable(self):
        batch = [self.message(f"Line {i}", 1) for i in range(16)]
        with indexed(self.case, [(*conversations.MESSAGE, batch[0].pk)]):
            old = HostedSearchItem.objects.get()
            self.message("Another", 1)
            self._finish_pending(old.source.index)
            self.assertEqual(indexing.indexed_sources(old.source.index), 17)
            self.assertEqual(
                HostedSearchItem.objects.filter(status="completed").count(), 17
            )

    def test_expanding_many_messages_cannot_displace_a_second_chat_ranking(self):
        batch = [self.message("Gate" + str(i), i) for i in range(10)]
        self.person.first_name = "Gate"
        self.person.save()
        with indexed(
            self.case,
            [
                (*conversations.MESSAGE, batch[0].pk),
                ("record", "person", self.person.pk),
            ],
        ):
            hits = hosted.search(
                self.case, self.owner, "Gate", limit=6, chat_scope=True
            )
            self.assertEqual(len(hits), 6)
            self.assertEqual(
                [loc["surface"] for loc, _ in hits[:2]], ["original", "record"]
            )
