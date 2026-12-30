"""Full graph counts, exact identities and bounded drill-downs."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import UUID, uuid4

from django.core.files.base import ContentFile
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from core.analysis.catalogue import project_result
from core.analysis.source_selection import snapshot_source_references
from core.models import AnalysisResult, AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from core.usage_budget import reserve
from document.models import DocumentEvidence
from geo.models import (
    LocationEvidence,
    PointOfInterest,
    VehicleLocationEvidence,
    VehicleLocationGpsLink,
)
from geo.tests.testing import csv_content, parse_csv, publish_locations
from image.models import ImageEvidence
from image.tests.testing import jpeg_bytes
from people.models import Person
from phone.instagram_parser import PARSER_VERSION
from phone.models import (
    CommunicationContext,
    ConversationMessageGroup,
    ConversationMessageMembership,
    InstagramSource,
    InstagramThread,
    TextMessageEvidence,
)
from text.analysis.written_communication import assign_writing
from vehicle.models import Vehicle


class GroupFixture(EvidenceViewTestMixin):
    def setUp(self):
        super().setUp()
        self.users["viewer"].timezone = "America/Toronto"
        self.users["viewer"].save(update_fields=["timezone"])
        self.login("viewer")
        self.url_graph = reverse("core:analysis:graph", args=[self.case.pk])
        self.other = Person.objects.create(case=self.case, first_name="Blair")
        self.base = datetime(2026, 1, 1, 5, tzinfo=UTC)

    def graph(self, section="conversations", **params):
        response = self.client.get(
            self.url_graph, {"view": "groups", "section": section} | params
        )
        self.assertEqual(response.status_code, 200)
        return response

    def cite(self, kind, *items, repeat=1):
        inputs = snapshot_source_references(
            self.case, [{"kind": kind, "id": item.pk} for item in items]
        )
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.case.owner,
            operation="entities",
            method_version="1",
            inputs=inputs,
            status="complete",
        )
        findings = [
            {"label": f"Reference {n}", "source_ids": [source["id"]]}
            for source in inputs
            for n in range(repeat)
        ]
        result = AnalysisResult.objects.create(
            case=self.case, run=run, data={"items": findings}
        )
        project_result(result)
        return result

    def message(self, **kwargs):
        return TextMessageEvidence.objects.create(
            **(
                {
                    "case": self.case,
                    "uploaded_by": self.case.owner,
                    "title": "Gate update",
                    "sender": self.person,
                    "recipient": self.other,
                    "body": "Gate 3",
                    "occurred_at": self.base,
                }
                | kwargs
            )
        )

    def export(self, title="Thread"):
        return DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title=title,
            file=ContentFile(b"Synthetic export", name="messages.csv"),
        )

    def context(self, message, doc, **values):
        return CommunicationContext.objects.create(
            **(
                {
                    "case": self.case,
                    "message": message,
                    "source_document": doc,
                    "source_sha256": doc.sha256,
                    "source_row": 1,
                    "source_start": 0,
                    "source_end": 1,
                    "parser_version": "test",
                    "timezone": "UTC",
                    "raw_sender": "Sender",
                    "native_message_id": "123",
                }
                | values
            )
        )


class GraphGroupTests(GroupFixture, TestCase):
    def test_six_month_conversation_deep_citation_and_midnight(self):
        messages = []
        for index in range(1240):
            start = self.base + timedelta(days=index // 7, minutes=index % 7)
            item = TextMessageEvidence(
                case=self.case,
                uploaded_by=self.case.owner,
                title=f"Dispatch {index}",
                body=f"Transcript {index}",
                sender=self.person,
                recipient=self.other,
                occurred_at=start,
            )
            item._prepare_original()
            messages.append(item)
        TextMessageEvidence.objects.bulk_create(messages)
        self.cite("text-message", *messages[:7], messages[-1])
        with (
            patch("core.analysis.gateway.GatewayClient.request") as remote,
            CaptureQueriesContext(connection) as queries,
        ):
            index = self.graph()
        remote.assert_not_called()
        self.assertLess(len(queries), 65)
        [group] = index.context["groups"]
        self.assertEqual((group.total, group.cited), (1240, 8))
        with CaptureQueriesContext(connection) as calendar_queries:
            first = self.graph(group=group.key)
        self.assertTrue(
            any(
                "GROUP BY" in query["sql"] and "LIMIT 25" in query["sql"]
                for query in calendar_queries
            )
        )
        self.assertEqual(len(first.context["days"]), 25)
        self.assertEqual(first.context["days"].paginator.count, 178)
        self.assertEqual(first.context["days"][0]["cited"], 7)
        last = self.graph(group=group.key, page=8, view="list")
        day = list(last.context["days"])[-1]
        self.assertEqual(day["cited"], 1)
        detail = self.graph(group=group.key, day=day["key"])
        self.assertContains(detail, "Dispatch 1239")
        self.assertEqual(detail.context["date_page"], 8)
        self.assertContains(detail, "page=8")
        self.assertNotContains(detail, "Transcript 1239")
        row = list(detail.context["records"])[-1]
        self.assertIn("page=2", row["citation"])
        self.assertEqual(
            self.client.get(row["citation"]).context["reader"]["source_title"],
            messages[-1].title,
        )
        self.message(occurred_at=self.base - timedelta(seconds=1))
        self.assertEqual(
            self.graph(group=group.key).context["days"][0]["key"], "2025-12-31"
        )

    def test_copy_and_confirmed_matches_keep_each_exact_record_and_export(self):
        a = self.message(id=UUID(int=1), title="First")
        b = self.message(id=UUID(int=2), title="Cited copy")
        self.context(a, self.export("Page one"))
        self.context(b, self.export("Page two"))
        self.context(b, self.export("Additional export"), linked_existing=True)
        confirmed = [self.message(title=f"Manual {i}") for i in range(2)]
        group = ConversationMessageGroup.objects.create(
            case=self.case,
            sender=self.person,
            recipient=self.other,
            anchor=confirmed[0],
        )
        for message in confirmed:
            ConversationMessageMembership.objects.create(
                group=group,
                message=message,
                matched_by=self.case.owner,
                is_anchor_copy=True,
            )
        self.message(title="Similar without proof")
        self.cite("text-message", b, confirmed[1])
        [pair] = self.graph().context["groups"]
        calendar = self.graph(group=pair.key)
        self.assertContains(calendar, "5 originals · 2 cited · 3 grouped messages")
        detail = self.graph(group=pair.key, day="2026-01-01")
        records = {row["id"]: row for row in detail.context["records"]}
        self.assertEqual(records[b.pk]["display"], a.pk)
        self.assertEqual(records[confirmed[1].pk]["display"], confirmed[0].pk)
        self.assertEqual(len(records[b.pk]["exports"]), 2)
        self.assertEqual(records[b.pk]["url"], self.url("detail", b, "text-message"))
        self.assertEqual(
            self.client.get(records[b.pk]["citation"]).context["reader"][
                "source_title"
            ],
            b.title,
        )

    def test_inactive_export_never_contributes_a_group_or_citation(self):
        doc = self.export("Withdrawn export")
        hidden = self.message(title="Withdrawn message")
        visible = self.message(title="Surviving copy")
        self.context(hidden, doc)
        self.context(visible, self.export("Active export"))
        self.cite("text-message", hidden)
        self.assertEqual(self.graph().context["cited_count"], 1)
        DocumentEvidence.objects.filter(pk=doc.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.users["owner"],
        )
        index = self.graph()
        self.assertEqual(index.context["cited_count"], 0)
        [pair] = index.context["groups"]
        self.assertEqual((pair.total, pair.cited), (1, 0))
        day = self.graph(group=pair.key, day="2026-01-01")
        self.assertEqual(day.context["message_count"], 1)
        self.assertContains(day, visible.title)
        self.assertNotContains(day, hidden.title)
        self.assertNotContains(self.client.get(self.url_graph), hidden.title)

    def test_withdrawn_conflict_does_not_split_remaining_eligible_copies(self):
        for i in range(2):
            self.context(self.message(), self.export(f"Export {i}"))
        doc = self.export("Conflicting export")
        self.context(self.message(body="Different wording"), doc)
        [pair] = self.graph().context["groups"]
        self.assertEqual(self.graph(group=pair.key).context["message_count"], 3)
        DocumentEvidence.objects.filter(pk=doc.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.case.owner,
        )
        group = self.graph(group=pair.key)
        self.assertEqual(group.context["message_count"], 1)
        self.assertEqual(group.context["days"][0]["messages"], 1)
        self.assertEqual(group.context["group"].total, 2)

    def test_message_time_respects_supplied_minute_precision(self):
        self.context(self.message(), self.export(), raw_timestamp="2026-01-01T05:00Z")
        [pair] = self.graph().context["groups"]
        day = self.graph(group=pair.key, day="2026-01-01")
        self.assertContains(day, "00:00 EST")
        self.assertNotContains(day, "00:00:00 EST")
        self.context(
            self.message(), self.export(), raw_timestamp="2026-01-01T05:00:00Z"
        )
        day = self.graph(group=pair.key, day="2026-01-01")
        self.assertContains(day, "00:00:00 EST", count=1)

    def test_compact_clock_preserves_precision_and_conflicting_export_zone(self):
        for stamp in ("20260101T0500Z", "20260101T050000Z", "2026-01-01T05Z"):
            self.context(
                self.message(),
                self.export(),
                raw_timestamp=stamp,
                timezone="America/Winnipeg",
            )
        [group] = self.graph().context["groups"]
        day = self.graph(group=group.key, day="2026-01-01")
        self.assertContains(day, ", 00:00 EST", count=1)
        self.assertContains(day, "00:00:00 EST", count=1)
        self.assertContains(day, "Reported hour · 1 Jan 2026, 00 EST", count=1)
        self.assertContains(
            day, "Supplied offset differs from the export timezone.", count=3
        )
        self.assertEqual(
            {row["clock_precision"] for row in day.context["records"]},
            {"Minute", "Second", "Hour"},
        )

    def test_large_session_labels_keep_distinct_export_identities(self):
        doc = self.export()
        prefix = "x" * 131_071
        expected = set()
        for i in (1, 2):
            item = self.message(group_source=doc, recipient=None)
            expected.add(item.pk)
            self.context(
                item,
                doc,
                source_row=i,
                source_context={"raw_fields": {"Chat Session": f"{prefix}{i}"}},
            )
        result = self.graph()
        groups = result.context["groups"]
        self.assertEqual(len({group.key for group in groups}), 2)
        self.assertTrue(all(len(group.title) <= 255 for group in groups))
        self.assertNotContains(result, "x" * 256)
        actual = set()
        for group in groups:
            page = self.graph(group=group.key, day="2026-01-01")
            [record] = page.context["records"]
            actual.add(record["id"])
        self.assertEqual(actual, expected)

    def test_export_group_budget_counts_distinct_utf8_keys_before_encoding(self):
        doc = self.export()
        session = "é" * 256
        for i, thread in enumerate(("東", "東", "西"), 1):
            self.context(
                self.message(group_source=doc, recipient=None),
                doc,
                source_row=i,
                native_thread_id=thread,
                source_context={"raw_fields": {"Chat Session": session}},
            )
        # Each distinct key uses 512 bytes for the session and 3 for its thread.
        limit = "core.analysis.graph_groups.MAX_GROUP_KEY_BYTES"
        with patch(limit, 1030):
            self.assertEqual([g.total for g in self.graph().context["groups"]], [2, 1])
        with (
            patch(limit, 1029),
            patch("core.analysis.graph_groups.json", wraps=json) as encoder,
        ):
            blocked = self.client.get(self.url_graph, {"view": "list"})
        self.assertContains(blocked, "Case totals unavailable", status_code=503)
        self.assertNotContains(blocked, "active original", status_code=503)
        self.assertEqual(encoder.dumps.call_count, 1)

    def test_oversized_retained_session_is_never_hashed_as_a_prefix(self):
        doc = self.export()
        self.context(
            self.message(group_source=doc, recipient=None),
            doc,
            source_context={"raw_fields": {"Chat Session": "x" * 131_073}},
        )
        with patch("core.analysis.graph_groups.uuid5") as identifier:
            blocked = self.client.get(self.url_graph, {"view": "groups"})
        self.assertContains(blocked, "Case totals unavailable", status_code=503)
        identifier.assert_not_called()

    def test_explicit_attributions_count_a_single_original_across_spans(self):
        item = self.text()
        for start, end in [(2, 10), (11, 15)]:
            assign_writing(
                self.case.owner,
                self.case.pk,
                kind="text",
                source_id=item.pk,
                person_id=self.person.pk,
                start=start,
                end=end,
                source_version=item.sha256,
            )
        self.assertFalse(self.graph("unlinked").context["groups"])
        groups = self.graph("people")
        self.assertContains(groups, "Investigator attribution")
        person = next(
            g for g in groups.context["groups"] if g.key == str(self.person.pk)
        )
        self.assertEqual((person.total, person.cited), (1, 0))
        self.cite("text", item)
        person = next(
            g
            for g in self.graph("people").context["groups"]
            if g.key == str(self.person.pk)
        )
        self.assertEqual((person.total, person.cited), (1, 1))

    def test_empty_roster_entries_stay_distinct_and_selectable(self):
        Vehicle.objects.create(case=self.case, model=self.vehicle.model)
        groups = self.graph("vehicles").context["groups"]
        self.assertEqual(len({g.key for g in groups}), 2)
        for group in groups:
            self.assertEqual(group.total, 0)
            self.assertContains(
                self.graph("vehicles", group=group.key), "No active observations"
            )
            self.assertEqual(self.client.get(group.url).status_code, 200)
        self.assertEqual(len(self.graph("people").context["groups"]), 2)

    def test_many_export_references_open_the_messages_own_paged_history(self):
        message = self.message()
        for i in range(26):
            self.context(message, self.export(f"Export {i}"), linked_existing=i > 0)
        [pair] = self.graph().context["groups"]
        day = self.graph(group=pair.key, day="2026-01-01")
        [row] = day.context["records"]
        self.assertEqual(len(row["exports"]), 3)
        first = self.client.get(row["more_exports"])
        self.assertTrue(first.context["info_open"])
        self.assertContains(first, "Retained exports · 26")
        self.assertContains(first, "Next sources")
        last = self.client.get(row["url"], {"source_page": 2})
        self.assertContains(last, "Export 25")

    def test_unknown_and_limited_dates_and_same_name_groups(self):
        self.message(occurred_at=None)
        dated = self.message(occurred_at=datetime(2026, 1, 6, tzinfo=UTC))
        self.context(dated, self.export(), raw_timestamp="2026-01-06")
        for _ in range(2):
            doc = self.export()
            message = self.message(group_source=doc, recipient=None)
            self.context(message, doc)
        index = self.graph()
        groups = list(index.context["groups"])
        self.assertEqual(len({group.key for group in groups}), 3)
        self.assertEqual(sum(g.title == "Thread" for g in groups), 2)
        [pair] = [g for g in groups if g.pair]
        calendar = self.graph(group=pair.key)
        self.assertEqual(
            [row["key"] for row in calendar.context["days"]], ["2026-01-06", "unknown"]
        )
        self.assertContains(
            self.graph(group=pair.key, day="2026-01-06"), "Reported date only"
        )
        self.assertContains(self.graph(group=pair.key, day="unknown"), "Gate update")

    def test_same_export_distinguishes_sessions_and_native_threads(self):
        doc = self.export("Shared export")
        for i, (session, thread) in enumerate(
            [("Cedar", "one"), ("Cedar", "one"), ("Cedar", "two"), ("Pine", "one")], 1
        ):
            message = self.message(
                group_source=doc, recipient=None, title=f"Update {i}"
            )
            self.context(
                message,
                doc,
                source_row=i,
                native_thread_id=thread,
                source_context={"raw_fields": {"Chat Session": session}},
            )
        direct = self.message(title="Direct")
        self.context(direct, doc, source_row=5, native_thread_id="three")
        self.cite("text-message", direct)
        index = self.graph()
        groups = list(index.context["groups"])
        self.assertEqual(len({group.key for group in groups}), 5)
        self.assertEqual(index.context["original_count"], 6)
        self.assertEqual(index.context["cited_count"], 1)
        self.assertEqual(sum(g.cited for g in groups), 2)
        [cedar] = [g for g in groups if g.total == 2]
        self.assertEqual(cedar.title, "Cedar")
        self.assertNotIn("Cedar", cedar.key)
        details = self.graph(group=cedar.key, day="2026-01-01")
        self.assertEqual(
            {row["title"] for row in details.context["records"]},
            {"Update 1", "Update 2"},
        )

    def test_instagram_pair_and_native_threads_overlap_only_in_the_views(self):
        message = self.message()
        doc = self.export()
        thread = InstagramThread.objects.create(
            case=self.case, title="Thread", thread_path="synthetic"
        )
        InstagramSource.objects.create(
            document=doc,
            thread=thread,
            page_number=1,
            path="inbox/thread/message_1.json",
        )
        self.context(message, doc, parser_version=PARSER_VERSION)
        self.cite("text-message", message)
        index = self.graph()
        self.assertEqual(
            (index.context["original_count"], index.context["cited_count"]), (2, 1)
        )
        self.assertEqual(
            [(g.total, g.cited) for g in index.context["groups"]], [(1, 1), (1, 1)]
        )
        detail = self.graph(group=f"instagram:{thread.pk}", day="2026-01-01")
        self.assertContains(detail, "Open conversation")
        self.assertIn(str(thread.pk), detail.context["records"][0]["exports"][0][2])

    def test_vehicle_days_include_nontrip_unknowns_and_exact_import_row(self):
        row = parse_csv(csv_content(), "UTC")[0].raw
        batch = publish_locations(self.vehicle, self.case.owner, "cedar.csv", row)
        imported = batch.observations.get()
        for index in range(61):
            VehicleLocationEvidence.objects.create(
                case=self.case,
                uploaded_by=self.case.owner,
                title=f"Gate {index}",
                vehicle=self.vehicle,
                observed_at=imported.observed_at if index < 60 else None,
                address="Same address",
            )
        self.cite("vehicle-location", imported, repeat=2)
        group = self.graph("vehicles").context["groups"][0]
        self.assertEqual((group.total, group.cited), (62, 1))
        dates = self.graph("vehicles", group=group.key)
        day, unknown = dates.context["days"]
        self.assertEqual(
            (day["total"], day["cited"], unknown["key"]), (61, 1, "unknown")
        )
        self.assertContains(
            self.graph("vehicles", group=group.key, day="unknown"), "Gate 60"
        )
        seen = set()
        for number in range(1, 4):
            detail = self.graph(
                "vehicles", view="list", group=group.key, day=day["key"], page=number
            )
            for original in detail.context["records"]:
                seen.add(original["id"])
                if original["id"] == imported.pk:
                    self.assertIn(
                        f"source_row={imported.source_row}", original["import_url"]
                    )
                    self.assertEqual(
                        self.client.get(original["import_url"]).status_code, 200
                    )
                    self.assertEqual(
                        original["url"],
                        self.url("detail", imported, "vehicle-location"),
                    )
        self.assertEqual(len(seen), 61)

    def test_mitrail_source_is_distinct_from_the_vehicle_import(self):
        row = parse_csv(csv_content(), "UTC")[0].raw
        batch = publish_locations(self.vehicle, self.case.owner, "cedar.csv", row)
        imported = batch.observations.get()
        gps = self.export("Detailed history")
        VehicleLocationGpsLink.objects.create(
            case=self.case,
            observation=imported,
            observation_sha256=imported.sha256,
            document=gps,
            source_row=5,
            latitude="43.66",
            longitude="-79.41",
            timezone="UTC",
        )
        self.assertFalse(self.graph("unlinked").context["groups"])
        params = {"group": str(self.vehicle.pk), "day": "2026-09-16"}
        page = self.graph("vehicles", **params)
        self.assertContains(page, "miTrail CSV row 5")
        self.assertContains(page, "Reported miTrail GPS")
        self.assertEqual(
            page.context["records"][0]["gps_url"], self.url("detail", gps, "document")
        )
        DocumentEvidence.objects.filter(pk=gps.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.case.owner,
        )
        page = self.graph("vehicles", **params)
        self.assertNotContains(page, "miTrail CSV")
        self.assertContains(page, f"Source row {imported.source_row}")

    def test_places_never_merge_on_coordinates_or_person_name(self):
        for _ in range(2):
            LocationEvidence.objects.create(
                case=self.case,
                uploaded_by=self.case.owner,
                title="Reported gate",
                latitude=45,
                longitude=-75,
            )
            PointOfInterest.objects.create(
                person=self.person,
                latitude=45,
                longitude=-75,
                created_by=self.case.owner,
            )
        self.assertEqual(
            len(self.graph("places", group="location").context["records"]), 2
        )
        points = self.graph("places", group="poi")
        self.assertEqual(len(points.context["pois"]), 2)
        self.assertContains(points, "Investigator assertion")
        self.assertContains(self.graph("people"), str(self.person))

    def test_unlinked_images_use_only_eligible_citations_before_paging(self):
        content = jpeg_bytes()
        photos = [
            ImageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.case.owner,
                title=f"Photo {n}",
                file=ContentFile(content, name="gate.jpeg"),
            )
            for n in range(80)
        ]
        result = self.cite("image", *photos[:3])
        [group] = self.graph("unlinked").context["groups"]
        self.assertEqual(group.total, 77)
        last = self.graph("unlinked", group="image", page=4)
        self.assertEqual(len(last.context["records"]), 2)
        self.cite("image", photos[3])
        self.assertEqual(self.graph("unlinked").context["groups"][0].total, 76)
        data = result.data
        data["items"][0]["source_ids"] = [str(uuid4())]
        AnalysisResult.objects.filter(pk=result.pk).update(data=data)
        self.assertEqual(self.graph("unlinked").context["groups"][0].total, 77)

    def test_group_work_is_gated_before_citation_resolution(self):
        params = {"view": "groups"}
        with patch("core.analysis.graph.case_citations") as resolve:
            self.assertEqual(self.client.head(self.url_graph, params).status_code, 200)
            bad = self.client.get(self.url_graph, params | {"section": "other"})
            self.assertEqual(bad.status_code, 404)
            self.assertTrue(
                reserve(
                    "graph-groups-account",
                    self.users["viewer"].pk,
                    amount=36,
                    limit=36,
                    window=timedelta(minutes=1),
                )
            )
            for view in ("groups", "list", "shared"):
                limited = self.client.get(self.url_graph, {"view": view})
                self.assertContains(limited, "Try again", status_code=429)
                self.assertEqual(limited["Retry-After"], "60")
                self.assertNotContains(limited, "active original", status_code=429)
            self.assertEqual(self.client.get(self.url_graph).status_code, 200)
            resolve.assert_not_called()

    def test_timeout_shows_no_partial_totals_and_pauses_expensive_retries(self):
        params = {"view": "groups"}
        with patch("core.evidence_chat.search_budget.monotonic", side_effect=[0, 6]):
            stalled = self.client.get(self.url_graph, params)
        self.assertContains(stalled, "Finding citations", status_code=503)
        self.assertNotContains(stalled, "active original", status_code=503)
        with patch("core.analysis.graph.case_citations") as resolve:
            retry = self.client.get(self.url_graph, {"view": "list"})
            self.assertEqual(retry.status_code, 429)
            resolve.assert_not_called()
        self.assertEqual(self.client.get(self.url_graph).status_code, 200)
        self.login("owner")
        self.graph()

    def test_oversized_finding_set_skips_resolution_and_withholds_counts(self):
        self.cite("text-message", self.message(), repeat=3)
        with (
            patch("core.analysis.graph.MAX_GRAPH_ITEMS", 2),
            patch("core.analysis.graph.resolved_findings") as resolve,
        ):
            response = self.client.get(self.url_graph, {"view": "list"})
        self.assertContains(response, "Finding citations", status_code=503)
        self.assertNotContains(response, "active original", status_code=503)
        resolve.assert_not_called()

    def test_large_roster_never_displays_a_partial_group_list(self):
        with patch("core.analysis.graph_groups.MAX_GRAPH_ITEMS", 1):
            response = self.client.get(
                self.url_graph, {"view": "groups", "section": "people"}
            )
        self.assertContains(response, "Case totals unavailable", status_code=503)
        self.assertNotContains(response, "active original", status_code=503)

    def test_copies_spanning_pages_preserve_group_size_and_citation(self):
        first = self.message(id=UUID(int=1))
        last = self.message(id=UUID(int=26))
        self.context(first, self.export("First export"))
        self.context(last, self.export("Second export"))
        for index in range(2, 26):
            self.message(id=UUID(int=index), title=f"Different record {index}")
        self.cite("text-message", last)
        [pair] = self.graph().context["groups"]
        with patch("core.analysis.graph_groups.MAX_GRAPH_ITEMS", 2):
            page = self.graph(group=pair.key, day="2026-01-01", page=2)
        self.assertEqual(page.context["message_count"], 25)
        self.assertEqual(page.context["day"]["messages"], 25)
        [row] = page.context["records"]
        self.assertEqual((row["id"], row["display"]), (last.pk, first.pk))
        self.assertIn("citation", row)
        self.assertContains(page, "Grouped message · 1 of 2 originals on this page")
        self.context(self.message(), self.export("Third export"))
        with patch("core.analysis.graph_groups.MAX_GRAPH_ITEMS", 2):
            too_many = self.client.get(
                self.url_graph, {"view": "groups", "group": pair.key}
            )
        self.assertContains(too_many, "Case totals unavailable", status_code=503)
        self.assertNotContains(too_many, "active original", status_code=503)

    def test_people_count_both_directions_and_self_once_per_original(self):
        self.cite(
            "text-message",
            self.message(),
            self.message(sender=self.other, recipient=self.person),
            self.message(recipient=self.person),
        )
        people = {
            row.key: (row.total, row.cited)
            for row in self.graph("people").context["groups"]
        }
        self.assertEqual(people[str(self.person.pk)], (3, 3))
        self.assertEqual(people[str(self.other.pk)], (2, 2))

    def test_cross_day_matches_retain_each_original_on_its_own_day(self):
        a = self.message()
        b = self.message(occurred_at=self.base + timedelta(days=1))
        group = ConversationMessageGroup.objects.create(
            case=self.case, sender=self.person, recipient=self.other, anchor=a
        )
        for message in (a, b):
            ConversationMessageMembership.objects.create(
                group=group, message=message, matched_by=self.case.owner
            )
        [pair] = self.graph().context["groups"]
        calendar = self.graph(group=pair.key)
        self.assertEqual(calendar.context["message_count"], 1)
        self.assertEqual([day["messages"] for day in calendar.context["days"]], [1, 1])
        details = self.graph(group=pair.key, day="2026-01-02")
        [original] = details.context["records"]
        self.assertEqual((original["id"], original["display"]), (b.pk, a.pk))
        self.assertContains(details, "Grouped message · 1 of 2 originals on this page")

    def test_access_and_manipulated_paths(self):
        self.message()
        for params in (
            {"section": "vehicles", "group": str(uuid4())},
            {"group": "wrong"},
            {"section": "foreign"},
        ):
            self.assertEqual(
                self.client.get(self.url_graph, {"view": "list"} | params).status_code,
                404,
            )
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        self.assertEqual(
            self.client.get(self.url_graph, {"view": "groups"}).status_code, 404
        )
