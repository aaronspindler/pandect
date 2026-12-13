"""Connection groups preserve original identities and conservative coverage."""

from datetime import UTC, datetime

from django.test import TestCase
from django.urls import reverse

from core.analysis.source_selection import snapshot_sources
from core.analysis.tests.test_catalogue import CatalogueTests
from core.important.services import set_finding_mark
from core.models import AnalysisFindingSource, AnalysisReview
from core.tests.testing import EvidenceViewTestMixin
from phone.models import CallEvidenceAttachment, PhoneCallEvidence, TextMessageEvidence
from text.models import TextEvidence


class ConnectionTests(EvidenceViewTestMixin, TestCase):
    publish = CatalogueTests.publish

    def setUp(self):
        super().setUp()
        self.note = self.text()
        self.url = reverse(
            "core:analysis:connections", kwargs={"case_id": self.case.pk}
        )
        self.login("viewer")

    def match(self, original, *, status="complete", parameters=None):
        inputs = snapshot_sources(self.case, [{"kind": "text", "id": original.pk}])
        return self.publish(
            sources=inputs,
            items=[
                {
                    "label": "Email",
                    "text": "Shared@example.test",
                    "values": {"raw": "Shared@EXAMPLE.TEST"},
                    "source_ids": [inputs[0]["id"]],
                }
            ],
            status=status,
            parameters=parameters,
        )

    def test_multiple_runs_for_one_original_are_not_a_connection(self):
        self.match(self.note, parameters={"version": 1})
        self.match(self.note, parameters={"version": 2})
        response = self.client.get(self.url)
        self.assertEqual(response.context["page_obj"].paginator.count, 0)

    def test_occurrences_quote_only_verified_original_ranges_and_return_to_the_group(
        self,
    ):
        address = "shared@example.test"
        text = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Order",
            body="Not in the excerpt "
            + "x" * 200
            + f" Before <script> {address} after.",
        )
        message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Dispatch update",
            sender=self.person,
            recipient=self.person,
            body=f"From {address}. Use the west gate.",
            occurred_at=datetime(2026, 11, 12, 16, tzinfo=UTC),
            collected_at=datetime(2026, 11, 13, 14, tzinfo=UTC),
        )
        for original, kind in [(text, "text"), (message, "text-message")]:
            inputs = snapshot_sources(self.case, [{"kind": kind, "id": original.pk}])
            start = original.body.index(address)
            self.publish(
                sources=inputs,
                items=[
                    {
                        "label": "Email",
                        "text": address,
                        "source_ids": [inputs[0]["id"]],
                        "anchors": [
                            {
                                "source_id": inputs[0]["id"],
                                "start": start,
                                "end": start + len(address),
                            }
                        ],
                    }
                ],
                status="partial" if original == message else "complete",
            )
        groups = self.client.get(
            self.url, {"identifier_type": "email", "history": "all"}
        )
        url = groups.context["groups"][0]["url"] + "&page=1&list_page=2"
        response = self.client.get(url)
        self.assertContains(response, "<mark>shared@example.test</mark>", count=2)
        self.assertContains(response, "Before &lt;script&gt;")
        self.assertNotContains(response, "Not in the excerpt")
        self.assertContains(response, "Use the west gate.")
        self.assertContains(response, "Partial coverage")
        self.assertContains(response, "Message time")
        self.assertContains(response, "Collected")
        row = next(row for row in response.context["rows"] if row.get("context_link"))
        citation = self.client.get(row["cited_evidence_url"])
        through_finding = citation.context["items"][0]["sources"][0]["url"]
        self.assertContains(
            self.client.get(through_finding), '<mark id="cited-passage"'
        )
        for link in [
            row["url"],
            row["cited_evidence_url"],
            row["sources"][0]["url"],
            row["context_link"][0],
        ]:
            with self.subTest(link=link):
                reader = self.client.get(link)
                self.assertContains(reader, "Back to comparison")
                self.assertEqual(
                    reader.context["citation_back_url"], f"{url}#finding-{row['id']}"
                )
        TextMessageEvidence.objects.filter(pk=message.pk).update(
            body=f"From {address}. New private wording."
        )
        response = self.client.get(url)
        self.assertNotContains(response, "New private wording")
        self.assertNotContains(response, "Use the west gate")
        self.assertContains(response, "Finding unavailable")
        self.assertContains(response, "<mark>shared@example.test</mark>", count=1)
        changed = self.client.get(row["sources"][0]["url"])
        self.assertNotContains(changed, '<mark id="cited-passage"')
        self.assertContains(changed, "without a highlight")
        self.assertNotContains(
            self.client.get(through_finding), '<mark id="cited-passage"'
        )

    def test_supplied_transcripts_stay_bound_to_the_exact_attachment(self):
        owner = self.users["owner"]
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=owner,
            title="Dispatch call",
            sender=self.person,
            recipient=self.person,
            occurred_at=datetime(2026, 11, 12, 16, tzinfo=UTC),
        )
        address = "dispatch@example.test"
        first, second = [
            CallEvidenceAttachment.objects.create(
                case=self.case,
                uploaded_by=owner,
                phone_call=call,
                transcript=f"{address} {wording}",
            )
            for wording in ("Provisional time.", "No confirmation.")
        ]
        for attachment in (first, second):
            inputs = snapshot_sources(
                self.case,
                [{"kind": "phone-call", "id": call.pk, "attachment_id": attachment.pk}],
            )
            key = inputs[0]["id"]
            result = self.publish(
                sources=inputs,
                items=[
                    {
                        "label": "Email",
                        "text": address,
                        "source_ids": [key],
                        "anchors": [
                            {"source_id": key, "start": 0, "end": len(address)}
                        ],
                    }
                ],
            )
            set_finding_mark(owner, self.case.pk, result.run_id, 0, action="mark")
        marks = self.client.get(reverse("core:important:list", args=[self.case.pk]))
        for attachment in (first, second):
            self.assertContains(marks, f"Attachment {str(attachment.pk)[:8]}")
        group = self.client.get(self.url).context["groups"][0]["url"]
        comparison = self.client.get(group)
        self.assertContains(comparison, "Call time", count=2)
        self.assertContains(comparison, "Supplied transcript", count=2)
        self.assertContains(comparison, "No confirmation.")
        self.assertContains(comparison, "Provisional time.")
        url = next(
            row["sources"][0]["url"]
            for row in comparison.context["rows"]
            if str(first.pk) in row["sources"][0]["url"]
        )
        original = self.client.get(url)
        self.assertContains(original, '<mark id="cited-passage"')
        self.assertContains(original, "Back to comparison")
        self.assertNotContains(original, "No confirmation.")
        switched = self.client.get(url.replace(str(first.pk), str(second.pk)))
        self.assertNotContains(switched, '<mark id="cited-passage"')
        self.assertContains(switched, "without a highlight")
        CallEvidenceAttachment.objects.filter(pk=first.pk).update(
            transcript=f"{address} Changed transcript."
        )
        changed = self.client.get(group)
        self.assertNotContains(changed, "Changed transcript.")
        self.assertContains(changed, "Finding unavailable")

    def test_group_collapses_versions_and_discloses_duplicates_and_coverage(
        self,
    ):
        self.match(self.note, parameters={"version": 1})
        latest = self.match(self.note, parameters={"version": 2})
        other = self.text()
        self.match(other, status="partial")
        AnalysisReview.objects.create(
            case=self.case,
            result=latest,
            reviewed_by=self.users["owner"],
            decision="rejected",
            item_index=0,
        )
        response = self.client.get(self.url)
        groups = response.context["groups"]
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["original_count"], 2)
        self.assertTrue(groups[0]["duplicate_checksums"])
        self.assertContains(response, "Includes partial analysis")
        detail = self.client.get(groups[0]["url"])
        self.assertEqual(detail.context["page_obj"].paginator.count, 2)
        self.assertNotContains(detail, "Finding review")
        self.assertContains(detail, "Partial coverage")
        self.assertContains(detail, "1 distinct checksum")

    def test_group_return_uses_only_list_filters_and_clamps_a_shortened_list(self):
        other = self.text()
        for original in (self.note, other):
            inputs = snapshot_sources(self.case, [{"kind": "text", "id": original.pk}])
            self.publish(
                sources=inputs,
                items=[
                    {
                        "label": "Email",
                        "text": f"contact{number}@example.test",
                        "values": {"raw": f"contact{number}@example.test"},
                        "source_ids": [inputs[0]["id"]],
                    }
                    for number in range(29)
                ],
            )
        response = self.client.get(
            self.url, {"page": 12, "kind": "text", "unused": "value"}
        )
        group = response.context["groups"][0]
        self.assertIn("list_page=2", group["url"])
        self.assertNotIn("unused", group["url"])
        detail = self.client.get(group["url"])
        back = detail.context["back_url"]
        self.assertEqual(
            back,
            f"{self.url}?kind=text&page=2#identifier-email-{group['match_digest']}",
        )
        detail = self.client.get(group["url"] + "&list_page=-1")
        self.assertNotIn("page=", detail.context["back_url"])
        self.publish(sources=inputs, items=[], status="empty")
        response = self.client.get(back)
        self.assertEqual(response.context["page_obj"].number, 1)
        self.assertContains(response, "No matching repeated identifiers.")

    def test_changed_source_withholds_identifier_and_corrupt_projection(self):
        self.match(self.note)
        other = self.text()
        latest = self.match(other)
        TextEvidence.objects.filter(pk=other.pk).update(body="Changed")
        response = self.client.get(self.url)
        self.assertContains(response, "Candidate group unavailable")
        self.assertNotContains(response, "Shared@example.test")
        detail = self.client.get(response.context["groups"][0]["url"])
        self.assertEqual(sum(row["unavailable"] for row in detail.context["rows"]), 1)
        AnalysisFindingSource.objects.filter(finding__result=latest).update(
            evidence_id=self.note.pk
        )
        self.assertEqual(
            self.client.get(self.url).context["page_obj"].paginator.count, 0
        )

    def test_case_isolation_and_no_matches_coverage_message(self):
        response = self.client.get(self.url)
        self.assertContains(response, "No matching repeated identifiers.")
        self.login("outsider")
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.login("owner")
        self.assertEqual(
            self.client.get(
                self.url, {"key": "invalid", "identifier": "email"}
            ).status_code,
            404,
        )

    def test_latest_empty_run_removes_connection_without_losing_history(self):
        self.match(self.note)
        other = self.text()
        result = self.match(other)
        self.publish(sources=result.run.inputs, items=[], status="empty")
        self.assertEqual(
            self.client.get(self.url).context["page_obj"].paginator.count, 0
        )
        self.assertEqual(
            self.client.get(self.url, {"history": "all"})
            .context["page_obj"]
            .paginator.count,
            1,
        )

    def test_disabled_search_keeps_scoped_groups_and_structural_filters(self):
        self.match(self.note)
        self.match(self.text())
        self.case.external_ai_enabled = False
        self.case.save(update_fields=["external_ai_enabled"])
        response = self.client.get(self.url, {"q": "old", "identifier_type": "email"})
        self.assertNotContains(response, "Find an identifier")
        self.assertContains(response, "Showing identifiers without keyword filtering")
        self.assertContains(response, "Clear search")
        self.assertEqual(len(response.context["groups"]), 1)
        narrowed = self.client.get(self.url, {"q": "old", "identifier_type": "phone"})
        self.assertEqual(len(narrowed.context["groups"]), 0)

    def test_identifier_filter_searches_actual_values_and_preserves_group_scope(self):
        from unittest.mock import patch

        from core.case_search.discovery import Discovery
        from core.models import AnalysisFinding

        def search_results(case, actor, query, **kwargs):
            found = Discovery()
            if query == "shared":
                found.findings.update(
                    {
                        str(pk): query
                        for pk in AnalysisFinding.objects.filter(case=case).values_list(
                            "id", flat=True
                        )
                    }
                )
            return found

        from core.case_search.tests.fixtures import CONFIG

        self.enterContext(self.settings(PANDECT_CLOUDFLARE_SEARCH=CONFIG))
        self.case.external_ai_enabled = True
        self.case.save(update_fields=["external_ai_enabled"])
        self.enterContext(
            patch("core.analysis.connections.discover", side_effect=search_results)
        )
        self.match(self.note)
        self.match(self.text())
        response = self.client.get(
            self.url, {"identifier_type": "email", "q": "shared"}
        )
        self.assertContains(response, "Find an identifier")
        self.assertNotContains(response, 'name="method"')
        group = response.context["groups"][0]
        detail = self.client.get(group["url"])
        self.assertEqual(detail.context["page_obj"].paginator.count, 2)
        self.assertContains(detail, "Back to repeated identifiers")
        empty = self.client.get(self.url, {"identifier_type": "phone", "q": "shared"})
        self.assertContains(empty, "No matching repeated identifiers.")
        self.assertNotContains(empty, "Check identifiers in text")
        self.login("editor")
        self.assertContains(
            self.client.get(self.url, {"q": "invalid"}), "Check identifiers in text"
        )
