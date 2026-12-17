"""Exercise only synthetic case data and a mocked Cloudflare transport."""

from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.core.management import call_command
from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from cases.forms import CaseAISettingsForm
from cases.models import Case
from core.case_search import cloudflare, hosted, lifecycle, material
from core.case_search.indexing import (
    indexed_sources,
    prepare_case_search,
    search_index_status,
)
from core.case_search.tests.fixtures import CONFIG
from core.models import (
    HostedSearchIndex,
    HostedSearchItem,
    HostedSearchRecheck,
    HostedSearchSource,
)
from core.task_delivery import TaskDelivery, TaskStatus
from core.tests.testing import EvidenceViewTestMixin


class DirectSearchLifecycleTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.config = CONFIG | {"account": uuid4().hex}
        self.enterContext(self.settings(PANDECT_CLOUDFLARE_SEARCH=self.config))
        self.transport = self.enterContext(patch.object(cloudflare, "exchange"))
        self.addCleanup(self.transport.assert_not_called)
        self.owner = self.users["owner"]
        self.login("owner")
        self.settings_url = reverse("cases:case_settings", args=(self.case.pk,))
        self.switch_url = reverse("cases:case_ai_settings", args=(self.case.pk,))
        self.delete_url = reverse("cases:delete_search_index", args=(self.case.pk,))
        self.case.external_ai_enabled = True
        self.case.save(update_fields=["external_ai_enabled"])
        self.index = lifecycle.case_setting_changed(self.case)
        self.indexes = HostedSearchIndex.objects.filter(case_key=self.case.pk)

    def switch(self, action):
        self.case.refresh_from_db()
        data = {
            "action": action,
            "confirmation": CaseAISettingsForm(case=self.case).expected_confirmation,
        }
        self.assertEqual(self.client.post(self.switch_url, data).status_code, 302)
        self.case.refresh_from_db()
        return data

    def passage(self):
        source = HostedSearchSource.objects.get(
            index=self.index, source_key=self.text().pk
        )
        lifecycle.prepare_window(self.case, source)
        return HostedSearchItem.objects.get(source=source)

    @patch.object(cloudflare, "MAX_INVENTORY_PAGES", 1)
    @patch.object(cloudflare, "INVENTORY_PAGE_SIZE", 1)
    def test_inventory_shortfall_counts_current_passages_only(self):
        self.passage()
        extra = self.passage()
        status = search_index_status(self.case)
        self.assertEqual(status["verification_excess"], 1)
        warning = "inventory limit by 1 passage."
        response = self.client.get(
            reverse("core:analysis:processing", args=(self.case.pk,))
        )
        self.assertContains(response, warning)
        self.assertIn(
            warning,
            render_to_string(
                "core/case_search/coverage.html", {"case": self.case, "index": status}
            ),
        )
        output = StringIO()
        call_command(
            "prepare_case_search",
            "--case",
            str(self.case.pk),
            "--status",
            stdout=output,
        )
        self.assertIn(
            "exceed the inventory verification limit by 1.", output.getvalue()
        )
        extra.status = "delete"
        extra.save()
        status = search_index_status(self.case)
        self.assertEqual(status["verification_excess"], 0)
        self.assertEqual(status["pending_removal"], 1)

    def test_upgrade_token_cannot_enable_the_direct_route(self):
        for config in (
            {
                key: value
                for key, value in self.config.items()
                if key != "direct_enabled"
            },
            self.config | {"direct_enabled": False},
        ):
            with (
                self.subTest(configured="direct_enabled" in config),
                self.settings(PANDECT_CLOUDFLARE_SEARCH=config),
            ):
                self.assertIsNone(cloudflare.configured_destination())
                self.assertFalse(prepare_case_search(self.case, self.owner))
                self.assertIsNone(lifecycle.case_setting_changed(self.case))
                with self.assertRaisesMessage(
                    cloudflare.HostedSearchError, "search_configuration"
                ):
                    cloudflare.request(self.index, "GET")

    def test_empty_case_does_not_create_a_remote_instance(self):
        case = self.other_case
        case.external_ai_enabled = True
        case.save(update_fields=["external_ai_enabled"])
        index = lifecycle.case_setting_changed(case)
        for _ in range(len(material.surfaces()) + 2):
            lifecycle.sync_index.call(str(index.pk), str(index.token))
            index.refresh_from_db()
            if index.status == "ready":
                break
        self.assertEqual(index.status, "ready")
        self.assertFalse(index.provisioned)

    def test_disabled_case_retains_receipts_and_rechecks_same_instance_on_enable(self):
        receipt = self.passage()
        receipt.status, receipt.remote_id = "completed", "stored"
        receipt.save()
        self.index.status, self.index.provisioned = "ready", True
        self.index.save()
        old_token = self.index.token
        self.switch("disable")
        self.index.refresh_from_db()
        self.assertEqual(self.index.status, "paused")
        self.assertFalse(self.index.retired)
        self.assertFalse(self.index.cleanup_requested)
        self.assertEqual(
            lifecycle.sync_index.call(str(self.index.pk), str(old_token)), "superseded"
        )
        self.assertEqual(
            lifecycle.sync_index.call(str(self.index.pk), str(self.index.token)),
            "superseded",
        )
        self.assertContains(self.client.get(self.settings_url), "Delete search index")
        lifecycle.changed(self.case.pk, "original", "text", [receipt.source.source_key])
        receipt.source.refresh_from_db()
        self.assertTrue(receipt.source.dirty)
        self.switch("enable")
        current = self.indexes.get()
        self.assertEqual(current.pk, self.index.pk)
        self.assertEqual(current.revision, self.case.external_ai_revision)
        self.assertEqual(current.status, "queued")
        self.assertEqual(HostedSearchRecheck.objects.get(index=current).page, 0)
        receipt.refresh_from_db()
        self.assertEqual(receipt.remote_id, "stored")

    def test_delete_is_owner_only_and_requires_a_current_case_bound_confirmation(self):
        other = lifecycle.case_setting_changed(self.other_case)
        confirmation = self.client.get(self.delete_url).context["confirmation"]
        for role, status in (("viewer", 403), ("editor", 403), ("outsider", 404)):
            self.login(role)
            self.assertEqual(self.client.get(self.delete_url).status_code, status)
            self.assertEqual(
                self.client.post(
                    self.delete_url, {"confirmation": confirmation}
                ).status_code,
                status,
            )
        self.login("owner")
        self.assertEqual(self.client.post(self.delete_url, {}).status_code, 409)
        self.login("outsider")
        cross = reverse("cases:delete_search_index", args=(self.other_case.pk,))
        self.assertEqual(
            self.client.post(cross, {"confirmation": confirmation}).status_code, 409
        )
        other.refresh_from_db()
        self.assertFalse(other.retired)
        self.login("owner")
        self.switch("disable")
        self.assertEqual(
            self.client.post(
                self.delete_url, {"confirmation": confirmation}
            ).status_code,
            409,
        )
        self.index.refresh_from_db()
        self.assertFalse(self.index.cleanup_requested)

    def test_delete_fences_old_work_until_one_deliberate_off_on_transition(self):
        receipt = self.passage()
        original_token = self.index.token
        page = self.client.get(self.delete_url)
        self.assertContains(page, self.index.instance)
        confirmation = {"confirmation": page.context["confirmation"]}
        self.assertEqual(
            self.client.post(self.delete_url, confirmation).status_code, 302
        )
        self.case.refresh_from_db()
        self.index.refresh_from_db()
        self.assertTrue(self.case.external_ai_enabled)
        self.assertTrue(self.case.search_index_deleted)
        self.assertTrue(self.index.retired)
        self.assertTrue(self.index.cleanup_requested)
        self.assertFalse(HostedSearchItem.objects.filter(pk=receipt.pk).exists())
        self.assertEqual(
            lifecycle.sync_index.call(str(self.index.pk), str(original_token)),
            "superseded",
        )
        with self.assertRaisesMessage(cloudflare.HostedSearchError, "search_disabled"):
            hosted.search(self.case, self.owner, "synthetic")
        self.assertFalse(prepare_case_search(self.case, self.owner, retry=True))
        self.assertIsNone(lifecycle.case_setting_changed(self.case))
        self.switch("enable")
        self.assertEqual(self.indexes.count(), 1)
        self.assertTrue(self.case.search_index_deleted)
        self.switch("disable")
        self.assertTrue(self.case.search_index_deleted)
        data = self.switch("enable")
        self.assertFalse(self.case.search_index_deleted)
        current = self.indexes.get(retired=False)
        self.assertNotEqual(current.pk, self.index.pk)
        self.assertEqual(self.client.post(self.switch_url, data).status_code, 409)
        self.assertEqual(
            self.client.post(self.delete_url, confirmation).status_code, 409
        )
        self.assertEqual(lifecycle.case_setting_changed(self.case).token, current.token)
        sent = []

        def remove(index, method, *, missing_ok):
            self.assertTrue(missing_ok)
            sent.append((index.pk, method))

        with patch.object(cloudflare, "request", side_effect=remove):
            lifecycle.sync_index.call(str(self.index.pk), str(self.index.token))
        self.assertEqual(
            sent,
            [(self.index.pk, "DELETE"), (self.index.pk, "GET")],
        )
        self.assertEqual(self.indexes.get().pk, current.pk)

    def test_air_gap_keeps_an_explicit_remote_delete_pending(self):
        with self.settings(PANDECT_AIRGAP=True):
            page = self.client.get(self.delete_url)
            self.assertContains(page, "Remote deletion will remain pending")
            self.assertEqual(
                self.client.post(
                    self.delete_url, {"confirmation": page.context["confirmation"]}
                ).status_code,
                302,
            )
            self.index.refresh_from_db()
            self.assertTrue(self.index.cleanup_requested)
            self.assertEqual(self.index.error_code, "search_disabled")
            self.assertEqual(
                lifecycle.sync_index.call(str(self.index.pk), str(self.index.token)),
                "failed",
            )
            self.assertContains(
                self.client.get(self.settings_url), "Remote deletion pending"
            )
        self.case.refresh_from_db()
        self.assertFalse(prepare_case_search(self.case, self.owner))
        call_command(
            "prepare_case_search", case_id=self.case.pk, cleanup=True, stdout=StringIO()
        )
        self.index.refresh_from_db()
        self.assertEqual(self.index.status, "queued")
        self.assertFalse(self.indexes.filter(retired=False).exists())

    def test_old_staging_and_disabled_retirements_cannot_write_or_delete(self):
        self.index.r2_bucket = "old-search"
        self.index.r2_sync = {"batch": "old-job"}
        self.index.save()
        disabled = HostedSearchIndex.objects.create(
            case_key=self.case.pk,
            revision=uuid4(),
            account=self.config["account"],
            namespace=self.config["namespace"],
            retired=True,
            error_code="search_disabled",
        )
        self.assertEqual(
            lifecycle.sync_index.call(str(self.index.pk), str(self.index.token)),
            "superseded",
        )
        self.assertTrue(prepare_case_search(self.case, self.owner))
        current = self.indexes.get(retired=False)
        self.assertFalse(current.r2_bucket)
        self.assertNotEqual(current.pk, self.index.pk)
        call_command(
            "prepare_case_search", case_id=self.case.pk, cleanup=True, stdout=StringIO()
        )
        for previous in (disabled, self.index):
            previous.refresh_from_db()
            self.assertTrue(previous.retired)
            self.assertFalse(previous.cleanup_requested)
            self.assertEqual(
                lifecycle.sync_index.call(str(previous.pk), str(previous.token)),
                "superseded",
            )
            with self.assertRaisesMessage(
                cloudflare.HostedSearchError, "search_configuration"
            ):
                cloudflare.request(previous, "DELETE")
        self.assertEqual(self.index.r2_sync, {"batch": "old-job"})

    def test_coverage_requires_current_parts_and_counts_complete_group_members(self):
        receipt = self.passage()
        source = receipt.source
        member = HostedSearchSource.objects.create(
            index=self.index,
            surface=source.surface,
            kind=source.kind,
            source_key=uuid4(),
            group_leader=source,
            dirty=False,
        )
        primary = {"id": "synthetic", "key": receipt.filename, "status": "completed"}
        for chunks in (None, 0, -1, True, "1"):
            with self.subTest(chunks=chunks):
                lifecycle.receipt(
                    self.index, receipt, primary | {"chunks_count": chunks}
                )
                self.assertEqual(receipt.status, "error")
                self.assertEqual(indexed_sources(self.index), 0)
                self.assertIsNone(self.index.progressed_at)
        lifecycle.receipt(self.index, receipt, primary | {"chunks_count": 2})
        self.index.save()
        self.assertEqual(indexed_sources(self.index), 2)
        progress = self.index.progressed_at
        self.assertIsNotNone(progress)
        lifecycle.receipt(self.index, receipt, primary | {"chunks_count": 2})
        self.assertEqual(self.index.progressed_at, progress)
        HostedSearchItem.objects.create(
            source=source,
            version=receipt.version,
            digest=receipt.digest,
            start=receipt.length,
            length=1,
            event_start=receipt.event_start,
            event_end=receipt.event_end,
            available_at=timezone.now() - timedelta(hours=3),
            status="poll",
        )
        self.assertEqual(indexed_sources(self.index), 0)
        self.indexes.update(progressed_at=timezone.now() - timedelta(hours=2))
        status = search_index_status(self.case)
        self.assertTrue(status["stalled"])
        self.assertEqual((status["documents"], status["passages"]), (0, 1))
        HostedSearchItem.objects.filter(status="poll", source=source).update(
            status="completed"
        )
        self.assertEqual(indexed_sources(self.index), 2)
        member.dirty = True
        member.save()
        self.assertEqual(indexed_sources(self.index), 1)
        source.dirty = True
        source.save()
        self.assertEqual(indexed_sources(self.index), 0)

    def test_an_unverified_owner_stops_pending_cleanup_before_transport(self):
        confirmation = self.client.get(self.delete_url).context["confirmation"]
        self.assertEqual(
            self.client.post(
                self.delete_url, {"confirmation": confirmation}
            ).status_code,
            302,
        )
        self.index.refresh_from_db()
        token = self.index.token
        EmailAddress.objects.filter(user=self.owner).update(verified=False)
        self.assertEqual(
            lifecycle.sync_index.call(str(self.index.pk), str(token)), "failed"
        )
        self.index.refresh_from_db()
        self.assertTrue(self.index.cleanup_requested)
        self.assertEqual(self.index.error_code, "search_disabled")
        self.assertEqual(
            lifecycle.sync_index.call(str(self.index.pk), str(token)), "superseded"
        )

    def test_mixed_external_source_or_namespace_drift_cannot_publish(self):
        private = {
            "id": self.index.instance,
            "public_endpoint_params": {"enabled": False},
        }
        for fields in (
            {"namespace": "other"},
            {"type": "r2"},
            {"source": "old-bucket"},
        ):
            with (
                self.subTest(fields=fields),
                self.assertRaisesMessage(
                    cloudflare.HostedSearchError, "search_instance_private"
                ),
            ):
                cloudflare.private_instance(self.index, private | fields)
        with self.settings(
            PANDECT_CLOUDFLARE_SEARCH=self.config | {"namespace": "other"}
        ):
            with self.assertRaisesMessage(
                cloudflare.HostedSearchError, "search_configuration"
            ):
                cloudflare.request(self.index, "GET")

    def test_enable_requires_review_if_the_private_destination_changes(self):
        self.switch("disable")
        page = self.client.get(self.settings_url)
        self.assertContains(page, f"<code>{self.index.namespace}</code>", html=True)
        data = {
            "action": "enable",
            "confirmation": page.context["ai_settings_form"].expected_confirmation,
        }
        with self.settings(
            PANDECT_CLOUDFLARE_SEARCH=self.config | {"namespace": "changed"}
        ):
            self.assertEqual(self.client.post(self.switch_url, data).status_code, 409)
        self.case.refresh_from_db()
        self.assertFalse(self.case.external_ai_enabled)
        self.assertEqual(self.indexes.get().status, "paused")

    def test_release_discovers_only_uninitialized_enabled_cases_and_rechecks_policy(
        self,
    ):
        cases = [
            Case(owner=self.owner, name=f"Release {i}", external_ai_enabled=True)
            for i in range(52)
        ]
        Case.objects.bulk_create(cases)
        self.other_case.external_ai_enabled = False
        self.other_case.save(update_fields=["external_ai_enabled"])
        cases[0].search_index_deleted = True
        cases[0].save(update_fields=["search_index_deleted"])
        discovery = TaskDelivery.objects.filter(
            task_path=lifecycle.discover_case_indexes.module_path
        )
        start = TaskDelivery.objects.filter(
            task_path=lifecycle.initialize_case_index.module_path
        )
        with self.settings(PANDECT_AIRGAP=True):
            call_command("prepare_case_search", initialize=True, stdout=StringIO())
        self.assertFalse(discovery.exists())
        call_command("prepare_case_search", initialize=True, stdout=StringIO())
        self.assertEqual(discovery.count(), 1)
        lifecycle.discover_case_indexes.call()
        self.assertEqual(start.count(), 50)
        after = discovery.exclude(args_kwargs__args=[]).get().args_kwargs["args"][0]
        lifecycle.discover_case_indexes.call(after)
        ids = {t.args_kwargs["args"][0] for t in start}
        self.assertEqual(ids, {str(c.pk) for c in cases[1:]})
        target = str(cases[1].pk)
        lifecycle.initialize_case_index.call(target)
        index = HostedSearchIndex.objects.get(case_key=target)
        lifecycle.initialize_case_index.call(target)
        self.assertEqual(
            HostedSearchIndex.objects.get(case_key=target).token, index.token
        )
        Case.objects.filter(pk=cases[2].pk).update(external_ai_enabled=False)
        lifecycle.initialize_case_index.call(str(cases[2].pk))
        self.assertFalse(
            HostedSearchIndex.objects.filter(case_key=cases[2].pk).exists()
        )
        lifecycle.initialize_case_index.call(str(cases[0].pk))
        self.assertFalse(
            HostedSearchIndex.objects.filter(case_key=cases[0].pk).exists()
        )

    def test_only_a_default_queue_worker_with_an_enabled_route_starts_discovery(self):
        worker = SimpleNamespace(
            task_consumer=SimpleNamespace(queues=[SimpleNamespace(name="analysis")])
        )
        discovery = TaskDelivery.objects.filter(
            task_path=lifecycle.discover_case_indexes.module_path
        )
        lifecycle.on_worker_ready(worker)
        self.assertFalse(discovery.exists())
        worker.task_consumer.queues.append(SimpleNamespace(name="default"))
        with self.settings(PANDECT_AIRGAP=True):
            lifecycle.on_worker_ready(worker)
        with self.settings(
            PANDECT_CLOUDFLARE_SEARCH=self.config | {"direct_enabled": False}
        ):
            lifecycle.on_worker_ready(worker)
        self.assertFalse(discovery.exists())
        lifecycle.on_worker_ready(worker)
        self.assertEqual(discovery.count(), 1)

    def test_startup_recovers_an_interrupted_claim_with_the_same_passage_key(self):
        receipt = self.passage()
        token = self.index.token
        deliveries = TaskDelivery.objects.filter(
            task_path=lifecycle.sync_index.module_path
        )
        delivery = deliveries.get(args_kwargs__args=[str(self.index.pk), str(token)])
        now = timezone.now()
        delivery.status = TaskStatus.RUNNING
        delivery.started_at = now
        delivery.save()
        lifecycle.discover_case_indexes.call()
        sweep = TaskDelivery.objects.get(
            task_path=lifecycle.recover_index_deliveries.module_path
        )
        self.assertGreaterEqual(sweep.run_after, now + lifecycle.CLAIM_GRACE)
        lifecycle.recover_index_deliveries.call()
        self.assertEqual(deliveries.count(), 1)
        with patch.object(
            lifecycle.timezone,
            "now",
            return_value=sweep.run_after + timedelta(seconds=1),
        ):
            lifecycle.recover_index_deliveries.call()
            lifecycle.recover_index_deliveries.call()
        self.index.refresh_from_db()
        self.assertNotEqual(token, self.index.token)
        self.assertEqual(deliveries.filter(status=TaskStatus.READY).count(), 1)
        self.assertEqual(
            lifecycle.sync_index.call(str(self.index.pk), str(token)), "superseded"
        )
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, "recover")
        self.assertEqual(HostedSearchItem.objects.get().filename, receipt.filename)

    def test_startup_preserves_future_retry_and_does_not_requeue_a_blocked_owner(self):
        when = timezone.now() + timedelta(hours=1)
        lifecycle.enqueue(self.index, run_after=when)
        token = self.index.token
        delivery = TaskDelivery.objects.get(
            args_kwargs__args=[str(self.index.pk), str(token)]
        )
        lifecycle.recover_index_deliveries.call()
        self.index.refresh_from_db()
        self.assertEqual(self.index.token, token)
        delivery.refresh_from_db()
        self.assertEqual(delivery.run_after, when)
        delivery.delete()
        Case.objects.filter(pk=self.case.pk).update(external_ai_enabled=False)
        lifecycle.recover_index_deliveries.call()
        self.index.refresh_from_db()
        self.assertEqual(self.index.token, token)

    @patch.object(cloudflare, "INVENTORY_PAGE_SIZE", 1)
    def test_upload_during_a_recheck_restarts_the_shifted_pages(self):
        def remote(item):
            key, text, meta = material.current_upload(self.case, item)
            return {
                "key": key,
                "id": item.pk.hex,
                "source_id": "builtin",
                "metadata": meta,
                "file_size": len(text.encode()),
                "status": "completed",
                "chunks_count": 1,
            }

        def next_step():
            lifecycle.sync_index.call(str(self.index.pk), str(self.index.token))
            self.index.refresh_from_db()
            checkpoint.refresh_from_db()

        first, second = self.passage(), self.passage()
        rows = [remote(first), remote(second)]
        for item, row in zip([first, second], rows, strict=True):
            lifecycle.receipt(self.index, item, row)
        self.index.phase = len(material.surfaces())
        self.index.provisioned = True
        self.index.save()
        checkpoint = HostedSearchRecheck.objects.create(index=self.index, page=1)
        with patch.object(
            cloudflare,
            "inventory_page",
            side_effect=lambda index, page: ([rows[page - 1]], len(rows)),
        ) as pages:
            next_step()
            self.assertEqual(checkpoint.page, 2)
            arrived = self.passage()
            rows.insert(0, remote(arrived))
            with patch.object(lifecycle, "send_file", return_value=rows[0]):
                next_step()
            self.assertEqual(checkpoint.page, 1)
            for _ in range(3):
                next_step()
            self.assertEqual([c.args[1] for c in pages.call_args_list], [1, 1, 2, 3])
        self.assertIsNone(checkpoint.page)
        self.assertIsNotNone(checkpoint.rechecked_at)
        self.assertEqual(self.index.status, "ready")
        self.assertEqual(indexed_sources(self.index), 3)

    def test_unblocking_airgap_finishes_explicit_cleanup_without_triggering_a_rebuild(
        self,
    ):
        from core.case_search.indexing import delete_case_search

        with self.settings(PANDECT_AIRGAP=True):
            self.assertTrue(
                delete_case_search(
                    self.case,
                    self.owner,
                    index_id=self.index.pk,
                    revision=self.case.external_ai_revision,
                )
            )
            lifecycle.discover_case_indexes.call()
        self.assertFalse(
            TaskDelivery.objects.filter(
                task_path=lifecycle.initialize_case_index.module_path
            ).exists()
        )
        lifecycle.discover_case_indexes.call()
        lifecycle.initialize_case_index.call(str(self.case.pk))
        self.index.refresh_from_db()
        self.assertTrue(self.index.cleanup_requested)
        self.assertEqual(self.index.status, "queued")
        self.assertFalse(self.indexes.filter(retired=False).exists())
