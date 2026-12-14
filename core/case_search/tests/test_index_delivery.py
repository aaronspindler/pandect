from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock, get_ident
from unittest.mock import call, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import OperationalError, connection, connections, transaction
from django.db.models.deletion import Collector
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from cases.models import Case
from core.case_search import cloudflare, index_hooks, lifecycle, material
from core.case_search.indexing import (
    nudge_case_search,
    recheck_case_search,
    resume_case_search,
)
from core.case_search.receipt_keys import receipt_signature
from core.case_search.tests.fixtures import CONFIG
from core.evidence.retention import set_evidence_archive
from core.models import (
    GatewayRequest,
    HostedSearchIndex,
    HostedSearchItem,
    HostedSearchRecheck,
    HostedSearchSource,
)
from core.task_delivery import TaskDelivery, TaskStatus, execute_delivery
from document.models import DocumentEvidence
from geo.models import VehicleLocationEvidence
from geo.tests.testing import LOCAL_GEOCODER
from geo.trip_jobs import prepare_addresses, process_trips
from geo.trip_processing import invalidate_vehicle_trips, prepare_case_trips
from text.models import TextEvidence
from vehicle.models import Vehicle


class HostedIndexDeliveryTests(TransactionTestCase):
    def setUp(self):
        config = CONFIG | {"account": uuid4().hex}
        self.enterContext(self.settings(PANDECT_CLOUDFLARE_SEARCH=config))
        self.owner = get_user_model().objects.create_user(
            username="index-delivery-owner", email="index-owner@example.test"
        )
        EmailAddress.objects.create(
            user=self.owner, email=self.owner.email, verified=True, primary=True
        )
        self.case = Case.objects.create(
            owner=self.owner,
            name="Synthetic indexing case",
            external_ai_enabled=True,
            external_analysis_approval={"hosted_search": cloudflare.destination()},
        )
        self.index = HostedSearchIndex.objects.create(
            case_key=self.case.pk,
            revision=self.case.external_ai_revision,
            account=config["account"],
            namespace=config["namespace"],
            provisioned=True,
            phase=len(material.surfaces()),
        )
        self.items = HostedSearchItem.objects.filter(source__index=self.index)

    def create_sources(self, count):
        return [
            TextEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title=f"Synthetic source {number}",
                body=f"Retained evidence text {number}",
            )
            for number in range(count)
        ]

    def deliver(self):
        lifecycle.sync_index.call(str(self.index.pk), str(self.index.token))
        self.index.refresh_from_db()

    def stage_passages(self, count):
        self.create_sources(count)
        for source in HostedSearchSource.objects.filter(index=self.index):
            lifecycle.prepare_window(self.case, source)
        return list(self.items.order_by("id"))

    def archive_indexed_passages(self, count):
        items = self.stage_passages(count)
        for item in items:
            item.status, item.remote_id = "completed", item.pk.hex
            item.save(update_fields=["status", "remote_id"])
            set_evidence_archive(
                self.owner, self.case.pk, "text", item.source.source_key, archived=True
            )
        self.index.refresh_from_db()
        return items

    @staticmethod
    def response(item, status="completed"):
        return {"key": item.filename, "id": item.remote_id, "status": status}

    def publish_trip(self, label):
        vehicle = Vehicle.objects.create(case=self.case, model=label)
        start = timezone.now() - timedelta(hours=1)
        for number in (0, 1):
            VehicleLocationEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                vehicle=vehicle,
                title=f"Synthetic observation {number}",
                address=f"{10 + number} Example Street",
                observed_at=start + timedelta(minutes=number),
            )
        (generation,) = prepare_case_trips(
            self.owner, self.case.pk, vehicle_ids=[vehicle.pk]
        )
        return generation, self.finish_trip_generation(generation)

    def finish_trip_generation(self, generation):
        for _ in range(3):
            if generation.status != "queued":
                break
            process_trips(generation.pk, generation.token)
            generation.refresh_from_db()
        self.assertEqual(generation.status, "complete", generation.error_code)
        return generation.trips.get(kind="trip")

    def complete_passage(self, source_key):
        source = HostedSearchSource.objects.get(index=self.index, source_key=source_key)
        lifecycle.prepare_window(self.case, source)
        item = self.items.get(source=source)
        item.status, item.remote_id = "completed", item.pk.hex
        item.save(update_fields=["status", "remote_id"])
        return item

    def mark_index_ready(self):
        self.index.refresh_from_db()
        self.index.status, self.index.phase = "ready", len(material.surfaces())
        self.index.save(update_fields=["status", "phase"])

    def indexed_document(self):
        self.enterContext(
            self.settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory()))
        )
        doc = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic dispatch",
            file=ContentFile(b"Original dispatch", name="dispatch.txt"),
        )
        receipt = self.complete_passage(doc.pk)
        HostedSearchSource.objects.filter(pk=receipt.source_id).update(
            dirty=True, offset=0
        )
        return doc, receipt

    def test_unrecognized_error_is_redacted_independently_of_display_notices(self):
        from core.case_search.notices import NOTICES

        code = "unreviewed_provider_value"
        with (
            patch.dict(NOTICES, {code: "Unavailable."}),
            patch.object(
                lifecycle, "step", side_effect=cloudflare.HostedSearchError(code)
            ),
            self.assertLogs("core.background.search", "WARNING") as logs,
        ):
            self.deliver()
        output = " ".join(logs.output)
        self.assertNotIn(code, output)
        self.assertIn("error_code=search_failed", output)

    def test_item_failure_wakes_once_and_preserves_delay_on_later_changes(self):
        self.index.status, self.index.error_code = "failed", "search_item_failed"
        self.index.save()
        with transaction.atomic():
            self.create_sources(3)
        self.index.refresh_from_db()
        jobs = TaskDelivery.objects.filter(task_path=lifecycle.sync_index.module_path)
        self.assertEqual(
            jobs.get().args_kwargs["args"], [str(self.index.pk), str(self.index.token)]
        )
        self.assertEqual(
            HostedSearchSource.objects.filter(index=self.index, dirty=True).count(), 3
        )
        lifecycle.enqueue(self.index, run_after=timezone.now() + timedelta(minutes=5))
        token = self.index.token
        self.create_sources(1)
        self.index.refresh_from_db()
        self.assertEqual(self.index.token, token)
        self.assertEqual(jobs.count(), 2)

    def test_collector_batches_receipt_updates_and_preserves_unconfirmed_uploads(self):
        items = self.stage_passages(12)
        kept = items.pop()
        self.items.filter(pk=items[0].pk).update(status="recover")
        HostedSearchSource.objects.filter(index=self.index).update(dirty=True)
        self.mark_index_ready()
        collector = Collector(using="default")
        collector.collect(
            TextEvidence.objects.filter(case=self.case).exclude(
                pk=kept.source.source_key
            )
        )
        with transaction.atomic(), CaptureQueriesContext(connection) as queries:
            index_hooks.delete_with_search_updates(collector)
        self.assertEqual(
            sum(
                "core_hostedsearchindex" in q["sql"] and "SELECT" in q["sql"]
                for q in queries
            ),
            1,
        )
        self.assertEqual(
            self.items.filter(status="delete", source__dirty=False).count(), 11
        )
        self.assertEqual(self.items.get(source__dirty=True).pk, kept.pk)
        self.assertEqual(
            TaskDelivery.objects.filter(
                task_path=lifecycle.sync_index.module_path
            ).count(),
            1,
        )

    def test_accounting_failure_cannot_discard_the_next_index_delivery(self):
        attempt = ("search_index", "complete", 80, 20)
        save = cloudflare.record_usage_batch

        def interrupted_commit(*args):
            save(*args)
            raise OperationalError("Synthetic lost commit acknowledgement")

        with (
            patch("core.celery_tasks.send_task_delivery") as publish,
            patch.object(
                cloudflare, "record_usage_batch", side_effect=interrupted_commit
            ),
            self.assertLogs("pandect.providers", "WARNING"),
            transaction.atomic(),
        ):
            cloudflare.defer_usage(self.case.pk, [attempt])
            lifecycle.enqueue(self.index)
        self.assertCountEqual(
            [call.args[0].task_path for call in publish.call_args_list],
            [lifecycle.sync_index.module_path, lifecycle.retry_usage.module_path],
        )
        retry = TaskDelivery.objects.get(task_path=lifecycle.retry_usage.module_path)
        self.assertTrue(execute_delivery(retry.pk))
        self.assertEqual(GatewayRequest.objects.get(case=self.case).request_bytes, 80)

    @patch.object(cloudflare, "request")
    def test_storage_outage_keeps_receipt_pending_until_recovery(self, request):
        doc, receipt = self.indexed_document()
        with patch.object(doc.file.storage, "exists", side_effect=OSError):
            self.deliver()
        self.assertEqual(self.index.error_code, "search_storage_unavailable")
        self.assertEqual((self.index.status, self.index.failures), ("queued", 1))
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, "completed")
        self.assertTrue(receipt.source.dirty)
        self.deliver()
        self.deliver()
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, "completed")
        self.assertFalse(receipt.source.dirty)
        self.assertEqual((self.index.status, self.index.error_code), ("ready", ""))
        request.assert_not_called()

    @patch.object(cloudflare, "request")
    def test_local_storage_negative_probe_requires_confirmed_absence(self, request):
        doc, receipt = self.indexed_document()
        with patch.object(doc.file.storage, "exists", return_value=False):
            with patch.object(doc.file.storage, "size", side_effect=PermissionError):
                self.deliver()
            self.assertEqual(self.index.error_code, "search_storage_unavailable")
            receipt.refresh_from_db()
            self.assertTrue(receipt.source.dirty)
            self.assertEqual(receipt.status, "completed")
            # The original is present when stat succeeds, even for a negative probe.
            self.deliver()
        receipt.refresh_from_db()
        self.assertFalse(receipt.source.dirty)
        self.assertEqual(receipt.status, "completed")
        request.assert_not_called()

    @patch.object(cloudflare, "request")
    def test_storage_retries_are_bounded_but_confirmed_absence_retires_receipt(
        self, request
    ):
        doc, receipt = self.indexed_document()
        with patch.object(doc.file.storage, "exists", side_effect=OSError):
            for _ in range(len(lifecycle.RETRY_DELAYS) + 1):
                self.deliver()
            with self.assertRaisesMessage(
                cloudflare.HostedSearchError, "search_storage_unavailable"
            ):
                material.current_upload(self.case, receipt)
        self.assertEqual(self.index.status, "failed")
        self.assertEqual(self.index.error_code, "search_storage_unavailable")
        receipt.refresh_from_db()
        self.assertTrue(receipt.source.dirty)
        self.assertEqual(receipt.status, "completed")
        doc.file.storage.delete(doc.file.name)
        lifecycle.prepare_window(self.case, receipt.source)
        receipt.refresh_from_db()
        self.assertFalse(receipt.source.dirty)
        self.assertEqual(receipt.status, "delete")
        request.assert_not_called()

    @staticmethod
    def inventory_row(upload):
        key, text, metadata = upload
        return {
            "id": key[:32],
            "key": key,
            "status": "completed",
            "source_id": "builtin",
            "file_size": len(text.encode()),
            "metadata": metadata,
        }

    @patch.object(cloudflare, "request")
    def test_search_flags_a_missing_original_before_the_next_recheck(self, request):
        doc, receipt = self.indexed_document()
        (text,) = self.create_sources(1)
        visible = self.complete_passage(text.pk)
        self.deliver()
        self.deliver()
        self.assertEqual(self.index.status, "ready")
        self.assertEqual(
            material.source_coverage(self.case, self.index)[0], {"indexed": 2}
        )
        self.client.force_login(self.owner)
        search = reverse("core:search:results", args=[self.case.pk])
        missing = {"item": {"key": receipt.filename}, "text": doc.title}
        request.return_value = {"chunks": [missing, missing]}
        doc.file.storage.delete(doc.file.name)
        with patch.object(
            doc.file.storage, "exists", wraps=doc.file.storage.exists
        ) as exists:
            filtered = self.client.get(search, {"q": "dispatch", "type": "text"})
            self.assertContains(filtered, "No verified passages found")
            exists.assert_not_called()
            response = self.client.get(search, {"q": "dispatch"})
            exists.assert_called_once_with(doc.file.name)
        self.assertContains(response, "Search coverage is incomplete.")
        self.assertContains(response, "An original file is missing.")
        self.assertNotContains(response, "No verified")
        self.assertNotContains(response, doc.title)
        verified = {"item": {"key": visible.filename}, "text": text.body}
        for chunks in ([verified, missing], [missing, verified]):
            request.return_value = {"chunks": chunks}
            response = self.client.get(search, {"q": "dispatch"})
            self.assertContains(response, "1 ranked passage returned.")
            self.assertContains(response, "Search coverage is incomplete.")
        self.assertTrue(self.items.filter(pk=receipt.pk, status="completed").exists())

    @patch.object(cloudflare, "ensure_instance")
    @patch.object(cloudflare, "request")
    def test_search_coverage_survives_removal_and_clears_after_resync(
        self, request, ensure
    ):
        doc, retired = self.indexed_document()
        text, pending = self.create_sources(2)
        visible = self.complete_passage(text.pk)
        self.client.force_login(self.owner)
        search = reverse("core:search:results", args=[self.case.pk])
        progress = reverse("core:analysis:processing", args=[self.case.pk])
        verified = {"item": {"key": visible.filename}, "text": text.body}
        unavailable = {"item": {"key": retired.filename}, "text": doc.title}
        request.return_value = {"chunks": [verified, unavailable]}
        with patch.object(doc.file.storage, "exists", side_effect=OSError):
            response = self.client.get(search, {"q": "dispatch"})
            self.assertContains(response, "1 ranked passage returned.")
            self.assertContains(response, "Search coverage is incomplete.")
            self.assertNotContains(response, doc.title)
            request.return_value = {"chunks": [unavailable, verified]}
            with patch.object(material, "read", wraps=material.read) as read:
                response = self.client.get(search, {"q": "dispatch"})
            read.assert_called_once()
            self.assertNotContains(response, text.body)
            self.assertNotContains(response, "No verified")
            self.assertContains(response, "Search coverage is incomplete.")
            self.deliver()
        self.assertEqual(self.index.error_code, "search_storage_unavailable")
        self.assertContains(self.client.get(progress), "Waiting to retry indexing")
        self.assertTrue(self.items.filter(pk=retired.pk, status="completed").exists())
        doc.file.storage.delete(doc.file.name)
        self.deliver()
        self.deliver()
        self.assertFalse(self.items.filter(pk=retired.pk).exists())
        request.return_value = {"chunks": [verified, unavailable, unavailable]}
        response = self.client.get(search, {"q": "dispatch"})
        self.assertContains(response, "1 ranked passage returned.")
        self.assertNotContains(response, doc.title)
        self.assertNotContains(response, str(pending.pk))
        self.assertContains(
            response, 'href="' + progress + '#case-search-index-progress"'
        )
        self.assertContains(response, "1 pending · 1 unavailable since indexing")
        self.assertLess(
            response.content.index(b"case-search-hit"),
            response.content.index(b"1 pending"),
        )
        request.return_value = {"chunks": []}
        empty = self.client.get(search, {"q": "absent"})
        self.assertEqual(empty.context["notice"], response.context["notice"])
        status = self.client.get(progress).context["search_index"]
        self.assertEqual(
            status["coverage"], {"pending": 1, "indexed": 1, "unavailable": 1}
        )
        self.assertEqual(status["passages"], 1)

        remote = {
            visible.pk.hex: self.inventory_row(
                material.current_upload(self.case, visible)
            )
        }
        request.side_effect = self.inventory_provider(remote, [], [])
        for _ in range(5):
            self.deliver()
            if self.index.status != "queued":
                break
        self.assertEqual(self.index.status, "ready")
        self.assertContains(self.client.get(progress), "1 unavailable since indexing")
        doc.file.storage.save(doc.file.name, ContentFile(b"Original dispatch"))
        self.assertTrue(recheck_case_search(self.case, self.owner, self.index.pk))
        for _ in range(50):
            self.deliver()
            if self.index.status != "queued":
                break
        self.assertEqual(self.index.status, "ready")
        self.assertIsNotNone(
            HostedSearchRecheck.objects.get(index=self.index).rechecked_at
        )
        self.assertEqual(
            self.client.get(progress).context["search_index"]["coverage"],
            {"indexed": 3},
        )
        replacement = self.items.get(source_id=retired.source_id)
        self.assertNotEqual(retired.pk, replacement.pk)
        request.side_effect = None
        request.return_value = {
            "chunks": [{"item": {"key": replacement.filename}, "text": doc.title}]
        }
        recovered = self.client.get(search, {"q": "dispatch"})
        self.assertContains(recovered, "1 ranked passage returned.")
        self.assertNotContains(recovered, "Check indexing status")
        ensure.assert_called_once()

    def orphan_row(self, index=None):
        key = uuid4().hex
        return {
            "id": key,
            "key": f"{key}-{receipt_signature(index or self.index, key)}.txt",
            "source_id": "builtin",
            "status": "completed",
        }

    @patch.object(cloudflare, "ensure_instance")
    @patch.object(cloudflare, "request")
    def test_full_recheck_repairs_missing_and_stale_items_and_confirms_orphan_removal(
        self, request, ensure
    ):
        kept, stale, missing = self.stage_passages(3)
        orphan_row = self.orphan_row()
        orphan = orphan_row["id"]
        remote = {orphan: orphan_row}
        for item in (kept, stale, missing):
            if item == kept:
                # Older local receipts retain their UUID-only filenames.
                item.key_signature = ""
            item.status, item.remote_id = "completed", item.pk.hex
            item.save()
            if item != missing:
                remote[item.pk.hex] = self.inventory_row(
                    material.current_upload(self.case, item)
                )
        remote[stale.pk.hex]["metadata"]["kind"] = "old-kind"
        self.mark_index_ready()
        self.assertTrue(recheck_case_search(self.case, self.owner, self.index.pk))
        self.assertFalse(recheck_case_search(self.case, self.owner, self.index.pk))
        checkpoint = HostedSearchRecheck.objects.get(index=self.index)
        self.assertEqual(checkpoint.page, 0)
        self.assertEqual(self.items.filter(status="completed").count(), 3)
        uploads, deleted = [], []

        request.side_effect = self.inventory_provider(remote, uploads, deleted)
        for _ in range(100):
            self.deliver()
            if self.index.status != "queued":
                break
        self.assertEqual(self.index.status, "ready", self.index.error_code)
        checkpoint.refresh_from_db()
        self.assertIsNone(checkpoint.page)
        self.assertIsNotNone(checkpoint.rechecked_at)
        self.assertCountEqual(uploads, [stale.filename, missing.filename])
        self.assertCountEqual(deleted, ["/items/" + orphan, "/items/" + stale.pk.hex])
        self.assertEqual(set(remote), {kept.pk.hex, stale.pk.hex, missing.pk.hex})
        self.assertTrue(
            self.items.filter(pk=missing.pk, available_at=missing.available_at).exists()
        )
        ensure.assert_called_once()
        self.assertTrue(recheck_case_search(self.case, self.owner, self.index.pk))
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.page, 0)

    def inventory_provider(self, remote, uploads, deleted):
        def provider(current, method, path, **kwargs):
            self.assertEqual(current.pk, self.index.pk)
            if kwargs.get("include_result_info"):
                rows = list(remote.values())
                return {
                    "result": rows,
                    "result_info": {
                        "page": 1,
                        "count": len(rows),
                        "total_count": len(rows),
                    },
                }
            if method == "GET" and "?source=builtin&key=" in path:
                return []
            if method == "GET":
                return remote.get(path.removeprefix("/items/"))
            if method == "DELETE":
                deleted.append(path)
                del remote[path.removeprefix("/items/")]
                return {}
            self.assertEqual((method, path), ("POST", "/items"))
            row = self.inventory_row(kwargs["file"])
            self.assertNotIn(
                row["id"], remote, "Cloudflare rejects an existing upload key."
            )
            uploads.append(row["key"])
            remote[row["id"]] = row
            return row

        return provider

    @patch.object(cloudflare, "inventory_page")
    @patch.object(cloudflare, "request")
    def test_unconfirmed_orphan_removal_cannot_publish_verification(
        self, request, page
    ):
        orphan = self.orphan_row() | {"next_action": "DELETE"}
        checkpoint = HostedSearchRecheck.objects.create(
            index=self.index,
            page=1,
            pending_delete_id=orphan["id"],
            pending_delete_key=orphan["key"],
        )
        request.return_value = orphan
        for _ in range(4):
            self.deliver()
        self.assertEqual(
            (self.index.status, self.index.error_code),
            ("failed", "search_cleanup_pending"),
        )
        page.assert_not_called()
        self.assertTrue(resume_case_search(self.case, self.owner))
        self.index.refresh_from_db()
        request.return_value = None
        page.return_value = ([], 0)
        self.deliver()
        checkpoint.refresh_from_db()
        self.assertEqual(self.index.status, "ready")
        self.assertIsNotNone(checkpoint.rechecked_at)

    @patch.object(cloudflare, "INVENTORY_PAGE_SIZE", 1)
    @patch.object(cloudflare, "inventory_page")
    @patch.object(cloudflare, "request")
    def test_incomplete_early_page_waits_for_canonical_metadata(self, request, page):
        first, second = self.stage_passages(2)
        for item in (first, second):
            item.status, item.remote_id = "completed", item.pk.hex
            item.save()
        checkpoint = HostedSearchRecheck.objects.create(index=self.index, page=1)
        row = self.inventory_row(material.current_upload(self.case, first))
        page.return_value = ([row | {"status": "running"}], 2)
        self.deliver()
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.page, 1)
        self.items.filter(pk=first.pk).update(
            checked_at=timezone.now() - timedelta(minutes=2)
        )
        row["file_size"] += 1
        request.return_value = row
        self.deliver()
        first.refresh_from_db()
        self.assertEqual(first.status, "check")
        page.return_value = ([row], 2)
        self.deliver()
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.page, 1)
        self.assertEqual(checkpoint.pending_delete_id, row["id"])
        self.assertEqual(checkpoint.pending_delete_key, row["key"])
        self.assertIsNone(checkpoint.rechecked_at)

    @patch.object(cloudflare, "INVENTORY_PAGE_SIZE", 1)
    @patch.object(cloudflare, "inventory_page")
    @patch.object(cloudflare, "request")
    def test_duplicate_provider_page_is_incomplete_even_when_totals_match(
        self, request, page
    ):
        first, omitted = self.stage_passages(2)
        for item in (first, omitted):
            item.status, item.remote_id = "completed", item.pk.hex
            item.save()
        checkpoint = HostedSearchRecheck.objects.create(index=self.index, page=1)
        page.return_value = (
            [self.inventory_row(material.current_upload(self.case, first))],
            2,
        )
        request.return_value = self.response(omitted)
        for _ in range(5):
            self.deliver()
        checkpoint.refresh_from_db()
        self.assertEqual(
            (self.index.status, self.index.error_code),
            ("failed", "search_inventory_changed"),
        )
        self.assertEqual(checkpoint.page, 2)
        self.assertIsNone(checkpoint.rechecked_at)
        self.assertTrue(resume_case_search(self.case, self.owner))
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.page, 1)

    @patch.object(cloudflare, "inventory_page")
    @patch.object(cloudflare, "request")
    def test_unmanaged_remote_files_stop_verification_without_deleting(
        self, request, page
    ):
        checkpoint = HostedSearchRecheck.objects.create(index=self.index, page=1)
        other_index = HostedSearchIndex(
            account=self.index.account, namespace=self.index.namespace
        )
        for key, source in (
            ("manual.txt", "builtin"),
            (uuid4().hex + ".txt", "builtin"),
            (self.orphan_row(other_index)["key"], "builtin"),
            (uuid4().hex + ".txt", "r2:external"),
        ):
            with self.subTest(key=key, source=source):
                page.return_value = (
                    [{"key": key, "id": "item", "source_id": source}],
                    1,
                )
                self.deliver()
                self.assertEqual(self.index.error_code, "search_inventory_unmanaged")
        request.assert_not_called()
        checkpoint.refresh_from_db()
        self.assertIsNone(checkpoint.rechecked_at)

    @patch.object(cloudflare, "inventory_page")
    @patch.object(cloudflare, "request")
    def test_legacy_pending_removal_requires_fresh_classification(self, request, page):
        key = uuid4().hex
        checkpoint = HostedSearchRecheck.objects.create(
            index=self.index, page=3, pending_delete_id=key
        )
        self.deliver()
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.page, 1)
        self.assertEqual(checkpoint.pending_delete_id, "")
        page.assert_not_called()

        page.return_value = (
            [{"id": key, "key": key + ".txt", "source_id": "builtin"}],
            1,
        )
        self.deliver()
        self.assertEqual(self.index.error_code, "search_inventory_unmanaged")
        request.assert_not_called()

    @patch.object(cloudflare, "inventory_page")
    @patch.object(cloudflare, "request")
    def test_pending_orphan_removal_requires_same_provider_id_and_key(
        self, request, page
    ):
        orphan = self.orphan_row()
        HostedSearchRecheck.objects.create(
            index=self.index,
            page=1,
            pending_delete_id=orphan["id"],
            pending_delete_key=orphan["key"],
        )
        request.return_value = self.orphan_row() | {"id": orphan["id"]}

        self.deliver()

        self.assertEqual(self.index.error_code, "search_inventory_changed")
        request.assert_called_once_with(
            self.index, "GET", f"/items/{orphan['id']}", missing_ok=True
        )
        page.assert_not_called()

    @patch.object(cloudflare, "INVENTORY_PAGE_SIZE", 2)
    @patch.object(cloudflare, "inventory_page")
    @patch.object(cloudflare, "request")
    def test_terminal_receipts_leave_recheck_failed_after_later_orphan_cleanup(
        self, request, page
    ):
        rejected, pending = self.stage_passages(2)
        rejected.status = "error"
        rejected.save(update_fields=["status"])
        pending.status = "delete"
        pending.delete_failures = len(lifecycle.RETRY_DELAYS) + 1
        pending.save(update_fields=["status", "delete_failures"])
        checkpoint = HostedSearchRecheck.objects.create(index=self.index, page=1)
        orphan = self.orphan_row()
        rows = [
            self.inventory_row(material.current_upload(self.case, rejected))
            | {"status": "error"},
            self.inventory_row(material.current_upload(self.case, pending))
            | {"next_action": "DELETE"},
        ]
        page.side_effect = [(rows, 3), ([orphan], 3), ([], 2)]
        request.side_effect = [orphan, {}, None]

        self.deliver()
        self.deliver()
        self.deliver()

        checkpoint.refresh_from_db()
        self.assertEqual(
            (self.index.status, self.index.error_code),
            ("failed", "search_delete_failed"),
        )
        self.assertEqual(checkpoint.page, 2)
        self.assertEqual(checkpoint.pending_delete_id, "")
        self.assertIsNone(checkpoint.rechecked_at)
        self.assertCountEqual(
            self.items.values_list("status", flat=True), ["error", "delete"]
        )
        path = f"/items/{orphan['id']}"
        self.assertEqual(
            request.call_args_list,
            [
                call(self.index, "GET", path, missing_ok=True),
                call(self.index, "DELETE", path, missing_ok=True),
                call(self.index, "GET", path, missing_ok=True),
            ],
        )

    def test_recheck_request_commits_while_worker_holds_the_index_lock(self):
        entered, release = Event(), Event()
        initial_step = lifecycle.step

        def hold_step(index, **kwargs):
            entered.set()
            if not release.wait(8):
                self.fail("The request did not finish while the worker was busy.")
            return initial_step(index, **kwargs)

        def run_worker():
            try:
                return lifecycle.sync_index.call(
                    str(self.index.pk), str(self.index.token)
                )
            finally:
                connections.close_all()

        with (
            patch.object(lifecycle, "step", side_effect=hold_step),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            worker = pool.submit(run_worker)
            try:
                self.assertTrue(entered.wait(5))
                with transaction.atomic(), connections["default"].cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '2s'")
                    self.assertTrue(
                        recheck_case_search(self.case, self.owner, self.index.pk)
                    )
            finally:
                release.set()
            self.assertEqual(worker.result(timeout=8), "queued")
        self.assertEqual(HostedSearchRecheck.objects.get(index=self.index).page, 1)

    @patch.object(cloudflare, "inventory_page")
    @patch.object(cloudflare, "request")
    def test_stale_after_repair_fails_without_repeated_uploads(self, request, page):
        (item,) = self.stage_passages(1)
        item.status, item.remote_id = "completed", item.pk.hex
        item.save()
        row = self.inventory_row(material.current_upload(self.case, item))
        row["file_size"] += 1
        page.return_value = ([row], 1)
        request.side_effect = [row, {}, None, row, row, row, row, row]
        checkpoint = HostedSearchRecheck.objects.create(index=self.index, page=1)
        for _ in range(7):
            self.deliver()
        self.assertEqual(
            (self.index.status, self.index.error_code),
            ("failed", "search_inventory_changed"),
        )
        self.assertEqual(
            sum(call.args[1] == "POST" for call in request.call_args_list), 1
        )
        checkpoint.refresh_from_db()
        self.assertIsNone(checkpoint.rechecked_at)

    def assert_passage_preserved(self, item, offset):
        self.assertEqual(
            self.items.filter(pk=item.pk)
            .values_list("remote_id", "status", "source__dirty", "source__offset")
            .get(),
            (item.remote_id, "completed", False, offset),
        )

    @patch("core.case_search.cloudflare.request")
    def test_trip_address_progress_preserves_existing_search_passages(self, request):
        with self.settings(**LOCAL_GEOCODER):
            generation, _ = self.publish_trip("Address preparation vehicle")
            (original,) = self.create_sources(1)
            existing = self.complete_passage(original.pk)
            offset = existing.source.offset
            self.mark_index_ready()
            before = (self.index.token, self.index.phase, self.index.status)

            for _ in range(2):
                if generation.geocode_status != "queued":
                    break
                prepare_addresses(generation.pk, generation.token)
                generation.refresh_from_db()

        self.assertEqual(
            generation.geocode_status, "complete", generation.geocode_error_code
        )
        self.assertEqual(generation.geocode_cursor, 2)
        self.index.refresh_from_db()
        self.assertEqual(
            (self.index.token, self.index.phase, self.index.status), before
        )
        self.assert_passage_preserved(existing, offset)
        request.assert_not_called()

    @patch("core.case_search.cloudflare.request")
    def test_trip_replacement_only_refreshes_the_affected_vehicle(self, request):
        with self.settings(PANDECT_GEOCODER_LOCAL=False):
            generation, old_trip = self.publish_trip("First synthetic vehicle")
            _, other_trip = self.publish_trip("Second synthetic vehicle")
            (original,) = self.create_sources(1)
            old = self.complete_passage(old_trip.pk)
            preserved = [
                (item, item.source.offset)
                for item in (
                    self.complete_passage(other_trip.pk),
                    self.complete_passage(original.pk),
                )
            ]
            self.mark_index_ready()

            (replacement,) = invalidate_vehicle_trips(
                self.owner, self.case, [generation.vehicle_id]
            )
            self.index.refresh_from_db()
            for _ in range(3):
                if not self.items.filter(pk=old.pk).exists():
                    break
                self.deliver()
            self.assertFalse(self.items.filter(pk=old.pk).exists())
            request.assert_called_once()
            self.assertEqual(
                request.call_args.args[1:], ("DELETE", f"/items/{old.remote_id}")
            )

            new_trip = self.finish_trip_generation(replacement)

        self.assertNotEqual(new_trip.pk, old_trip.pk)
        self.assertTrue(
            HostedSearchSource.objects.filter(
                index=self.index, source_key=new_trip.pk, surface="trip", dirty=True
            ).exists()
        )
        self.index.refresh_from_db()
        self.assertEqual(self.index.phase, len(material.surfaces()))
        for item, offset in preserved:
            self.assert_passage_preserved(item, offset)
        request.assert_called_once()

    @patch("core.case_search.cloudflare.request")
    def test_nudge_recovers_a_missing_delivery_and_looks_up_its_upload_by_key(
        self, request
    ):
        (pending,) = self.stage_passages(1)
        self.index.phase, self.index.cursor = 2, uuid4()
        self.index.save(update_fields=["phase", "cursor"])
        cursor = self.index.cursor
        token = self.index.token

        self.assertTrue(nudge_case_search(self.case, self.owner, token))
        self.assertFalse(nudge_case_search(self.case, self.owner, token))
        self.index.refresh_from_db()
        self.assertNotEqual(self.index.token, token)
        self.assertEqual((self.index.phase, self.index.cursor), (2, cursor))
        self.assertTrue(self.index.provisioned)
        self.assertEqual(TaskDelivery.objects.ready().count(), 1)
        self.assertEqual(
            lifecycle.sync_index.call(str(self.index.pk), str(token)), "superseded"
        )
        request.assert_not_called()

        remote_id = pending.pk.hex
        request.return_value = [
            {"key": pending.filename, "id": remote_id, "status": "completed"}
        ]
        self.deliver()
        request.assert_called_once()
        self.assertEqual(
            request.call_args.args[1:],
            ("GET", f"/items?source=builtin&key={pending.filename}"),
        )
        pending.refresh_from_db()
        self.assertEqual((pending.status, pending.remote_id), ("completed", remote_id))

    def test_nudge_keeps_scheduled_published_and_recently_claimed_deliveries(self):
        delay_until = timezone.now() + timedelta(minutes=10)
        lifecycle.enqueue(self.index, run_after=delay_until)
        token = self.index.token
        delivery = TaskDelivery.objects.get(
            task_path=lifecycle.sync_index.module_path,
            args_kwargs__args=[str(self.index.pk), str(token)],
        )

        self.assertFalse(nudge_case_search(self.case, self.owner, token))
        delivery.refresh_from_db()
        self.assertEqual(delivery.run_after, delay_until)
        now = timezone.now()
        TaskDelivery.objects.filter(pk=delivery.pk).update(
            run_after=now, published_at=now
        )
        self.assertFalse(nudge_case_search(self.case, self.owner, token))
        TaskDelivery.objects.filter(pk=delivery.pk).update(
            status=TaskStatus.RUNNING, started_at=timezone.now()
        )
        self.assertFalse(nudge_case_search(self.case, self.owner, token))
        self.index.refresh_from_db()
        self.assertEqual(self.index.token, token)
        self.assertEqual(TaskDelivery.objects.count(), 1)

        TaskDelivery.objects.filter(pk=delivery.pk).update(
            started_at=timezone.now() - timedelta(minutes=10)
        )
        self.assertTrue(nudge_case_search(self.case, self.owner, token))
        self.index.refresh_from_db()
        self.assertNotEqual(self.index.token, token)
        self.assertEqual(TaskDelivery.objects.ready().count(), 1)

    def test_nudge_does_not_wait_for_a_running_step_to_release_the_index(self):
        token = self.index.token

        def nudge():
            try:
                return nudge_case_search(self.case, self.owner, token)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
            HostedSearchIndex.objects.select_for_update().get(pk=self.index.pk)
            self.assertFalse(pool.submit(nudge).result(timeout=10))
        self.index.refresh_from_db()
        self.assertEqual(self.index.token, token)

    @patch("core.case_search.cloudflare.request")
    def test_archive_resumes_failed_index_and_removes_receipt_first(self, request):
        archived, pending = self.stage_passages(2)
        archived.status, archived.remote_id = "completed", "archived-item"
        archived.save(update_fields=["status", "remote_id"])
        self.index.status, self.index.error_code = "failed", "search_unavailable"
        self.index.failures = 4
        self.index.save(update_fields=["status", "error_code", "failures"])
        old_token = self.index.token

        set_evidence_archive(
            self.owner, self.case.pk, "text", archived.source.source_key, archived=True
        )
        self.index.refresh_from_db()
        archived.refresh_from_db()
        self.assertNotEqual(self.index.token, old_token)
        self.assertEqual((self.index.status, self.index.failures), ("queued", 0))
        self.assertEqual(archived.status, "delete")
        self.deliver()

        request.assert_called_once()
        self.assertEqual(request.call_args.args[1:], ("DELETE", "/items/archived-item"))
        self.assertFalse(self.items.filter(pk=archived.pk).exists())
        pending.refresh_from_db()
        self.assertEqual(pending.status, "queued")

    @patch("core.case_search.cloudflare.request")
    def test_archive_during_last_upload_retry_has_its_own_cleanup_attempts(
        self, request
    ):
        (archived,) = self.stage_passages(1)
        archived.status, archived.remote_id = "completed", "archived-item"
        archived.save(update_fields=["status", "remote_id"])
        self.index.error_code = "search_unavailable"
        self.index.failures = 3
        lifecycle.enqueue(self.index, run_after=timezone.now() + timedelta(minutes=4))
        pending_token = self.index.token

        set_evidence_archive(
            self.owner, self.case.pk, "text", archived.source.source_key, archived=True
        )
        self.index.refresh_from_db()
        self.assertEqual(self.index.token, pending_token)
        self.assertEqual(self.index.failures, 0)

        request.side_effect = [
            cloudflare.HostedSearchError("search_unavailable"),
            self.response(archived),
            None,
        ]
        self.deliver()
        self.assertEqual((self.index.status, self.index.failures), ("queued", 1))
        self.assertTrue(self.items.filter(pk=archived.pk, status="delete").exists())

        self.deliver()
        self.assertFalse(self.items.filter(pk=archived.pk).exists())
        self.assertEqual(request.call_count, 3)

    @patch("core.case_search.cloudflare.request")
    def test_provider_pending_delete_does_not_block_another_receipt(self, request):
        first, later = self.archive_indexed_passages(2)
        first_path = cloudflare.item_path(first.remote_id)
        later_path = cloudflare.item_path(later.remote_id)
        request.side_effect = [
            cloudflare.HostedSearchError("search_unavailable"),
            self.response(first, "skipped") | {"next_action": "DELETE"},
            None,
        ]
        now = timezone.now()
        with patch("core.case_search.lifecycle.timezone.now", return_value=now):
            self.deliver()
            if self.items.filter(pk=later.pk).exists():
                self.deliver()

        first.refresh_from_db()
        self.assertEqual((first.status, first.remote_id), ("delete", first.pk.hex))
        self.assertEqual(first.delete_failures, 1)
        self.assertEqual(first.delete_retry_at, now + timedelta(seconds=15))
        self.assertFalse(self.items.filter(pk=later.pk).exists())
        self.assertEqual(
            request.call_args_list,
            [
                call(self.index, "DELETE", first_path, missing_ok=True),
                call(self.index, "GET", first_path, missing_ok=True),
                call(self.index, "DELETE", later_path, missing_ok=True),
            ],
        )

    @patch("core.case_search.cloudflare.request")
    def test_delete_timeout_followed_by_exact_absence_removes_receipt(self, request):
        (item,) = self.archive_indexed_passages(1)
        path = cloudflare.item_path(item.remote_id)
        request.side_effect = [cloudflare.HostedSearchError("search_unavailable"), None]

        self.deliver()

        self.assertFalse(self.items.filter(pk=item.pk).exists())
        self.assertEqual(self.index.failures, 0)
        self.assertEqual(
            request.call_args_list,
            [
                call(self.index, "DELETE", path, missing_ok=True),
                call(self.index, "GET", path, missing_ok=True),
            ],
        )

    @patch("core.case_search.cloudflare.request")
    def test_exhausted_delete_preserves_receipt_until_resume(self, request):
        (item,) = self.archive_indexed_passages(1)
        path = cloudflare.item_path(item.remote_id)
        pending = self.response(item, "skipped") | {"next_action": "DELETE"}
        request.side_effect = [
            cloudflare.HostedSearchError("search_unavailable"),
            *([pending] * 4),
        ]

        now = timezone.now()
        with patch("core.case_search.lifecycle.timezone.now") as clock:
            for attempts, delay in enumerate((15, 60, 240, None), start=1):
                clock.return_value = now
                self.deliver()
                item.refresh_from_db()
                self.assertEqual(item.delete_failures, attempts)
                if delay is not None:
                    now += timedelta(seconds=delay)
                    self.assertEqual(item.delete_retry_at, now)

            for _ in range(4):
                if self.index.status == "failed":
                    break
                self.deliver()

        self.assertEqual(
            (self.index.status, self.index.error_code),
            ("failed", "search_delete_failed"),
        )
        self.assertEqual((item.status, item.remote_id), ("delete", item.pk.hex))
        self.assertEqual(
            request.call_args_list,
            [call(self.index, "DELETE", path, missing_ok=True)]
            + [call(self.index, "GET", path, missing_ok=True)] * 4,
        )
        receipt_source = item.source
        phase, cursor = self.index.phase, self.index.cursor

        request.reset_mock(side_effect=True)
        request.return_value = None
        self.assertTrue(resume_case_search(self.case, self.owner))
        self.index.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual((self.index.phase, self.index.cursor), (phase, cursor))
        self.assertEqual(
            (item.source.dirty, item.source.offset),
            (receipt_source.dirty, receipt_source.offset),
        )
        self.assertEqual(item.delete_failures, 0)
        self.deliver()
        self.assertFalse(self.items.filter(pk=item.pk).exists())
        request.assert_called_once_with(self.index, "GET", path, missing_ok=True)

    @patch("core.case_search.cloudflare.request")
    def test_deferred_delete_verifies_identity_before_reissuing_delete(self, request):
        (item,) = self.archive_indexed_passages(1)
        self.items.filter(pk=item.pk).update(delete_retry_at=timezone.now())
        path = cloudflare.item_path(item.remote_id)
        for change in ({"id": "different-id"}, {"key": uuid4().hex + ".txt"}):
            with self.subTest(change=change):
                request.return_value = self.response(item) | change
                self.deliver()
                request.assert_called_once_with(
                    self.index, "GET", path, missing_ok=True
                )
                self.assertEqual(self.index.error_code, "search_response_invalid")
                self.assertTrue(self.items.filter(pk=item.pk, status="delete").exists())
                request.reset_mock()

        request.side_effect = [self.response(item), None]
        self.deliver()
        self.assertEqual(
            request.call_args_list,
            [
                call(self.index, "GET", path, missing_ok=True),
                call(self.index, "DELETE", path, missing_ok=True),
            ],
        )
        self.assertFalse(self.items.filter(pk=item.pk).exists())

    @patch("core.case_search.cloudflare.request")
    def test_deferred_delete_rechecks_case_approval_after_read(self, request):
        (item,) = self.archive_indexed_passages(1)
        self.items.filter(pk=item.pk).update(delete_retry_at=timezone.now())
        path = cloudflare.item_path(item.remote_id)

        def revoke_after_read(*args, **kwargs):
            Case.objects.filter(pk=self.case.pk).update(external_ai_enabled=False)
            return self.response(item)

        request.side_effect = revoke_after_read
        self.deliver()
        request.assert_called_once_with(self.index, "GET", path, missing_ok=True)
        self.assertTrue(self.items.filter(pk=item.pk, status="delete").exists())
        self.assertEqual(self.index.error_code, "search_disabled")

    @patch("core.case_search.cloudflare.request")
    def test_restore_waits_for_pending_delete_before_staging_fresh_receipt(
        self, request
    ):
        (item,) = self.archive_indexed_passages(1)
        path = cloudflare.item_path(item.remote_id)
        request.side_effect = [
            cloudflare.HostedSearchError("search_unavailable"),
            self.response(item, "skipped") | {"next_action": "DELETE"},
        ]
        now = timezone.now()
        with patch(
            "core.case_search.lifecycle.timezone.now", return_value=now
        ) as clock:
            self.deliver()
            item.refresh_from_db()
            set_evidence_archive(
                self.owner, self.case.pk, "text", item.source.source_key, archived=False
            )
            self.index.refresh_from_db()
            request.reset_mock(side_effect=True)
            for _ in range(4):
                self.deliver()

            self.assertEqual(
                list(self.items.values_list("pk", "status")), [(item.pk, "delete")]
            )
            request.assert_not_called()

            clock.return_value = item.delete_retry_at
            request.return_value = None
            self.deliver()
            request.assert_called_once_with(self.index, "GET", path, missing_ok=True)
            self.assertFalse(self.items.filter(pk=item.pk).exists())
            for _ in range(4):
                if self.items.filter(source_id=item.source_id).exists():
                    break
                self.deliver()

        replacement = self.items.get(source_id=item.source_id)
        self.assertNotEqual(replacement.filename, item.filename)
        self.assertEqual((replacement.status, replacement.remote_id), ("queued", ""))

    @patch("core.case_search.cloudflare.request")
    def test_non_string_status_uses_delivery_recovery(self, request):
        (item,) = self.stage_passages(1)
        item.status, item.remote_id = "check", "malformed-status"
        item.save(update_fields=["status", "remote_id"])
        old_token = self.index.token
        request.return_value = self.response(item, status=[])

        self.deliver()

        self.assertNotEqual(self.index.token, old_token)
        self.assertEqual(self.index.status, "queued")
        self.assertEqual(self.index.error_code, "search_response_invalid")
        self.assertEqual(self.index.failures, 1)

    def test_delivery_prepares_passages_and_overlaps_four_private_uploads(self):
        self.create_sources(5)
        simultaneous = Barrier(4)
        lock = Lock()
        checks = defaultdict(list)
        sent, in_flight, peak = 0, 0, 0
        namespace_path = f"/ai-search/namespaces/{self.index.namespace}"
        instance_path = namespace_path + f"/instances/{self.index.instance}"

        def exchange(request, *_):
            nonlocal sent, in_flight, peak
            path = urlsplit(request.full_url).path
            thread = get_ident()
            if path.endswith(namespace_path):
                checks[thread].append("namespace")
                return {"result": {"name": self.index.namespace}}, 50
            if path.endswith(instance_path):
                checks[thread].append("instance")
                return {
                    "result": {
                        "id": self.index.instance,
                        "public_endpoint_params": {"enabled": False},
                    }
                }, 50
            self.assertTrue(path.endswith(instance_path + "/items"))
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(checks.pop(thread), ["namespace", "instance"])
            filename = request.data.split(b'filename="', 1)[1].split(b'"', 1)[0]
            key = filename.decode()
            with lock:
                sent += 1
                first_batch = sent <= 4
                in_flight += 1
                peak = max(peak, in_flight)
            try:
                if first_batch:
                    simultaneous.wait(timeout=10)
                return {
                    "result": {"key": key, "id": key[:-4], "status": "completed"}
                }, 50
            finally:
                with lock:
                    in_flight -= 1

        with patch.object(cloudflare, "exchange", side_effect=exchange):
            self.deliver()
            self.assertEqual(self.items.count(), 5)
            self.assertEqual(sent, 0, "Receipt keys must commit before sending")
            self.deliver()
            self.assertEqual(peak, 4)
            self.assertEqual(sent, 4)
            self.assertEqual(self.items.filter(status="completed").count(), 4)
            self.assertEqual(self.items.filter(status="queued").count(), 1)
            self.deliver()
            self.assertEqual(sent, 5)
            self.deliver()

        self.assertEqual(self.items.filter(status="completed").count(), 5)
        self.assertEqual(self.index.status, "ready")

    @patch("core.case_search.cloudflare.exchange")
    def test_each_upload_stops_before_sending_text_if_instance_becomes_public(
        self, exchange
    ):
        self.create_sources(2)
        namespace_path = f"/ai-search/namespaces/{self.index.namespace}"
        instance_path = namespace_path + f"/instances/{self.index.instance}"

        def privacy_check(request, *_):
            self.assertEqual(request.get_method(), "GET")
            self.assertIsNone(request.data)
            path = urlsplit(request.full_url).path
            if path.endswith(namespace_path):
                return {"result": {"name": self.index.namespace}}, 50
            self.assertTrue(path.endswith(instance_path))
            return {
                "result": {
                    "id": self.index.instance,
                    "public_endpoint_params": {"enabled": True},
                }
            }, 50

        exchange.side_effect = privacy_check
        for _ in range(3):
            self.deliver()
            if self.index.error_code:
                break

        self.assertEqual(exchange.call_count, 4)
        self.assertEqual(self.index.error_code, "search_instance_private")
        self.assertFalse(self.items.filter(status="completed").exists())

    @patch("core.case_search.cloudflare.request")
    def test_status_listing_reconciles_receipts_with_two_fallback_checks_per_delivery(
        self, request
    ):
        first, second, *missing = self.stage_passages(5)
        checked_at = timezone.now() - timedelta(minutes=2)
        for item in (first, second, *missing):
            item.status = "poll"
            item.remote_id = item.filename[:-4]
            item.checked_at = checked_at
            item.save(update_fields=["status", "remote_id", "checked_at"])
        by_path = {cloudflare.item_path(item.remote_id): item for item in missing}

        def inspect(current, method, path, **kwargs):
            self.assertEqual(current.pk, self.index.pk)
            self.assertEqual(method, "GET")
            endpoint = urlsplit(path)
            if endpoint.path == "/items":
                filters = parse_qs(endpoint.query)
                self.assertEqual(
                    filters,
                    {
                        "source": ["builtin"],
                        "per_page": ["50"],
                        "sort_by": ["modified_at"],
                    },
                )
                return [self.response(second), self.response(first)]
            return self.response(by_path[endpoint.path])

        request.side_effect = inspect
        self.deliver()
        self.assertEqual(request.call_count, 3)
        self.assertEqual(self.items.filter(status="completed").count(), 4)
        self.assertEqual(self.items.filter(status="poll").count(), 1)
        self.deliver()
        self.deliver()
        self.assertEqual(self.index.status, "ready")
        self.assertEqual(self.items.filter(status="completed").count(), 5)
        self.assertEqual(request.call_count, 4)

    @patch("core.case_search.cloudflare.request")
    def test_old_due_receipts_missing_from_recent_page_drain_by_id(self, request):
        items = self.stage_passages(12)
        old, recent = items[:10], items[10:]
        now = timezone.now()
        for item in items:
            item.status = "poll"
            item.remote_id = item.filename[:-4]
            item.checked_at = now - timedelta(minutes=2) if item in old else now
        HostedSearchItem.objects.bulk_update(
            items, ["status", "remote_id", "checked_at"]
        )

        by_path = {cloudflare.item_path(item.remote_id): item for item in old}

        def inspect(current, method, path, **kwargs):
            self.assertEqual(current.pk, self.index.pk)
            self.assertEqual(method, "GET")
            endpoint = urlsplit(path)
            if endpoint.path == "/items":
                filters = parse_qs(endpoint.query)
                self.assertNotIn("metadata_filter", filters)
                self.assertEqual(filters["sort_by"], ["modified_at"])
                return [self.response(item) for item in recent]
            self.assertTrue(kwargs["missing_ok"])
            return self.response(by_path.pop(path))

        request.side_effect = inspect
        for completed in range(4, 13, 2):
            self.deliver()
            self.assertEqual(self.items.filter(status="completed").count(), completed)
            self.assertEqual(self.items.filter(status="poll").count(), 12 - completed)
        self.assertFalse(by_path)
        self.assertEqual(request.call_count, 15)
        self.deliver()
        self.assertEqual(self.index.status, "ready")

    @patch("core.case_search.cloudflare.request")
    def test_absent_recent_poll_receipt_waits_for_its_own_due_time(self, request):
        due, recent = self.stage_passages(2)
        now = timezone.now()
        for item, checked in ((due, now - timedelta(minutes=2)), (recent, now)):
            item.status = "poll"
            item.remote_id = item.filename[:-4]
            item.checked_at = checked
            item.save(update_fields=["status", "remote_id", "checked_at"])
        request.return_value = [self.response(due)]

        self.deliver()
        recent.refresh_from_db()
        due.refresh_from_db()
        self.assertEqual(request.call_count, 1)
        self.assertEqual(due.status, "completed")
        self.assertEqual(recent.status, "poll")
        self.assertEqual(recent.checked_at, now)

    @patch("core.case_search.cloudflare.request")
    def test_full_recheck_removes_four_due_items_per_delivery(self, request):
        items = self.archive_indexed_passages(5)
        HostedSearchRecheck.objects.create(index=self.index, page=1)
        simultaneous = Barrier(4)

        def remove(index, method, path, *, missing_ok):
            self.assertEqual(index.pk, self.index.pk)
            self.assertEqual(method, "DELETE")
            self.assertTrue(missing_ok)
            self.assertIn(
                path, [cloudflare.item_path(item.remote_id) for item in items[:4]]
            )
            simultaneous.wait(timeout=10)

        request.side_effect = remove
        self.deliver()

        self.assertEqual(request.call_count, 4)
        self.assertEqual(list(self.items.values_list("pk", flat=True)), [items[4].pk])
        self.assertEqual(self.index.status, "queued")

    @patch("core.case_search.cloudflare.request")
    def test_full_recheck_saves_delete_outcomes_before_backing_off(self, request):
        removed, pending, deferred, throttled = self.archive_indexed_passages(4)
        HostedSearchRecheck.objects.create(index=self.index, page=1)
        deadline = timezone.now() + timedelta(minutes=5)

        def provider(index, method, path, *, missing_ok):
            self.assertEqual(index.pk, self.index.pk)
            self.assertTrue(missing_ok)
            if method == "GET":
                self.assertEqual(path, cloudflare.item_path(pending.remote_id))
                return self.response(pending) | {"next_action": "DELETE"}
            self.assertEqual(method, "DELETE")
            if path == cloudflare.item_path(pending.remote_id):
                raise cloudflare.HostedSearchError("search_unavailable")
            if path == cloudflare.item_path(deferred.remote_id):
                raise cloudflare.HostedSearchError(
                    "search_rate_limit", retry_at=deadline
                )
            if path == cloudflare.item_path(throttled.remote_id):
                raise cloudflare.HostedSearchError(
                    "search_rate_limit", retry_at=deadline, provider_throttled=True
                )
            self.assertEqual(path, cloudflare.item_path(removed.remote_id))

        request.side_effect = provider
        self.deliver()

        self.assertFalse(self.items.filter(pk=removed.pk).exists())
        pending.refresh_from_db()
        self.assertEqual(pending.delete_failures, 1)
        self.assertIsNotNone(pending.delete_retry_at)
        self.assertEqual(
            self.items.filter(
                pk__in=[deferred.pk, throttled.pk], status="delete", delete_failures=0
            ).count(),
            2,
        )
        self.assertEqual(
            (self.index.failures, self.index.error_code), (1, "search_rate_limit")
        )
        delivery = TaskDelivery.objects.get(
            task_path=lifecycle.sync_index.module_path,
            args_kwargs__args=[str(self.index.pk), str(self.index.token)],
        )
        self.assertGreaterEqual(delivery.run_after, deadline)

    @patch("core.case_search.cloudflare.request")
    def test_rate_limited_upload_keeps_the_other_receipt_and_delays_delivery(
        self, request
    ):
        accepted, deferred = self.stage_passages(2)
        deadline = timezone.now() + timedelta(minutes=2, milliseconds=250)

        def upload(current, method, path, *, file, **kwargs):
            self.assertEqual(current.pk, self.index.pk)
            self.assertEqual((method, path), ("POST", "/items"))
            key = file[0]
            if key == deferred.filename:
                raise cloudflare.HostedSearchError(
                    "search_rate_limit", retry_at=deadline
                )
            self.assertEqual(key, accepted.filename)
            return {"key": key, "id": key[:-4], "status": "completed"}

        request.side_effect = upload
        self.deliver()
        accepted.refresh_from_db()
        deferred.refresh_from_db()
        self.assertEqual(accepted.status, "completed")
        self.assertIn(deferred.status, ("queued", "recover"))
        self.assertEqual(self.index.failures, 0)
        delivery = TaskDelivery.objects.get(
            task_path="core.case_search.lifecycle.sync_index",
            args_kwargs__args=[str(self.index.pk), str(self.index.token)],
        )
        self.assertEqual(delivery.run_after, deadline)

    @patch("core.case_search.cloudflare.request")
    def test_elapsed_local_upload_deferral_is_ready_immediately(self, request):
        self.stage_passages(1)
        request.side_effect = cloudflare.HostedSearchError(
            "search_rate_limit", retry_at=timezone.now() - timedelta(milliseconds=1)
        )

        self.deliver()

        self.assertEqual(self.index.failures, 0)
        self.assertEqual(self.items.get().status, "queued")
        delivery = TaskDelivery.objects.get(
            task_path="core.case_search.lifecycle.sync_index",
            args_kwargs__args=[str(self.index.pk), str(self.index.token)],
        )
        self.assertTrue(TaskDelivery.objects.ready().filter(pk=delivery.pk).exists())

    @patch("core.case_search.cloudflare.request")
    def test_repeated_provider_throttling_is_bounded(self, request):
        self.stage_passages(1)
        deadline = timezone.now() + timedelta(minutes=10)
        request.side_effect = cloudflare.HostedSearchError(
            "search_rate_limit", retry_at=deadline, provider_throttled=True
        )

        for attempt in range(1, 4):
            self.deliver()
            self.assertEqual(self.index.failures, attempt)
            delivery = TaskDelivery.objects.get(
                task_path="core.case_search.lifecycle.sync_index",
                args_kwargs__args=[str(self.index.pk), str(self.index.token)],
            )
            self.assertGreaterEqual(delivery.run_after, deadline)
        self.deliver()
        self.assertEqual(self.index.status, "failed")
        self.assertEqual(self.index.error_code, "search_rate_limit")

    @patch("core.case_search.cloudflare.request")
    def test_a_lost_upload_receipt_is_recovered_by_key_while_its_peer_completes(
        self, request
    ):
        acknowledged, lost = self.stage_passages(2)
        remote = {}

        def handle(current, method, path, **kwargs):
            self.assertEqual(current.pk, self.index.pk)
            if method == "GET":
                self.assertEqual(
                    parse_qs(urlsplit(path).query),
                    {"source": ["builtin"], "key": [lost.filename]},
                )
                return [remote[lost.filename]]
            self.assertEqual((method, path), ("POST", "/items"))
            key = kwargs["file"][0]
            response = {"key": key, "id": key[:-4], "status": "completed"}
            remote[key] = response
            if key == lost.filename:
                raise cloudflare.HostedSearchError("search_unavailable")
            return response

        request.side_effect = handle
        self.deliver()
        acknowledged.refresh_from_db()
        lost.refresh_from_db()
        self.assertEqual(acknowledged.status, "completed")
        self.assertEqual(lost.status, "recover")

        self.deliver()
        lost.refresh_from_db()
        self.assertEqual(lost.status, "completed")
        self.assertEqual(lost.remote_id, remote[lost.filename]["id"])
        self.deliver()
        self.assertEqual(self.index.status, "ready")
        self.assertEqual(
            [call.args[1] for call in request.call_args_list], ["POST", "POST", "GET"]
        )
