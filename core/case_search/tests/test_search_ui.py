"""Synthetic case-only searches and explicit original selection."""

from datetime import UTC, datetime
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.urls import reverse

from cases.models import CaseMembership
from core.case_search import exact
from core.case_search.cloudflare import HostedSearchError
from core.case_search.discovery import discover, related_sources
from core.case_search.tests.fixtures import CONFIG
from core.evidence.retention import set_evidence_archive
from core.evidence_chat.corpus import Material
from core.tests.testing import EvidenceViewTestMixin
from phone.models import TextMessageEvidence
from text.models import TextEvidence


@override_settings(PANDECT_CLOUDFLARE_SEARCH=CONFIG)
class CaseSearchViewTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.case.external_ai_enabled = True
        self.case.save(update_fields=["external_ai_enabled"])
        self.login("editor")
        self.results = reverse("core:search:results", args=[self.case.pk])
        self.local = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="At the port",
            body="Gate " * 31 + "gateway <script>",
        )
        self.other = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Another register",
            body="Harbour entrance <script>",
        )

    def related_hit(self):
        return next(exact.iter_hits(self.case, self.users["editor"], "entrance"))

    def test_clipped_local_passages_identify_omissions_outside_the_source_text(self):
        body = "a" * 100 + "Arrival" + "b" * 400
        source = TextEvidence.objects.create(
            case=self.case, uploaded_by=self.users["owner"], title="Quay", body=body
        )
        response = self.client.get(self.results, {"q": "Arrival", "local_only": "1"})
        self.assertContains(
            response, "…" + "a" * 80 + "<mark>Arrival</mark>" + "b" * 273 + "…"
        )
        self.assertContains(response, "Characters 101–107")
        self.assertContains(response, "passage=100-107")
        source.refresh_from_db()
        self.assertEqual(source.body, body)

    @patch("core.case_search.views.passages")
    def test_literal_spacing_survives_submission_and_quick_results(self, lookup):
        local = {"q": " Gate ", "type": "text", "local_only": "1"}
        response = self.client.get(self.results, local)
        self.assertEqual(response.context["case_search_query"], " Gate ")
        self.assertContains(response, "30 occurrences in 1 record.")
        self.assertContains(response, "<mark> Gate </mark>", count=30)
        hints = reverse("core:search:suggestions", args=[self.case.pk])
        self.assertEqual(self.client.get(hints, {"q": "  Gate"}).json()["results"], [])
        self.client.get(self.results, {"q": "   "})
        lookup.assert_not_called()

    def test_large_match_counts_keep_the_exact_record_total(self):
        TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Gate register",
            body="Wharf " * 1250,
        )
        page = self.client.get(
            self.results, {"q": "Wharf", "type": "text", "local_only": "1"}
        )
        self.assertContains(page, "1,250 occurrences in 1 record.")
        self.assertContains(page, "Page 1 of 42")

    @patch("core.case_search.views.passages")
    def test_local_pagination_and_stale_counts_never_send_queries(self, lookup):
        params = {"q": "Gate", "type": "text", "whole_words": "1", "match_case": "1"}
        response = self.client.get(self.results, params | {"local_only": "1"})
        self.assertContains(response, "31 occurrences in 1 record.")
        self.assertContains(response, "<mark>Gate</mark>", count=30)
        self.assertNotContains(response, "gateway <script>")
        token = response.context["exact"].revision
        page = self.client.get(self.results, params | {"page": 2, "revision": token})
        self.assertContains(page, "<mark>Gate</mark>", count=1)
        self.assertContains(page, "Page 2 of 2")
        self.assertContains(page, "gateway &lt;script&gt;")
        self.assertContains(page, "passage=150-154")
        changed = self.client.get(self.results, {"q": "other", "revision": token})
        self.assertContains(changed, "Refresh exact matches")
        self.assertNotContains(changed, "0 occurrences")
        lookup.assert_not_called()

    @patch("core.case_search.views.passages")
    def test_soft_visit_fetches_independent_groups_and_rechecks_membership(
        self, lookup
    ):
        lookup.return_value = [[self.related_hit()]]
        query = {"q": "Gate"}
        shell = self.client.get(self.results, query, headers={"HX-Request": "true"})
        self.assertContains(shell, "Searching local text")
        self.assertContains(shell, "Looking for related passages")
        exact_page = self.client.get(
            self.results, query, headers={"X-Pandect-Search": "exact"}
        )
        self.assertContains(exact_page, "32 occurrences in 1 record.")
        self.assertNotContains(exact_page, "Related results")
        lookup.assert_not_called()
        related = self.client.get(
            self.results, query, headers={"X-Pandect-Search": "related"}
        )
        self.assertContains(related, self.other.title)
        self.assertContains(related, "Partial coverage.")
        self.assertNotContains(related, "Exact matches")
        lookup.assert_called_once()
        lookup.reset_mock()
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        denied = self.client.get(
            self.results, query, headers={"X-Pandect-Search": "related"}
        )
        self.assertEqual(denied.status_code, 404)
        lookup.assert_not_called()

    @patch("core.case_search.views.passages")
    def test_either_failure_keeps_the_other_group_available(self, lookup):
        lookup.return_value = [[self.related_hit()]]
        with patch("core.case_search.exact.search", side_effect=DatabaseError):
            local_error = self.client.get(self.results, {"q": "Gate"})
        self.assertContains(local_error, "Local search is unavailable")
        self.assertContains(local_error, self.other.title)
        self.assertNotContains(local_error, "0 occurrences")
        lookup.side_effect = HostedSearchError("search_unavailable")
        remote_error = self.client.get(self.results, {"q": "Gate"})
        self.assertContains(remote_error, "Cloudflare AI Search is unavailable")
        self.assertContains(remote_error, "32 occurrences in 1 record.")
        lookup.side_effect = HostedSearchError("search_deadline")
        timed_out = self.client.get(self.results, {"q": "Gate"})
        self.assertContains(timed_out, "Related search timed out")
        self.assertContains(timed_out, "32 occurrences in 1 record.")

    @patch("core.case_search.views.passages", return_value=[])
    def test_related_coverage_warns_about_a_fully_indexed_partial_file(self, lookup):
        status = {
            "status": "ready",
            "documents": 2,
            "sources_in_scope": 2,
            "partial_extractions": 1,
        }
        with patch("core.case_search.views.search_index_status", return_value=status):
            page = self.client.get(
                self.results, {"q": "absent"}, headers={"X-Pandect-Search": "related"}
            )
        self.assertContains(page, "Partial coverage.")
        self.assertContains(page, "Only part of the text was extracted from 1 file.")
        self.assertContains(page, "Check indexing status")

    def test_partial_file_does_not_report_unavailable_text(self):
        partial = exact.Result("revision", "source", partial_extractions=1)
        with patch("core.case_search.exact.search", return_value=partial):
            page = self.client.get(self.results, {"q": "absent", "local_only": "1"})
        self.assertContains(page, "Partial count.")
        self.assertContains(page, "Only part of the text was extracted from 1 file.")
        self.assertNotContains(page, "Text is unavailable")
        self.assertContains(page, "No exact matches in the available text.")

    def test_partial_count_distinguishes_missing_and_failed_extractions(self):
        partial = exact.Result(
            "revision", "source", missing=3, missing_extractions=2, failed_extractions=1
        )
        with patch("core.case_search.exact.search", return_value=partial):
            page = self.client.get(self.results, {"q": "absent", "local_only": "1"})
        self.assertContains(page, "Text is unavailable for 3 sources.")
        self.assertContains(
            page, "2 sources have no extracted text, including 1 failed extraction."
        )
        self.assertContains(page, "No exact matches in the available text.")
        self.assertNotContains(page, "No exact matches found.")

    def test_same_extraction_gap_is_reported_once(self):
        gaps = exact.Result(
            "revision", "source", missing=2, missing_extractions=2, failed_extractions=1
        )
        with patch("core.case_search.exact.search", return_value=gaps):
            page = self.client.get(self.results, {"q": "absent", "local_only": "1"})
        self.assertNotContains(page, "Text is unavailable for 2 sources.")
        self.assertContains(
            page, "2 sources have no extracted text, including 1 failed extraction."
        )
        self.assertContains(page, "Review processing")

    @patch("core.case_search.views.passages")
    def test_deleted_index_and_return_links_keep_exact_search_local(self, lookup):
        self.case.search_index_deleted = True
        self.case.save(update_fields=["search_index_deleted"])
        response = self.client.get(self.results, {"q": "Gate"})
        self.assertContains(response, "32 occurrences in 1 record.")
        self.assertContains(response, "index was deleted")
        self.assertNotContains(response, 'type="checkbox" name="local_only"')
        lookup.assert_not_called()

    @patch("core.case_search.hosted.hits")
    def test_analysis_picker_adds_a_related_original_only_after_explicit_submit(
        self, lookup
    ):
        lookup.return_value = [self.related_hit()]
        url = reverse("core:analysis:create", args=[self.case.pk])
        query = {"operation": "entities", "q": "Gate"}
        self.client.get(url, query)
        search = query | {"browse_sources": "search"}
        self.client.post(url, search | {"local_only": "1"})
        lookup.assert_not_called()
        result = self.client.post(url, search)
        self.assertContains(result, "Exact matches")
        self.assertContains(result, "Related sources")
        self.assertContains(result, f"{self.results}?q=Gate&amp;local_only=1")
        self.assertContains(
            result, 'href="' + self.related_hit()[0].url.split("?")[0] + "?passage=8-16"
        )
        local = f"text:{self.local.pk}"
        related = f"text:{self.other.pk}"
        self.assertEqual(
            set(dict(result.context["form"].fields["sources"].choices)),
            {local, related},
        )
        changed = self.client.post(
            url, query | {"browse_sources": "next", "sources": [related]}
        )
        self.assertIn(related, changed.context["form"]["sources"].value())
        lookup.assert_called_once()

    @patch("core.case_search.hosted.hits")
    def test_packet_filters_related_originals_and_preserves_explicit_checks(
        self, lookup
    ):
        lookup.return_value = [self.related_hit()]
        picker = self.url("packet")
        search = {"action": "filter", "q": "Gate"}
        result = self.client.post(picker, search)
        self.assertContains(result, "Related sources")
        self.assertContains(result, self.other.title)
        self.assertContains(result, self.local.title)
        token = f"text:{self.other.pk}"
        self.assertContains(result, f'name="source" value="{token}"')
        added = self.client.post(
            result.context["picker_url"],
            {"action": "add", "source": token},
            follow=True,
        )
        self.assertEqual(
            [item["ref"] for item in added.context["selected_sources"]], [token]
        )
        lookup.assert_called_once()
        related_only = self.client.post(picker, search | {"q": "docks"})
        self.assertContains(related_only, "Related sources")
        self.assertContains(related_only, f'name="source" value="{token}"')
        important_only = self.client.post(picker, search | {"important": "1"})
        self.assertNotContains(important_only, self.other.title)
        self.assertNotContains(important_only, self.local.title)
        self.assertContains(
            important_only, "No additional eligible related sources found."
        )

    @patch("core.case_search.hosted.hits")
    def test_pickers_apply_eligibility_and_relevance_before_the_page_limit(
        self, lookup
    ):
        message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            sender=self.person,
            recipient=self.person,
            title="Depot",
            body="Relay closed",
            occurred_at=datetime(2026, 3, 11, tzinfo=UTC),
        )
        originals = [
            TextEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                title=f"Reading {number}",
                body=f"Relay {number}",
            )
            for number in range(26)
        ]
        hits = {
            hit[0].locator["pk"]: hit
            for hit in exact.iter_hits(self.case, self.users["editor"], "relay")
        }
        # The best eligible result predates all the notes. Drop a stale first hit.
        ordered = [originals.pop(), message, *originals]
        lookup.return_value = [hits[str(item.pk)] for item in ordered]
        set_evidence_archive(
            self.users["owner"], self.case.pk, "text", ordered[0].pk, archived=True
        )
        expected = [f"text-message:{message.pk}"] + [
            f"text:{item.pk}" for item in originals[:24]
        ]
        packet = self.client.post(
            self.url("packet"), {"q": "electrical switch", "action": "filter"}
        )
        self.assertEqual([row["ref"] for row in packet.context["additional"]], expected)
        analysis = self.client.post(
            reverse("core:analysis:create", args=[self.case.pk]),
            {
                "q": "electrical switch",
                "operation": "entities",
                "browse_sources": "search",
            },
        )
        self.assertEqual(list(analysis.context["form"].related_choices), expected)

    @patch("core.case_search.hosted.hits")
    def test_a_finding_keeps_its_rank_and_breaks_ties_between_originals(self, lookup):
        # A single related hit can span the 25-choice cutoff.
        keys = [str(UUID(int=i)) for i in range(1, 27)]
        finding = Material(
            {
                "pk": str(UUID(int=27)),
                "surface": "finding",
                "label": "Shared phrase",
                "evidence_id": None,
                "cited_originals": [f"text:{key}" for key in reversed(keys)],
            },
            "/",
            "Harbour records",
        )
        lookup.return_value = [self.related_hit(), (finding, 0, finding.text)]
        result = related_sources(self.case, self.users["editor"], "docks")
        self.assertEqual(
            list(result.excerpts),
            [("text", str(self.other.pk)), *(("text", key) for key in keys)],
        )

    @patch.object(exact, "SCAN_WINDOWS", 1)
    def test_collection_discards_partial_matches_when_original_scan_stops(self):
        # The expanded fold requires checking the original Unicode boundaries.
        special = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Cross",
            body="ßzig",
        )
        query = {"q": "sszig", "type": "text"}
        page = self.client.get(self.url("list"), query)
        self.assertContains(page, "The local search did not finish")
        self.assertContains(page, "Showing evidence without keyword filtering")
        self.assertEqual(
            {row["id"] for row in page.context["rows"]},
            {self.local.pk, self.other.pk, special.pk},
        )
        self.assertFalse(any(row["content_match"] for row in page.context["rows"]))
        # Independent case search can resume the exact scan to completion.
        page = self.client.get(self.results, query | {"local_only": "1"})
        result = page.context["exact"]
        self.assertTrue(result.cursor)
        page = self.client.get(
            self.results, query | {"cursor": result.cursor, "local_only": "1"}
        )
        self.assertContains(page, "1 occurrence in 1 record.")
        self.assertContains(page, special.title)

    def test_broad_original_filter_reopens_only_page_hits_and_respects_unicode(self):
        for _ in range(31):
            self.text()
        current = self.users["editor"]
        matches = discover(self.case, current, "café", kind="text")
        self.assertFalse(matches.excerpts)
        visible = self.client.get(self.url("list"), {"q": "café", "type": "text"})
        self.assertEqual(visible.context["page_obj"].paginator.count, 31)
        self.assertEqual(len(visible.context["rows"]), 25)
        for row in visible.context["rows"]:
            self.assertIn("café", row["content_match"]["excerpt"])
        special = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Cross",
            body="ßzig",
        )
        for query, count in (("sszig", 1), ("szig", 0), ("Cross\nßzig", 0)):
            rows = self.client.get(
                self.url("list"), {"q": query, "type": "text"}
            ).context["rows"]
            self.assertEqual(len(rows), count)
            if count:
                self.assertEqual(rows[0]["id"], special.pk)

    @patch("core.case_search.views.passages")
    def test_account_and_workspace_restoration_reuse_only_local_filters(self, lookup):
        query = {"q": "Gate", "whole_words": "on", "local_only": 1}
        response = self.client.get(self.results, query)
        location = response.context["account_case_location"]
        self.assertEqual(
            parse_qs(urlsplit(location).query),
            {"q": ["Gate"], "whole_words": ["on"], "local_only": ["1"]},
        )
        self.client.get(location)
        self.client.get(self.results, {"q": "Gate"}, headers={"X-Pandect-Restore": "1"})
        lookup.assert_not_called()

    @patch("core.case_search.views.passages")
    def test_replayed_message_dates_and_source_context(self, lookup):
        message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            sender=self.person,
            recipient=self.person,
            title="Gate log",
            body="Gate closed",
            occurred_at=datetime(2026, 12, 13, 3, 15, tzinfo=UTC),
        )
        params = {
            "q": "Gate",
            "type": "text-message",
            "body_only": "1",
            "start": "2026-12-12",
            "end": "2026-12-12",
            "timezone": "America/Toronto",
            "local_only": "1",
        }
        response = self.client.get(self.results, params)
        self.assertContains(response, "1 occurrence in 1 record.")
        self.assertContains(response, "Reported sender Synthetic person")
        self.assertContains(response, message.occurred_at.isoformat())
        self.assertContains(response, "Dates use America/Toronto.")
        found, start, match = response.context["exact"].hits[0]
        self.assertEqual(exact.excerpt(found, start, match)["excerpt"], message.body)
        self.assertNotIn("message_sender", found.locator)
        self.assertNotIn("message_time", found.locator)
        quick = reverse("core:search:suggestions", args=[self.case.pk])
        [row] = self.client.get(quick, params).json()["results"]
        origin = self.client.get(row["url"]).context["citation_back_url"]
        self.assertEqual(
            parse_qs(urlsplit(origin).query), {k: [v] for k, v in params.items()}
        )
        for changes in (
            {"timezone": "UTC"},
            {"match_case": "1", "q": "gate"},
            {"whole_words": "1", "q": "Gat"},
        ):
            self.assertEqual(
                self.client.get(quick, params | changes).json()["results"], []
            )
        self.assertContains(
            self.client.get(self.results, params | {"timezone": "UTC"}),
            "0 occurrences in 0 records.",
        )
        invalid = self.client.get(self.results, params | {"timezone": "Invalid/Zone"})
        self.assertContains(
            invalid, "Clear the filters to reset the time zone.", status_code=400
        )
        lookup.assert_not_called()

        # A provider chunk may contain the whole short message and metadata.
        self.assertIn("SHA-256", found.text)
        lookup.return_value = [[(found, 0, found.text)]]
        related = self.client.get(self.results, {"q": "departure"})
        self.assertContains(related, "Reported sender Synthetic person")
        self.assertContains(related, "Gate closed")
        self.assertNotContains(related, "SHA-256")
