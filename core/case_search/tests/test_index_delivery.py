import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Lock, get_ident
from unittest.mock import call, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.db import connections, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from cases.models import Case
from core.case_search import cloudflare, lifecycle, material
from core.case_search.indexing import nudge_case_search, resume_case_search
from core.case_search.tests.fixtures import CONFIG
from core.evidence.retention import set_evidence_archive
from core.models import HostedSearchIndex, HostedSearchItem, HostedSearchSource
from core.task_delivery import TaskDelivery, TaskStatus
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
        request.side_effect = [
            cloudflare.HostedSearchError("search_unavailable"),
            self.response(item, "skipped") | {"next_action": "DELETE"},
        ] * 4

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
        self.assertEqual(request.call_count, 8)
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
        request.assert_called_once_with(self.index, "DELETE", path, missing_ok=True)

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
            request.assert_called_once_with(self.index, "DELETE", path, missing_ok=True)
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
                return {"name": self.index.namespace}, 50
            if path.endswith(instance_path):
                checks[thread].append("instance")
                return {
                    "id": self.index.instance,
                    "public_endpoint_params": {"enabled": False},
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
                return {"key": key, "id": key[:-4], "status": "completed"}, 50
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
                return {"name": self.index.namespace}, 50
            self.assertTrue(path.endswith(instance_path))
            return {
                "id": self.index.instance,
                "public_endpoint_params": {"enabled": True},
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
                self.assertEqual(filters.get("source"), ["builtin"])
                self.assertEqual(filters.get("per_page"), ["50"])
                self.assertEqual(
                    json.loads(filters["metadata_filter"][0]),
                    {
                        "filename": {
                            "$in": [
                                first.filename,
                                second.filename,
                                *(item.filename for item in missing),
                            ]
                        }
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
    def test_status_listing_targets_old_due_receipts_missing_from_recent_page(
        self, request
    ):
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

        def inspect(current, method, path, **kwargs):
            self.assertEqual(current.pk, self.index.pk)
            endpoint = urlsplit(path)
            self.assertEqual((method, endpoint.path), ("GET", "/items"))
            filters = parse_qs(endpoint.query)
            if "metadata_filter" not in filters:
                self.assertEqual(filters["sort_by"], ["modified_at"])
                return [self.response(item) for item in recent]
            self.assertEqual(
                json.loads(filters["metadata_filter"][0]),
                {"filename": {"$in": [item.filename for item in old]}},
            )
            return [self.response(item) for item in old]

        request.side_effect = inspect
        self.deliver()

        self.assertEqual(request.call_count, 2)
        self.assertEqual(self.items.filter(status="completed").count(), 12)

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
