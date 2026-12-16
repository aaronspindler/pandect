import json
from datetime import timedelta
from threading import Event
from time import monotonic
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request
from uuid import uuid4

from django.contrib.messages import get_messages
from django.db import connection, transaction
from django.http import Http404
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from core.analysis.catalogue import project_result, raw_finding_item
from core.analysis.catalogue_policy_v1 import materialize_catalogue_visibility
from core.analysis.errors import AnalysisError
from core.analysis.projection import finding_values
from core.analysis.source_selection import snapshot_sources
from core.case_search import cloudflare, hosted, lifecycle, material
from core.case_search.discovery import discover
from core.case_search.indexing import (
    delete_case_search,
    prepare_case_search,
    result_published,
)
from core.case_search.tests.fixtures import CONFIG, indexed, search_chunk
from core.models import (
    AnalysisFinding,
    AnalysisFindingSource,
    AnalysisResult,
    AnalysisRun,
    ExtractedPassage,
    HostedSearchIndex,
    HostedSearchItem,
    HostedSearchRecheck,
    HostedSearchSource,
    UsageBudget,
)
from core.tests.testing import EvidenceViewTestMixin
from geo.models import PointOfInterest, VehicleLocationEvidence
from people.models import Person
from phone.models import TextMessageEvidence
from socialmedia.models import SocialAccount
from text.models import TextEvidence


class SearchTransportTests(SimpleTestCase):
    @patch.object(cloudflare, "build_opener")
    def test_exact_item_get_distinguishes_missing_result_from_absence(self, builder):
        request = Request("https://example.invalid/items/synthetic")
        opener = builder.return_value
        response = opener.open.return_value.__enter__.return_value
        response.read.return_value = b'{"success": true, "result": null}'

        with self.assertRaisesMessage(
            cloudflare.HostedSearchError, "search_response_invalid"
        ):
            cloudflare.exchange(request, True, False)

        opener.open.side_effect = HTTPError(
            request.full_url, 404, "Item not found", None, None
        )
        self.assertEqual(cloudflare.exchange(request, True, False), (None, 0))

    def test_stalled_headers_and_body_cannot_hold_the_page_open(self):
        for phase in ("headers", "body"):
            with self.subTest(phase=phase):
                self.assert_stalled_exchange_times_out(phase)

    def assert_stalled_exchange_times_out(self, phase):
        with patch.object(cloudflare, "build_opener") as builder:
            entered, release, closed = Event(), Event(), Event()
            builder.return_value.open.return_value = response = MagicMock()
            body = response.__enter__.return_value

            def wait(*args, **kwargs):
                entered.set()
                release.wait(3)
                return response if phase == "headers" else b'{"success": true}'

            if phase == "headers":
                builder.return_value.open.side_effect = wait
            else:
                body.read1.side_effect = wait
            response.__exit__.side_effect = lambda *_: closed.set()

            try:
                with self.assertRaisesMessage(
                    cloudflare.HostedSearchError, "search_deadline"
                ):
                    cloudflare.exchange(
                        Request("https://example.invalid"),
                        False,
                        False,
                        deadline=monotonic() + 0.25,
                    )
                self.assertTrue(entered.is_set())
                self.assertFalse(closed.is_set())
            finally:
                release.set()
                self.assertTrue(closed.wait(3))


@override_settings(PANDECT_CLOUDFLARE_SEARCH=CONFIG)
class HostedCaseSearchTests(EvidenceViewTestMixin, TestCase):
    def test_inventory_compares_the_current_utf8_upload_and_search_filters(self):
        self.setup_item()
        _, text, metadata = material.current_upload(self.case, self.item)
        numeric = {k: float(metadata[k]) for k in ("pub", "from_at", "to_at")}
        row = {"file_size": len(text.encode()), "metadata": metadata | numeric}
        self.assertTrue(material.matches_passage(self.case, self.item, row))
        for changed in (
            row | {"file_size": len(text)},  # The fixture includes an accented letter.
            row | {"metadata": row["metadata"] | {"from_at": 1}},
            row | {"metadata": row["metadata"] | {"kind": "different"}},
        ):
            with self.subTest(changed=changed):
                self.assertFalse(
                    material.matches_passage(self.case, self.item, changed)
                )
        with self.assertRaisesMessage(
            cloudflare.HostedSearchError, "search_response_invalid"
        ):
            material.matches_passage(self.case, self.item, row | {"file_size": None})
        self.original.delete()
        self.assertFalse(material.matches_passage(self.case, self.item, row))

    @patch.object(cloudflare, "build_opener")
    def test_inventory_uses_complete_instance_pages(self, builder):
        index = self.toggle()
        opener = builder.return_value
        body = opener.open.return_value.__enter__.return_value.read
        rows = [{"id": "opaque-id", "key": "synthetic.txt"}]
        info = {"page": 2, "per_page": 50, "count": 1, "total_count": 51}
        body.return_value = json.dumps(
            {"success": True, "result": rows, "result_info": info}
        ).encode()
        self.assertEqual(cloudflare.inventory_page(index, 2), (rows, 51))
        url = urlsplit(opener.open.call_args.args[0].full_url)
        self.assertTrue(url.path.endswith(f"/instances/{index.instance}/items"))
        self.assertEqual(
            parse_qs(url.query),
            {
                "page": ["2"],
                "per_page": ["50"],
                "sort_by": ["modified_at"],
            },
        )

        for invalid in (
            None,
            info | {"page": 1},
            info | {"count": 0},
            info | {"per_page": 20},
            info | {"total_count": True},
            info | {"total_count": 52},
        ):
            with self.subTest(info=invalid):
                body.return_value = json.dumps(
                    {"success": True, "result": rows, "result_info": invalid}
                ).encode()
                with self.assertRaisesMessage(
                    cloudflare.HostedSearchError, "search_response_invalid"
                ):
                    cloudflare.inventory_page(index, 2)

    def test_person_note_edit_only_updates_the_entity_record(self):
        self.toggle()
        with patch(
            "core.case_search.index_hooks.entity_label_dependents", return_value=()
        ) as refresh:
            self.person.notes = "New private note"
            self.person.save()
            refresh.assert_not_called()
            self.person.first_name = "New reported name"
            self.person.save()
            refresh.assert_called_once_with(self.person)

    @patch("core.case_search.cloudflare.request")
    def test_date_filter_precedes_provider_rank_limit_and_is_rechecked(self, request):
        self.setup_item()
        day = self.item.event_start
        after, before = day - timedelta(hours=1), day + timedelta(hours=1)
        self.assertEqual(self.item.event_end, day)
        # Fifty-one higher-ranked, out-of-period items would consume the entire page.
        ranked = [
            (
                day - timedelta(days=2),
                search_chunk(uuid4().hex + ".txt", "café"),
            )
            for _ in range(51)
        ] + [(day, self.chunk)]

        def lookup(*args, payload, **kwargs):
            retrieval = payload["ai_search_options"]["retrieval"]
            filters = retrieval["filters"]
            lower = filters.get("to_at", {}).get("$gte", float("-inf"))
            upper = filters.get("from_at", {}).get("$lt", float("inf"))
            self.assertEqual((lower, upper), (after.timestamp(), before.timestamp()))
            eligible = [
                hit for date, hit in ranked if lower <= date.timestamp() < upper
            ]
            return {"chunks": eligible[: retrieval["max_num_results"]]}

        request.side_effect = lookup
        date_scope = {"start": after, "end": before}
        self.assertTrue(
            hosted.search(
                self.case, self.users["viewer"], "café", filters=date_scope, limit=30
            )
        )
        self.original.collected_at = day - timedelta(days=4)
        self.original.save(update_fields=["collected_at"])
        self.assertEqual(
            hosted.search(self.case, self.users["viewer"], "café", filters=date_scope),
            [],
        )

    @patch("core.case_search.cloudflare.exchange")
    def test_privacy_drift_blocks_query_payload_and_usage_excludes_query_text(
        self, exchange
    ):
        self.setup_item()
        namespace = {"name": self.index.namespace, "public_endpoint_params": None}
        instance = {
            "id": self.index.instance,
            "public_endpoint_params": {"enabled": True},
        }
        exchange.side_effect = [({"result": namespace}, 50), ({"result": instance}, 50)]
        with self.assertRaisesMessage(
            cloudflare.HostedSearchError, "search_instance_private"
        ):
            hosted.search(self.case, self.users["owner"], "synthetic question")
        self.assertEqual(
            [call.args[0].get_method() for call in exchange.call_args_list],
            ["GET", "GET"],
        )
        instance["public_endpoint_params"]["enabled"] = False
        exchange.side_effect = [
            ({"result": namespace}, 50),
            ({"result": instance}, 50),
            ({"result": self.response}, 75),
        ]
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(
                hosted.search(self.case, self.users["owner"], "synthetic question")
            )
        from core.models import GatewayRequest

        usage = GatewayRequest.objects.get(case=self.case, operation="search_query")
        self.assertEqual(usage.response_bytes, 75)
        self.assertGreater(usage.request_bytes, 0)
        self.assertNotIn("synthetic question", str(usage.__dict__))

    def test_reported_accounts_and_poi_keep_exact_case_record_links(self):
        account = SocialAccount.objects.create(
            person=self.person, platform="Example", username="synthetic_handle"
        )
        poi = PointOfInterest.objects.create(
            person=self.person,
            created_by=self.users["owner"],
            latitude=12,
            longitude=34,
        )
        sources = [("social", "person", account.pk), ("record", "poi", poi.pk)]
        with indexed(self.case, sources):
            actor = self.users["viewer"]
            records = discover(self.case, actor, "synthetic_handle", records=True)
            self.assertEqual(records.records["person"], {str(self.person.pk)})
            found = hosted.hits(self.case, actor, "synthetic_handle", records=True)[0][
                0
            ]
            quote = material.corpus.cite(
                self.case,
                found.locator,
                found.text.index(account.username),
                account.username,
            )
            self.assertIn(str(self.person.pk), quote["url"])
            poi_matches = discover(self.case, actor, "Synthetic person", records=True)
            self.assertEqual(poi_matches.records["poi"], {str(poi.pk)})
            self.person.first_name = "Renamed person"
            self.person.save()
            self.assertEqual(hosted.search(self.case, actor, "Synthetic person"), [])
            self.assertTrue(HostedSearchSource.objects.get(source_key=poi.pk).dirty)
            account.username = "new_handle"
            account.save()
            self.assertTrue(HostedSearchSource.objects.get(source_key=account.pk).dirty)
            self.assertIsNone(
                material.corpus.cite(
                    self.case, found.locator, quote["start"], quote["quote"]
                )
            )

    @patch("core.case_search.cloudflare.request")
    def test_public_namespace_stops_before_provision_or_transfer(self, request):
        index = self.toggle()
        original = self.text()
        lifecycle.prepare_window(
            self.case,
            HostedSearchSource.objects.get(index=index, source_key=original.pk),
        )
        request.return_value = {
            "name": index.namespace,
            "public_endpoint_params": {"enabled": True},
        }
        lifecycle.sync_index.call(str(index.pk), str(index.token))
        index.refresh_from_db()
        self.assertFalse(index.provisioned)
        self.assertEqual(index.error_code, "search_instance_private")
        self.assertEqual(request.call_count, 1)

    @patch("core.case_search.cloudflare.request")
    def test_existing_instance_and_create_conflict_preserve_instance_settings(
        self, request
    ):
        index = self.toggle()
        HostedSearchIndex.objects.filter(pk=index.pk).update(keyword_match_mode="or")
        index.refresh_from_db()
        namespace = {"name": index.namespace}
        existing = {
            "id": index.instance,
            "public_endpoint_params": {"enabled": False},
            "chunk_size": 1024,
            "reranking": True,
        }
        for replies, methods in (
            ([namespace, existing], ["GET", "GET"]),
            ([namespace, None, None, existing], ["GET", "GET", "POST", "GET"]),
        ):
            with self.subTest(methods=methods):
                request.reset_mock()
                request.side_effect = replies
                cloudflare.ensure_instance(index, lambda: None)
                self.assertEqual([c.args[1] for c in request.call_args_list], methods)
                if "POST" in methods:
                    payload = request.call_args_list[2].kwargs["payload"]
                    self.assertEqual(
                        payload["index_method"], {"vector": True, "keyword": False}
                    )
                    self.assertNotIn("retrieval_options", payload)

    @patch("core.case_search.cloudflare.request")
    def test_retired_index_keeps_cleanup_receipt_until_absence_confirmed(self, request):
        index = self.toggle()
        self.toggle(False)
        self.assertTrue(
            delete_case_search(
                self.case,
                self.users["owner"],
                index_id=index.pk,
                revision=self.case.external_ai_revision,
            )
        )
        index.refresh_from_db()
        lifecycle.sync_index.call(str(index.pk), str(index.token))
        request.assert_not_called()
        self.toggle()
        index.refresh_from_db()
        request.side_effect = [None, {"id": index.instance}]
        lifecycle.sync_index.call(str(index.pk), str(index.token))
        index.refresh_from_db()
        self.assertEqual(index.error_code, "search_cleanup_pending")
        request.side_effect = [None, None]
        lifecycle.sync_index.call(str(index.pk), str(index.token))
        self.assertFalse(HostedSearchIndex.objects.filter(pk=index.pk).exists())

    @override_settings(PANDECT_AIRGAP=True)
    @patch.object(cloudflare, "exchange")
    def test_airgap_blocks_all_search_transport_including_cleanup(self, exchange):
        index = HostedSearchIndex(
            case_key=self.case.pk,
            revision=self.case.external_ai_revision,
            account=CONFIG["account"],
            namespace=CONFIG["namespace"],
            retired=True,
        )
        for method in ("GET", "POST", "DELETE"):
            with (
                self.subTest(method=method),
                self.assertRaisesMessage(
                    cloudflare.HostedSearchError, "search_disabled"
                ),
            ):
                cloudflare.request(index, method)
        exchange.assert_not_called()

    def toggle(self, enabled=True, case=None):
        case = case or self.case
        case.external_ai_enabled = enabled
        case.external_ai_revision = uuid4()
        case.external_analysis_approval = (
            {"hosted_search": cloudflare.destination()} if enabled else {}
        )
        with transaction.atomic():
            case.save()
            lifecycle.case_setting_changed(case)
        return HostedSearchIndex.objects.filter(case_key=case.pk, retired=False).first()

    def setup_item(self):
        self.index = self.toggle()
        self.index.provisioned = True
        self.index.save()
        self.original = self.text()
        source = HostedSearchSource.objects.get(
            index=self.index, source_key=self.original.pk
        )
        lifecycle.prepare_window(self.case, source)
        self.item = HostedSearchItem.objects.get(source=source)
        self.item.status = "completed"
        self.item.save()
        self.chunk = search_chunk(self.item.filename, "café")
        self.response = {"chunks": [self.chunk]}

    @patch("core.case_search.cloudflare.request")
    def test_search_reopens_exact_source_span_after_case_access_check(self, request):
        self.setup_item()
        request.return_value = self.response
        for role in ("owner", "editor", "viewer"):
            hits = hosted.search(self.case, self.users[role], "harbour")
            locator, pos = hits[0]
            self.assertEqual(locator["pk"], str(self.original.pk))
            self.assertEqual(
                material.corpus.cite(self.case, locator, pos, "café")["quote"], "café"
            )
        self.assertEqual(request.call_args.args[2], "/search")
        options = request.call_args.kwargs["payload"]["ai_search_options"]
        retrieval = options["retrieval"]
        self.assertEqual(retrieval["retrieval_type"], "vector")
        self.assertEqual(retrieval["match_threshold"], 0.4)
        self.assertNotIn("keyword_match_mode", retrieval)
        self.assertEqual(retrieval["max_num_results"], 16)
        for option in ("cache", "query_rewrite", "reranking"):
            self.assertIs(options[option]["enabled"], False)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        with self.assertRaises(Http404):
            hosted.search(self.case, self.users["viewer"], "harbour")
        self.assertEqual(request.call_count, 3)

    @patch("core.case_search.cloudflare.request")
    def test_strong_vectors_keep_priority_without_a_weak_tail(self, request):
        self.setup_item()
        key = self.item.filename
        request.return_value = {
            "chunks": [
                search_chunk(key, "preserved", vector=0.39, relevance=0.95),
                search_chunk(key, "Original", vector=0.4, relevance=0.8),
                search_chunk(key, "café", vector=0.51, relevance=0.01),
            ]
        }
        hits = hosted.hits(
            self.case, self.users["viewer"], "Which topic did they discuss?"
        )
        self.assertEqual([quote for _, _, quote in hits], ["café", "Original"])
        request.assert_called_once()

    @patch("core.case_search.cloudflare.request")
    def test_wider_comparison_keeps_the_strong_candidate_budget(self, request):
        self.setup_item()
        key = self.item.filename
        request.return_value = {
            "chunks": [
                search_chunk(key, "Unverified A", vector=0.6),
                search_chunk(key, "Unverified B", vector=0.5),
                search_chunk(key, "café", vector=0.45),
            ]
        }
        coverage = {}
        hits = hosted.hits(
            self.case,
            self.users["owner"],
            "Where did they meet?",
            limit=1,
            coverage=coverage,
        )
        options = request.call_args.kwargs["payload"]["ai_search_options"]
        self.assertEqual(options["retrieval"]["max_num_results"], 2)
        self.assertFalse(options["reranking"]["enabled"])
        self.assertEqual(hits, [])
        self.assertTrue(coverage["related_unverified"])

    @patch("core.case_search.cloudflare.request")
    def test_weak_vectors_do_not_expand_non_dialogue_results(self, request):
        self.setup_item()
        request.return_value = {
            "chunks": [
                search_chunk(self.item.filename, "café", vector=0.38, relevance=0.9),
                search_chunk(
                    self.item.filename, "Original", vector=0.35, relevance=0.2
                ),
            ]
        }
        self.assertEqual(
            hosted.hits(self.case, self.users["owner"], "Where did they get coffee?"),
            [],
        )

    @patch("core.case_search.cloudflare.request")
    def test_missing_or_invalid_score_cannot_supply_a_weak_match(self, request):
        self.setup_item()
        args = self.case, self.users["owner"], "Which topic did they discuss?"
        weak = search_chunk(self.item.filename, "Original", vector=0.36, relevance=0.85)
        for details in (
            None,
            [],
            {},
            {"vector_score": float("nan")},
            {"reranking_score": 0.6},
            {"vector_score": True, "reranking_score": 0.1},
            {"vector_score": float("inf"), "reranking_score": 0.7},
            {"vector_score": -0.1, "reranking_score": 0.2},
            {"vector_score": 1.1, "reranking_score": 0.2},
            {"vector_score": "0.9", "reranking_score": 0.2},
        ):
            with self.subTest(details=details):
                bad = self.chunk | {"scoring_details": details}
                request.return_value = {"chunks": [weak, bad]}
                coverage = {}
                self.assertEqual(hosted.hits(*args, coverage=coverage), [])
                self.assertTrue(coverage["related_unverified"])
        # Reranker fields no longer participate in any admission decision.
        for scores in (
            {"vector_score": 0.5},
            {"vector_score": 0.5, "reranking_score": float("nan")},
        ):
            request.return_value = {
                "chunks": [weak, self.chunk | {"scoring_details": scores}]
            }
            self.assertEqual([hit[2] for hit in hosted.hits(*args)], ["café"])
        request.return_value = {"chunks": [None, self.chunk]}
        self.assertEqual(hosted.hits(*args)[0][2], "café")

    @patch("core.case_search.cloudflare.request")
    def test_unverifiable_hits_are_disclosed_beside_verified_results(self, request):
        self.setup_item()
        self.item.remote_id = "stored-id"
        self.item.save()
        mismatch = search_chunk(self.item.filename, "Original")
        mismatch["item"]["id"] = "unexpected-id"
        request.return_value = {"chunks": [mismatch, self.chunk]}
        coverage = {}
        matches = hosted.hits(
            self.case, self.users["viewer"], "harbour", coverage=coverage
        )
        self.assertEqual([word for _, _, word in matches], ["café"])
        self.assertEqual(coverage, {"related_unverified": True})
        self.login("viewer")
        response = self.client.get(
            reverse("core:search:results", args=[self.case.pk]), {"q": "harbour"}
        )
        self.assertContains(response, "Some related passages could not be verified")
        self.assertContains(response, "café")
        self.assertNotContains(response, "unexpected-id")

    @patch("core.case_search.cloudflare.request")
    def test_source_change_mid_verification_rejects_resolved_results(self, request):
        self.setup_item()
        request.return_value = self.response
        read = material.read

        def withdraw_after_read(*args, **kwargs):
            result = read(*args, **kwargs)
            TextEvidence.objects.filter(pk=self.original.pk).update(
                is_archived=True,
                archive_changed_at=timezone.now(),
                archive_changed_by=self.users["owner"],
            )
            return result

        coverage = {}
        with patch.object(material, "read", side_effect=withdraw_after_read):
            self.assertEqual(
                hosted.search(
                    self.case, self.users["owner"], "harbour", coverage=coverage
                ),
                [],
            )
        self.assertTrue(coverage["related_unverified"])

    @patch("core.case_search.cloudflare.request")
    def test_reclassified_finding_receipt_is_withheld_and_removed_on_retry(
        self, request
    ):
        location = VehicleLocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            vehicle=self.vehicle,
            title="Synthetic location",
            address="100 Synthetic Avenue",
        )
        inputs = snapshot_sources(
            self.case, [{"kind": "vehicle-location", "id": location.pk}]
        )
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.users["owner"],
            operation="normalize_addresses",
            method_version="1",
            inputs=inputs,
            status="complete",
        )
        quote = "Normalization is a comparison aid."
        item = {
            "label": "Address derivative",
            "text": quote,
            "source_ids": [inputs[0]["id"]],
        }
        result = AnalysisResult.objects.create(
            case=self.case, run=run, data={"items": [item], "metrics": {}}
        )
        project_result(result)
        self.assertFalse(material.rows(self.case, "finding", "").exists())
        self.assertTrue(
            material.rows(self.case, "report", "").filter(pk=result.pk).exists()
        )

        # Recreate the exact material a receipt could reference before reclassification.
        finding, _ = AnalysisFinding.objects.get_or_create(
            case=self.case,
            result=result,
            item_index=0,
            defaults=finding_values(run.operation, item),
        )
        AnalysisFindingSource.objects.get_or_create(
            case=self.case,
            finding=finding,
            source_id=inputs[0]["id"],
            defaults={
                "kind": "vehicle-location",
                "evidence_id": location.pk,
                "source_sha256": location.sha256,
            },
        )
        stored = AnalysisFinding.objects.annotate(
            canonical_item=raw_finding_item()
        ).get(pk=finding.pk)
        old = material.corpus.material(
            self.case, "finding", "", stored, False, 0, material.WINDOW
        )
        index = self.toggle()
        index.provisioned, index.status = True, "ready"
        index.save(update_fields=["provisioned", "status"])
        source = HostedSearchSource.objects.create(
            index=index, surface="finding", kind="", source_key=finding.pk, dirty=False
        )
        receipt = HostedSearchItem.objects.create(
            source=source,
            version=old.locator["version"],
            start=0,
            length=len(old.text),
            digest=material.corpus.digest(old.text),
            available_at=timezone.now(),
            event_start=run.created_at,
            event_end=run.created_at,
            remote_id="legacy-finding",
            status="completed",
        )
        request.return_value = {"chunks": [search_chunk(receipt.filename, quote)]}
        materialize_catalogue_visibility(AnalysisFinding.objects.filter(pk=finding.pk))
        self.assertEqual(
            discover(self.case, self.users["viewer"], quote, kind="finding").findings,
            {},
        )
        self.assertFalse(material.rows(self.case, "finding", "").exists())
        offset = old.text.index(quote)
        self.assertIsNone(
            material.corpus.read_window(self.case, old.locator, offset, len(quote))
        )
        saved = material.corpus.read_saved_window(
            self.case, old.locator, offset, len(quote)
        )
        self.assertEqual(saved["text"], quote)
        self.assertIn(str(run.pk), saved["url"])
        self.assertIsNone(
            material.corpus.read_saved_window(
                self.other_case, old.locator, offset, len(quote)
            )
        )

        self.assertTrue(prepare_case_search(self.case, self.users["owner"], retry=True))
        index.refresh_from_db()
        lifecycle.advance_passages(index, self.case)
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, "delete")
        request.side_effect = [
            {"id": receipt.remote_id, "key": receipt.filename},
            None,
            None,
        ]
        lifecycle.advance_passages(index, self.case)
        request.assert_any_call(
            index, "DELETE", "/items/legacy-finding", missing_ok=True
        )
        request.assert_called_with(
            index, "GET", "/items/legacy-finding", missing_ok=True
        )
        self.assertFalse(HostedSearchItem.objects.filter(pk=receipt.pk).exists())

    def test_publication_queues_eligible_findings_and_rechecks_existing_sources(self):
        note = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic note",
            body="Review CASE-100 on 2026-01-01.",
        )
        inputs = snapshot_sources(self.case, [{"kind": "text", "id": note.pk}])
        run_fields = {
            "case": self.case,
            "requested_by": self.users["owner"],
            "operation": "entities",
            "method_version": "2",
            "inputs": inputs,
        }
        index = self.toggle()
        result = AnalysisResult.objects.create(
            case=self.case,
            run=AnalysisRun.objects.create(**run_fields, status="complete"),
            data={
                "items": [
                    {"label": label, "text": text, "source_ids": [inputs[0]["id"]]}
                    for label, text in (
                        ("Date candidate", "2026-01-01"),
                        ("Identifier candidate", "CASE-100"),
                    )
                ]
            },
        )
        project_result(result)
        self.assertTrue(result.findings.filter(label="Date candidate").exists())
        result_published(result)
        source = HostedSearchSource.objects.get(index=index, surface="finding")
        self.assertEqual(
            source.source_key, result.findings.get(label="Identifier candidate").pk
        )
        lifecycle.prepare_window(self.case, source)
        item = HostedSearchItem.objects.get(source=source)
        item.status, item.remote_id = "completed", "superseded-finding"
        item.save(update_fields=["status", "remote_id"])

        replacement = AnalysisResult.objects.create(
            case=self.case,
            run=AnalysisRun.objects.create(**run_fields, status="empty"),
            data={"items": []},
        )
        result_published(replacement)
        source.refresh_from_db()
        self.assertTrue(source.dirty)
        self.assertEqual(source.offset, 0)
        lifecycle.prepare_window(self.case, source)
        item.refresh_from_db()
        self.assertEqual(item.status, "delete")

    @patch("core.case_search.cloudflare.request")
    def test_legacy_keyword_setting_cannot_change_vector_search(self, request):
        self.setup_item()
        HostedSearchIndex.objects.filter(pk=self.index.pk).update(
            keyword_match_mode="or"
        )
        request.return_value = self.response
        self.assertTrue(hosted.search(self.case, self.users["viewer"], "harbour notes"))
        options = request.call_args.kwargs["payload"]["ai_search_options"]
        self.assertNotIn("keyword_match_mode", options["retrieval"])
        self.assertEqual(options["retrieval"]["retrieval_type"], "vector")

    @patch("core.case_search.cloudflare.request")
    def test_wrong_case_unverified_text_cutoff_and_archived_receipts(self, request):
        self.setup_item()
        other = self.toggle(case=self.other_case)
        source = HostedSearchSource.objects.create(
            index=other, surface="original", kind="text", source_key=self.original.pk
        )
        foreign = HostedSearchItem.objects.create(
            source=source,
            version=self.item.version,
            start=0,
            length=3,
            digest=self.item.digest,
            available_at=self.item.available_at,
            event_start=self.item.event_start,
            event_end=self.item.event_end,
            status="completed",
        )
        request.return_value = {
            "chunks": [
                search_chunk(foreign.filename, "café"),
                self.chunk | {"text": "fabrication"},
            ]
        }
        self.assertEqual(hosted.search(self.case, self.users["owner"], "file"), [])
        request.return_value = self.response
        self.assertEqual(
            hosted.search(
                self.case,
                self.users["owner"],
                "file",
                through=self.item.available_at - timedelta(seconds=1),
            ),
            [],
        )
        TextEvidence.objects.filter(pk=self.original.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.users["owner"],
        )
        self.assertEqual(hosted.search(self.case, self.users["owner"], "file"), [])

    @patch("core.case_search.cloudflare.request")
    def test_disabling_remote_search_preserves_local_quick_matches(self, request):
        self.setup_item()
        self.case.external_analysis_approval = {}
        self.case.save(update_fields=["external_analysis_approval"])
        request.return_value = self.response
        self.assertEqual(len(hosted.search(self.case, self.users["owner"], "file")), 1)
        request.reset_mock()
        with (
            self.settings(PANDECT_CLOUDFLARE_SEARCH=CONFIG | {"namespace": "changed"}),
            self.assertRaisesMessage(cloudflare.HostedSearchError, "search_preparing"),
        ):
            hosted.search(self.case, self.users["owner"], "file")
        self.index.refresh_from_db()
        self.assertTrue(self.index.retired)
        self.assertTrue(
            HostedSearchIndex.objects.filter(
                case_key=self.case.pk, namespace="changed", retired=False
            ).exists()
        )
        self.toggle(False)
        self.login("viewer")
        url = reverse("core:search:suggestions", args=(self.case.pk,))
        response = self.client.get(url, {"q": "café"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["results"]), 1)
        request.assert_not_called()

    @patch("core.case_search.cloudflare.request")
    def test_quick_match_empty_result_and_local_failure_have_different_statuses(
        self, request
    ):
        from django.db import DatabaseError

        self.setup_item()
        self.login("viewer")
        url = reverse("core:search:suggestions", args=[self.case.pk])
        empty = self.client.get(url, {"q": "unmatched phrase"})
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.json(), {"results": []})
        with patch("core.case_search.exact.iter_hits", side_effect=DatabaseError):
            failed = self.client.get(url, {"q": "file"})
        self.assertEqual(failed.status_code, 503)
        self.assertEqual(failed.json(), {"results": []})
        request.assert_not_called()

    @patch("core.case_search.cloudflare.request")
    def test_revocation_during_search_discards_response(self, request):
        self.setup_item()

        def revoke(*args, **kwargs):
            self.toggle(False)
            return self.response

        request.side_effect = revoke
        with self.assertRaisesMessage(cloudflare.HostedSearchError, "search_disabled"):
            hosted.search(self.case, self.users["editor"], "file")

    @patch("core.case_search.cloudflare.request")
    def test_changed_archived_and_foreign_candidates_cannot_supply_coverage(
        self, request
    ):
        self.setup_item()
        self.login("viewer")
        search = reverse("core:search:results", args=[self.case.pk])
        self.original.title = "Updated heading"
        self.original.save(update_fields=["title"])
        omitted = self.text()
        HostedSearchSource.objects.filter(source_key=omitted.pk).update(dirty=False)
        foreign = TextEvidence.objects.create(
            case=self.other_case,
            uploaded_by=self.users["outsider"],
            title="Other",
            body="Elsewhere",
        )
        HostedSearchSource.objects.create(
            index=self.index,
            surface="original",
            kind="text",
            source_key=foreign.pk,
            unavailable_since_indexing=True,
        )
        request.return_value = {"chunks": [self.chunk] * 3}
        changed = self.client.get(search, {"q": "harbour"})
        self.assertContains(changed, "1 partially indexed or under recheck")
        self.assertContains(changed, "1 omitted")
        self.assertNotContains(changed, "unavailable since indexing")
        TextEvidence.objects.filter(pk=self.original.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.users["owner"],
        )
        archived = self.client.get(search, {"q": "harbour"})
        self.assertNotContains(archived, "partially indexed")
        for response in (changed, archived):
            self.assertEqual(response.context["rows"], [])
            for hidden in (
                self.original.title,
                "café",
                "ranked passage returned",
                "#cited-passage",
            ):
                self.assertNotContains(response, hidden)

    @patch("core.case_search.cloudflare.request")
    def test_processing_coverage_limit_keeps_status_history_and_search(self, request):
        self.setup_item()
        self.login("viewer")
        processing = reverse("core:analysis:processing", args=[self.case.pk])
        with (
            patch("core.usage_budget.reserve", return_value=False),
            CaptureQueriesContext(connection) as queries,
        ):
            for headers in ({}, {"X-Pandect-Live": "1"}):
                with self.subTest(headers=headers):
                    response = self.client.get(
                        processing, {"history": 1}, headers=headers
                    )
                    self.assertContains(response, "Reload this page in a minute")
                    self.assertContains(
                        response, "Cloudflare search indexing is in progress."
                    )
                    self.assertContains(response, 'id="processing-history"')
                    self.assertNotContains(response, "Nudge indexing")
                    self.assertNotContains(response, 'aria-label="Passage counts"')
                    self.assertNotContains(response, "in scope for indexing")
                    status = response.context["search_index"]
                    self.assertTrue(status["coverage_incomplete"])
                    self.assertIsNone(status.get("passages"))
                    self.assertIsNone(status.get("documents"))
        self.assertFalse(
            any(HostedSearchItem._meta.db_table in q["sql"] for q in queries)
        )
        restored = self.client.get(processing)
        self.assertContains(restored, "in scope for indexing")
        self.assertEqual(restored.context["search_index"]["passages"], 1)
        self.assertEqual(
            dict(UsageBudget.objects.values_list("scope", "subject")),
            {
                "processing-coverage-account": str(self.users["viewer"].pk),
                "processing-coverage-case": str(self.case.pk),
                "processing-coverage-installation": "all",
            },
        )
        request.assert_not_called()
        request.return_value = self.response
        result = self.client.get(
            reverse("core:search:results", args=[self.case.pk]), {"q": "harbour"}
        )
        self.assertContains(result, "1 ranked passage returned.")
        self.assertContains(result, "Check indexing status")

    def test_processing_keeps_saved_status_when_search_configuration_changes(self):
        self.setup_item()
        HostedSearchRecheck.objects.create(
            index=self.index, page=None, rechecked_at=timezone.now()
        )
        self.login("editor")
        processing = reverse("core:analysis:processing", args=[self.case.pk])
        for config in ({}, CONFIG | {"namespace": "changed"}):
            with (
                self.subTest(configured=bool(config)),
                self.settings(PANDECT_CLOUDFLARE_SEARCH=config),
                CaptureQueriesContext(connection) as queries,
            ):
                response = self.client.get(processing)
                self.assertContains(response, "Saved indexing status")
                self.assertContains(response, "Last full recheck completed")
                self.assertContains(response, "check the Cloudflare search")
                self.assertNotContains(response, "Nudge indexing")
                self.assertNotContains(response, "Recheck and resync index")
                self.assertNotContains(response, 'aria-label="Passage counts"')
            self.assertFalse(
                any(HostedSearchItem._meta.db_table in q["sql"] for q in queries)
            )
        self.assertFalse(UsageBudget.objects.exists())
        self.assertContains(self.client.get(processing), "Recheck and resync index")

    def test_noop_retry_reads_only_index_state(self):
        self.setup_item()
        self.login("editor")
        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(
                reverse("core:search:retry", args=[self.case.pk])
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            [str(message) for message in get_messages(response.wsgi_request)],
            ["Cloudflare search indexing is in progress."],
        )
        self.assertFalse(
            any(HostedSearchItem._meta.db_table in q["sql"] for q in queries)
        )
        self.assertFalse(UsageBudget.objects.exists())

    @patch("core.case_search.indexing.source_coverage", wraps=material.source_coverage)
    @patch("core.case_search.cloudflare.request")
    def test_coverage_requires_a_successful_search(self, request, coverage):
        self.setup_item()
        self.login("viewer")
        search = reverse("core:search:results", args=[self.case.pk])
        for params, status in (
            ({}, 200),
            ({"q": ""}, 200),
            ({"q": "   "}, 200),
            ({"type": "text"}, 200),
            ({"q": "harbour", "type": "invalid"}, 400),
        ):
            with self.subTest(params=params):
                self.assertEqual(self.client.get(search, params).status_code, status)
        with patch(
            "core.case_search.hosted.reserve_interactive_search",
            side_effect=cloudflare.HostedSearchError("search_view_budget"),
        ):
            limited = self.client.get(search, {"q": "harbour"})
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited["Retry-After"], "60")
        request.assert_not_called()
        coverage.assert_not_called()

        self.text()
        request.return_value = {"chunks": []}
        response = self.client.get(search, {"q": "harbour", "type": "text"})
        self.assertEqual(response.context["rows"], [])
        self.assertContains(response, "pending")
        self.assertContains(response, "Check indexing status")
        request.assert_called_once()
        coverage.assert_called_once()

    @patch("core.case_search.cloudflare.request")
    def test_coverage_timeout_does_not_hide_hits_or_claim_no_match(self, request):
        self.setup_item()
        self.login("viewer")
        search = reverse("core:search:results", args=[self.case.pk])
        with patch(
            "core.case_search.indexing.source_coverage",
            side_effect=AnalysisError("search_coverage_timeout"),
        ):
            request.return_value = self.response
            partial = self.client.get(search, {"q": "harbour"})
            self.assertContains(partial, "1 ranked passage returned.")
            self.assertContains(partial, "The case coverage check did not finish.")
            request.return_value = {"chunks": []}
            empty = self.client.get(search, {"q": "harbour"})
            self.assertNotContains(empty, "No verified")
            self.assertContains(empty, "Check indexing status")
            progress = self.client.get(
                reverse("core:analysis:processing", args=[self.case.pk])
            )
            self.assertContains(progress, "Reload this page to try again.")
            self.assertContains(progress, 'aria-label="Passage counts"')

    @patch("core.case_search.cloudflare.request")
    def test_withdrawal_during_coverage_discards_hits_and_counts(self, request):
        self.setup_item()
        request.return_value = self.response
        self.login("viewer")
        search = reverse("core:search:results", args=[self.case.pk])

        def withdraw(case, index):
            counts = material.source_coverage(case, index)
            self.toggle(False)
            return counts

        with patch("core.case_search.indexing.source_coverage", side_effect=withdraw):
            response = self.client.get(search, {"q": "harbour"})
        self.assertContains(response, "External services are off")
        for hidden in ("café", "#cited-passage", "pending", "Check indexing status"):
            self.assertNotContains(response, hidden)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        self.assertEqual(self.client.get(search, {"q": "harbour"}).status_code, 404)
        self.assertEqual(request.call_count, 1)

    @patch("core.case_search.cloudflare.request")
    def test_disable_reenable_and_whole_case_deletion_keep_cleanup_destination(
        self, request
    ):
        request.return_value = None
        old = self.toggle()
        original_token = str(old.token)
        self.toggle(False)
        current = self.toggle()
        self.assertEqual(current.instance, old.instance)
        self.assertEqual(
            lifecycle.sync_index.call(str(old.pk), original_token), "superseded"
        )
        request.assert_not_called()
        self.assertTrue(
            HostedSearchIndex.objects.filter(pk=current.pk, retired=False).exists()
        )
        self.case.delete()
        current.refresh_from_db()
        self.assertTrue(current.retired)
        lifecycle.sync_index.call(str(current.pk), str(current.token))
        self.assertEqual([c.args[1] for c in request.call_args_list], ["DELETE", "GET"])
        self.assertFalse(HostedSearchIndex.objects.filter(pk=current.pk).exists())

    @patch("core.case_search.cloudflare.request")
    def test_provision_backfill_publish_and_retry_are_idempotent(self, request):
        original = self.text()
        index = self.toggle()
        receipts = {}
        filters = {}

        def send(current, method, path="", **kwargs):
            self.assertEqual(current.pk, index.pk)
            if kwargs.get("namespace"):
                return {"name": index.namespace}
            if method == "GET" and not path:
                return None
            if kwargs.get("collection"):
                payload = kwargs["payload"]
                self.assertEqual(payload["id"], index.instance)
                self.assertNotIn("source", payload)
                self.assertNotIn("type", payload)
                self.assertEqual(payload["public_endpoint_params"], {"enabled": False})
                self.assertEqual(
                    payload["embedding_model"], "@cf/qwen/qwen3-embedding-0.6b"
                )
                self.assertEqual(
                    payload["index_method"], {"vector": True, "keyword": False}
                )
                self.assertEqual(
                    payload["indexing_options"],
                    {
                        "file_summary": False,
                        "use_ocr": False,
                    },
                )
                self.assertIs(payload["chunk"], True)
                self.assertEqual(
                    (payload["chunk_size"], payload["chunk_overlap"]), (256, 10)
                )
                self.assertNotIn("fusion_method", payload)
                self.assertNotIn("retrieval_options", payload)
                self.assertEqual(
                    (payload["score_threshold"], payload["max_num_results"]), (0.4, 10)
                )
                for option in ("cache", "rewrite_query", "reranking"):
                    self.assertIs(payload[option], False)
                return {
                    "id": current.instance,
                    "public_endpoint_params": {"enabled": False},
                }
            if path.startswith("/items?source=builtin&key="):
                return []
            if path == "/items":
                key, text, metadata = kwargs["file"]
                self.assertLessEqual(
                    float(metadata["from_at"]), float(metadata["to_at"])
                )
                receipts[key] = text
                filters[key] = metadata
                return {
                    "key": key,
                    "id": key[:-4],
                    "status": "completed",
                    "chunks_count": 1,
                }
            if kwargs.get("include_result_info"):
                rows = [
                    {
                        "id": key[:-4],
                        "key": key,
                        "status": "completed",
                        "chunks_count": 1,
                        "source_id": "builtin",
                        "metadata": filters[key],
                        "file_size": len(receipts[key].encode()),
                    }
                    for key in receipts
                ]
                return {
                    "result": rows,
                    "result_info": {
                        "page": 1,
                        "count": len(rows),
                        "total_count": len(rows),
                    },
                }
            self.fail((method, path))

        lifecycle.changed(self.case.pk, "original", "text", [original.pk])
        lifecycle.prepare_window(
            self.case,
            HostedSearchSource.objects.get(index=index, source_key=original.pk),
        )
        request.side_effect = cloudflare.HostedSearchError("search_unavailable")
        for _ in range(4):
            lifecycle.sync_index.call(str(index.pk), str(index.token))
            index.refresh_from_db()
        self.assertEqual(index.status, "failed")
        self.assertTrue(prepare_case_search(self.case, self.users["owner"], retry=True))
        request.side_effect = send
        for _ in range(100):
            index.refresh_from_db()
            if index.status == "ready":
                break
            self.assertEqual(index.status, "queued")
            lifecycle.sync_index.call(str(index.pk), str(index.token))
        self.assertEqual(index.status, "ready")
        item = HostedSearchItem.objects.get(source__source_key=original.pk)
        self.assertIn(original.body, receipts[item.filename])
        self.assertEqual(item.status, "completed")
        lifecycle.changed(self.case.pk, "original", "text", [original.pk])
        src = HostedSearchSource.objects.get(pk=item.source_id)
        lifecycle.prepare_window(self.case, src)
        self.assertEqual(HostedSearchItem.objects.filter(source=src).count(), 1)

    def test_offline_search_routes_keep_local_counts_and_browsing(self):
        self.toggle()
        self.text()
        self.login("viewer")
        for options in ({"PANDECT_AIRGAP": True}, {"PANDECT_CLOUDFLARE_SEARCH": {}}):
            with (
                self.subTest(options=options),
                self.settings(**options),
                patch("core.case_search.views.passages") as lookup,
            ):
                directory = self.client.get(reverse("cases:case_list"))
                self.assertContains(directory, 'id="case-query"')
                self.assertNotContains(directory, "Search evidence across cases")
                single = self.client.get(
                    reverse("core:search:results", args=[self.case.pk]), {"q": "café"}
                )
                self.assertContains(single, 'id="case-search-query"')
                self.assertContains(single, "Browse case evidence")
                self.assertContains(single, "1 occurrence in 1 record.")
                lookup.assert_not_called()

    def test_case_search_validation_links_to_the_query_input(self):
        self.login("viewer")
        response = self.client.get(
            reverse("core:search:results", args=[self.case.pk]), {"q": "x" * 201}
        )
        self.assertContains(response, '<a href="#case-search-query">', status_code=400)
        self.assertContains(response, '<input id="case-search-query"', status_code=400)
        self.assertContains(
            response,
            'aria-describedby="case-search-scope case-query-errors"',
            status_code=400,
        )
        self.assertContains(response, 'id="case-query-errors"', status_code=400)

    @patch("core.case_search.cloudflare.request")
    def test_case_search_describes_ranked_scope_and_links_to_evidence(self, request):
        self.setup_item()
        request.return_value = self.response
        self.login("viewer")
        response = self.client.get(
            reverse("core:search:results", args=[self.case.pk]),
            {"q": "café", "type": "text"},
        )
        self.assertContains(response, "1 ranked passage returned.")
        evidence = reverse("core:evidence:list", args=[self.case.pk])
        self.assertContains(
            response, f'href="{evidence}" data-workspace-link>Browse case evidence'
        )
        passage_url = response.context["rows"][0]["url"]
        self.assertTrue(passage_url.endswith("#cited-passage"))
        reader = self.client.get(passage_url)
        self.assertContains(reader, "Back to case search")
        self.assertEqual(
            reader.context["citation_back_url"],
            reverse(
                "core:search:results",
                args=[self.case.pk],
                query={"q": "café", "type": "text", "local_only": 1},
            ),
        )
        self.assertContains(reader, '<mark id="cited-passage"', count=1)

        self.login("editor")
        reader = self.client.get(passage_url)
        mark = self.client.post(
            reader.context["important_action_url"],
            {
                "action": "mark",
                "reader_return": reader.context["important_reader_return"],
            },
        )
        self.assertEqual(mark["Location"], passage_url)
        marked_reader = self.client.get(mark["Location"])
        notes = self.client.get(marked_reader.context["important_notes_url"])
        self.assertEqual(notes.context["source_url"], passage_url)
        self.assertContains(notes, ">Cancel</a>")

    @patch("core.case_search.cloudflare.request")
    def test_quick_matches_return_to_case_search_after_marking_important(self, request):
        self.setup_item()
        request.return_value = self.response
        self.login("editor")
        response = self.client.get(
            reverse("core:search:suggestions", args=[self.case.pk]), {"q": " café"}
        )
        [match] = response.json()["results"]
        self.assertEqual(set(match), {"title", "label", "url"})
        self.assertTrue(match["url"].endswith("#cited-passage"))
        reader = self.client.get(match["url"])
        mark = self.client.post(
            reader.context["important_action_url"],
            {
                "action": "mark",
                "reader_return": reader.context["important_reader_return"],
            },
        )
        self.assertEqual(mark["Location"], match["url"])
        marked = self.client.get(mark["Location"])
        self.assertEqual(
            marked.context["citation_back_url"],
            reverse(
                "core:search:results",
                args=[self.case.pk],
                query={"q": " café", "local_only": 1},
            ),
        )

    def test_direct_message_reader_returns_to_filtered_case_search(self):
        message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Dispatch message",
            body="The harbour gate was closed.",
            sender=self.person,
            recipient=Person.objects.create(case=self.case, first_name="Recipient"),
        )
        origin = reverse(
            "core:search:results",
            args=[self.case.pk],
            query={"q": "harbour gate", "type": "text-message"},
        )
        self.login("viewer")
        with indexed(self.case, [("original", "text-message", message.pk)]):
            [row] = self.client.get(origin).context["rows"]
        self.assertTrue(row["url"].endswith(f"#message-{message.pk}"))
        reader = self.client.get(row["url"])
        self.assertEqual(reader.context["selected_message"].pk, message.pk)
        self.assertEqual(reader.context["citation_back_url"], origin + "&local_only=1")
        self.assertContains(reader, ">Back to case search</a>")

        citation = urlsplit(row["url"])
        [token] = parse_qs(citation.query)["source_return"]
        self.assertEqual(reader.context["transcript_query"]["source_return"], token)
        page = self.client.get(citation.path, {"page": 1, "source_return": token})
        self.assertEqual(page.context["citation_back_url"], origin + "&local_only=1")
        forged = self.client.get(citation.path, {"source_return": f"{token}x"})
        self.assertNotIn("citation_back_url", forged.context)
        self.assertNotIn("source_return", forged.context["transcript_query"])

    @patch("core.case_search.cloudflare.request")
    def test_cross_case_search_route_removed_even_for_shared_cases(self, request):
        self.setup_item()
        self.toggle(case=self.other_case)
        CaseMembership.objects.create(
            case=self.other_case, user=self.users["viewer"], role="viewer"
        )
        self.login("viewer")
        directory = reverse("cases:case_list")
        self.assertNotContains(
            self.client.get(directory), "Search evidence across cases"
        )
        response = self.client.get(directory + "search-evidence/", {"q": "notes"})
        self.assertEqual(response.status_code, 404)
        request.assert_not_called()

    @patch("core.case_search.cloudflare.exchange")
    def test_both_chat_rankings_and_privacy_checks_share_one_deadline(self, exchange):
        self.setup_item()
        exchange.side_effect = [
            ({"result": {"name": self.index.namespace}}, 50),
            (
                {
                    "result": {
                        "id": self.index.instance,
                        "public_endpoint_params": {"enabled": False},
                    }
                },
                50,
            ),
            ({"result": {"chunks": []}}, 50),
        ] * 2
        before = monotonic()
        hosted.search(self.case, self.users["viewer"], "notes", chat_scope=True)
        self.assertEqual(exchange.call_count, 6)
        deadlines = {call.kwargs["deadline"] for call in exchange.call_args_list}
        self.assertEqual(len(deadlines), 1)
        deadline = deadlines.pop()
        self.assertGreaterEqual(deadline, before + hosted.RETRIEVAL_SECONDS)
        self.assertLessEqual(deadline, monotonic() + hosted.RETRIEVAL_SECONDS)

    @patch("core.case_search.cloudflare.exchange")
    def test_deadline_expires_between_privacy_checks_and_search(self, exchange):
        self.setup_item()

        def privacy_response(req, missing_ok, allow_conflict, *, deadline, on_limit):
            self.assertEqual(req.get_method(), "GET")
            if req.full_url.endswith(self.index.namespace):
                return {"result": {"name": self.index.namespace}}, 50
            clock.return_value = deadline
            return {
                "result": {
                    "id": self.index.instance,
                    "public_endpoint_params": {"enabled": False},
                }
            }, 50

        exchange.side_effect = privacy_response
        with patch.object(cloudflare, "monotonic", return_value=monotonic()) as clock:
            with self.assertRaisesMessage(
                cloudflare.HostedSearchError, "search_deadline"
            ):
                hosted.hits(self.case, self.users["viewer"], "notes")
        self.assertEqual(exchange.call_count, 2)

    def test_deletion_manifest_includes_removal_receipt_and_keeps_work_on_deletion(
        self,
    ):
        from core.evidence.deletion import plan_deletion

        self.setup_item()
        plan = plan_deletion(self.original, "text")
        self.assertIn(
            str(self.item.pk),
            [r["id"] for r in plan.entries if r["action"] == "Queue hosted removal"],
        )
        self.original.delete()
        source = HostedSearchSource.objects.get(pk=self.item.source_id)
        self.assertFalse(source.dirty)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, "delete")

    def test_deleting_an_unindexed_source_does_not_create_search_work(self):
        original = self.text()
        index = self.toggle()
        index.status = "ready"
        index.save(update_fields=["status"])
        original.delete()
        self.assertFalse(HostedSearchSource.objects.filter(index=index).exists())
        index.refresh_from_db()
        self.assertEqual(index.status, "ready")

    def test_only_changes_that_affect_passages_recheck_them(self):
        self.setup_item()
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.users["owner"],
            operation="native_text",
            method_version="1",
            status="complete",
        )
        result = AnalysisResult.objects.create(case=self.case, run=run, data={})
        passage = ExtractedPassage.objects.create(
            case=self.case,
            result=result,
            kind="text",
            evidence_id=self.original.pk,
            evidence_sha256=self.original.sha256,
            text="Synthetic retained passage",
        )
        source = HostedSearchSource.objects.create(
            index=self.index,
            surface="passage",
            source_key=passage.pk,
            dirty=False,
            offset=material.WINDOW,
        )
        self.original.language = "fr"
        self.original.save()
        self.item.source.refresh_from_db()
        self.assertFalse(self.item.source.dirty)
        self.original.source_description = "Updated original metadata"
        self.original.save()
        self.item.source.refresh_from_db()
        self.assertTrue(self.item.source.dirty)
        source.refresh_from_db()
        self.assertFalse(source.dirty)
        self.assertEqual(source.offset, material.WINDOW)

        self.original.title = "Updated title"
        self.original.save(update_fields=["title"])
        source.refresh_from_db()
        self.assertTrue(source.dirty)
        self.assertEqual(source.offset, 0)

    @patch("core.case_search.cloudflare.request")
    def test_partial_index_and_same_destination_revision_rotation(self, request):
        self.setup_item()
        before = self.index.token
        current = self.toggle()
        self.assertEqual(current.pk, self.index.pk)
        self.assertNotEqual(current.token, before)
        request.return_value = self.response
        self.assertTrue(hosted.search(self.case, self.users["owner"], "notes"))
        self.item.status = "poll"
        self.item.save()
        with self.assertRaisesMessage(cloudflare.HostedSearchError, "search_preparing"):
            hosted.search(self.case, self.users["owner"], "notes")
        self.assertEqual(request.call_count, 1)
