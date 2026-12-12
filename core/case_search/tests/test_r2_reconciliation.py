import json
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from math import ceil
from threading import Barrier
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from allauth.account.models import EmailAddress
from botocore.exceptions import ClientError
from django.contrib.auth import get_user_model
from django.db import OperationalError
from django.test import SimpleTestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from cases.models import Case
from core.case_search import cloudflare, hosted, lifecycle, r2, r2_reconciliation
from core.case_search.cloudflare import HostedSearchError
from core.case_search.indexing import (
    prepare_case_search,
    recheck_case_search,
    resume_case_search,
)
from core.case_search.receipt_keys import receipt_signature
from core.case_search.tests.fixtures import CONFIG
from core.evidence.retention import set_evidence_archive
from core.models import GatewayRequest, HostedSearchIndex, HostedSearchItem
from core.models.task_delivery import TaskDelivery
from core.task_delivery import execute_delivery
from text.models import TextEvidence

R2_CONFIG = CONFIG | {
    "r2_token_id": "46adf2c0-30ab-4c39-93be-75c86068dc19",
}
R2_STORAGE = {
    "account_id": CONFIG["account"],
    "bucket_name": "openpandect",
    "access_key": "synthetic-r2-key",
    "secret_key": "synthetic-r2-secret",
}
SYNTHETIC_JOB_TIME = "2026-12-09 19:28:20"


def receipt_filename(index):
    item_id = uuid4().hex
    return f"{item_id}-{receipt_signature(index, item_id)}.txt"


class SyntheticBucket:
    def __init__(self):
        self.objects = {"evidence/synthetic-original.txt": {"Body": b"Original"}}
        self.put_keys = []
        self.head_keys = []
        self.deleted_batches = []

    def put_object(self, *, Bucket, Key, **fields):
        assert Bucket == "openpandect"
        self.put_keys.append(Key)
        self.objects[Key] = fields
        return {}

    def head_object(self, *, Bucket, Key):
        assert Bucket == "openpandect"
        self.head_keys.append(Key)
        if Key not in self.objects:
            raise ClientError(
                {"Error": {"Code": "404"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
                "HeadObject",
            )
        return {"ContentLength": len(self.objects[Key]["Body"])}

    def list_objects_v2(self, *, Bucket, Prefix, MaxKeys, ContinuationToken=""):
        assert Bucket == "openpandect"
        keys = sorted(
            key
            for key in self.objects
            if key.startswith(Prefix) and key > ContinuationToken
        )
        result = {
            "Contents": [{"Key": key} for key in keys[:MaxKeys]],
            "KeyCount": min(len(keys), MaxKeys),
            "IsTruncated": len(keys) > MaxKeys,
        }
        if result["IsTruncated"]:
            result["NextContinuationToken"] = keys[MaxKeys - 1]
        return result

    def delete_objects(self, *, Bucket, Delete):
        assert Bucket == "openpandect"
        keys = [entry["Key"] for entry in Delete["Objects"]]
        self.deleted_batches.append(keys)
        for key in keys:
            self.objects.pop(key, None)
        return {"Deleted": Delete["Objects"]}


class R2StorageReconciliationTests(SimpleTestCase):
    def setUp(self):
        self.bucket = SyntheticBucket()
        self.enterContext(
            self.settings(PANDECT_R2=R2_STORAGE, PANDECT_CLOUDFLARE_SEARCH=R2_CONFIG)
        )
        self.enterContext(patch.object(cloudflare, "check_external_services"))
        self.enterContext(patch.object(cloudflare, "defer_usage"))
        self.s3_client = self.enterContext(
            patch.object(r2, "_s3", return_value=self.bucket)
        )
        self.index, self.other_index = [
            HostedSearchIndex(
                case_key=uuid4(),
                account=CONFIG["account"],
                namespace=CONFIG["namespace"],
                r2_bucket="openpandect",
            )
            for _ in range(2)
        ]

    def test_bulk_purge_preserves_sibling_case_and_originals(self):
        metadata = {
            "pub": 1760000000.25,
            "from_at": 1760000100.0,
            "to_at": 1760000100.0,
            "kind": "text",
            "surface": "original",
        }
        filenames = [receipt_filename(self.index) for _ in range(r2.BATCH_LIMIT + 1)]
        other_filename = receipt_filename(self.other_index)
        for filename in filenames:
            r2.put(self.index, (filename, "Synthetic café excerpt", metadata))
        r2.put(self.other_index, (other_filename, "Other case", metadata))
        self.s3_client.assert_called_with(
            R2_STORAGE["account_id"], R2_STORAGE["access_key"], R2_STORAGE["secret_key"]
        )

        prefix = f"ai-search/{self.index.instance}/"
        self.assertEqual(
            self.bucket.objects[prefix + filenames[0]],
            {
                "Body": "Synthetic café excerpt".encode(),
                "ContentType": "text/plain; charset=utf-8",
                "CacheControl": "private, no-store",
                "Metadata": {name: str(value) for name, value in metadata.items()},
            },
        )
        self.assertFalse(r2.purge(self.index))
        self.assertFalse(r2.purge(self.index))
        self.assertTrue(r2.purge(self.index))
        self.assertEqual(
            [len(batch) for batch in self.bucket.deleted_batches], [r2.BATCH_LIMIT, 1]
        )
        self.assertEqual(
            set(self.bucket.objects),
            {
                "evidence/synthetic-original.txt",
                f"ai-search/{self.other_index.instance}/{other_filename}",
            },
        )

    def test_search_rejects_a_bucket_from_a_different_cloudflare_account(self):
        filename = receipt_filename(self.index)
        with (
            self.settings(PANDECT_R2=R2_STORAGE | {"account_id": "b" * 32}),
            self.assertRaisesMessage(HostedSearchError, "search_configuration"),
        ):
            r2.put(self.index, (filename, "Synthetic", {}))
        self.s3_client.assert_not_called()

    def test_purge_refuses_outside_prefix_even_if_provider_lists_it(self):
        key = r2.key(self.other_index, receipt_filename(self.other_index))
        self.bucket.objects[key] = {"Body": b"other case"}
        invalid_listing = {
            "Contents": [{"Key": key}],
            "KeyCount": 1,
            "IsTruncated": False,
        }
        with (
            patch.object(self.bucket, "list_objects_v2", return_value=invalid_listing),
            self.assertRaises(HostedSearchError),
        ):
            r2.purge(self.index)
        self.assertEqual(self.bucket.deleted_batches, [])
        self.assertIn(key, self.bucket.objects)

    def test_incomplete_delete_can_retry_the_exact_keys(self):
        filenames = [receipt_filename(self.index) for _ in range(3)]
        for filename in filenames:
            r2.put(self.index, (filename, "Synthetic", {"kind": "text"}))
        keys = [r2.key(self.index, filename) for filename in filenames]
        del self.bucket.objects[keys[0]]
        partial_response = {
            "Deleted": [{"Key": keys[0]}],
            "Errors": [{"Key": keys[1], "Code": "InternalError"}],
        }
        with (
            patch.object(self.bucket, "delete_objects", return_value=partial_response),
            self.assertRaises(HostedSearchError),
        ):
            r2.delete(self.index, filenames)
        self.assertTrue(all(key in self.bucket.objects for key in keys[1:]))
        r2.delete(self.index, filenames)
        self.assertEqual(self.bucket.deleted_batches, [keys])
        self.assertFalse(any(key in self.bucket.objects for key in keys))

    def test_provider_route_requires_one_exact_private_case_include_rule(self):
        prefix = r2.prefix(self.index)
        rule = prefix + "**"
        instance = {
            "id": self.index.instance,
            "namespace": self.index.namespace,
            "type": "r2",
            "source": self.index.r2_bucket,
            "paused": True,
            "public_endpoint_params": {"enabled": False},
            "source_params": {"include_items": [rule]},
        }
        cloudflare.private_instance(self.index, instance)
        cloudflare.private_instance(self.index, instance | {"paused": False})
        for legacy_prefix in ("", prefix):
            with self.subTest(accepted_prefix=legacy_prefix):
                cloudflare.private_instance(
                    self.index,
                    instance
                    | {
                        "source_params": {
                            "include_items": [rule],
                            "prefix": legacy_prefix,
                        }
                    },
                )
        for source_params in (
            {},
            {"prefix": prefix},
            {"include_items": []},
            {"include_items": ["ai-search/**"]},
            {"include_items": [rule, "evidence/**"]},
            {"include_items": [r2.prefix(self.other_index) + "**"]},
            {"include_items": [rule], "prefix": r2.prefix(self.other_index)},
        ):
            with (
                self.subTest(source_params=source_params),
                self.assertRaisesMessage(HostedSearchError, "search_instance_private"),
            ):
                cloudflare.private_instance(
                    self.index, instance | {"source_params": source_params}
                )
        with self.assertRaisesMessage(HostedSearchError, "search_instance_private"):
            cloudflare.private_instance(
                self.index, instance | {"public_endpoint_params": {"enabled": True}}
            )


class SyntheticSearchProvider:
    """Copy a case prefix into AI Search only when its held job finishes."""

    def __init__(self, bucket):
        self.bucket = bucket
        self.instances = {}
        self.jobs = {}
        self.indexed_objects = {}
        self.item_overrides = {}
        self.retried_item_keys = []
        self.deleted_item_keys = []
        self.item_id_reads = []
        self.cancelled_jobs = []
        self.unfiltered_inventory_reads = []
        self.hold_jobs = False
        self.hold_inventory = False
        self.hold_item_deletions = False
        self.response_lost = set()
        self.lose_next_job_response = False
        self.lose_next_cancel_response = False
        self.throttle_next_job_at = None
        self.next_job_result = None
        self.foreign_match = None

    @staticmethod
    def response(result, **fields):
        return {"success": True, "result": result, **fields}, 200

    def refresh_inventory(self, index_id):
        include = self.instances[index_id]["source_params"].get("include_items", ["**"])
        self.indexed_objects[index_id] = {
            key: fields
            for key, fields in self.bucket.objects.items()
            if any(fnmatchcase(key, pattern) for pattern in include)
        }

    def exchange(self, request, missing_ok, allow_conflict, **kwargs):
        url = urlsplit(request.full_url)
        method = request.get_method()
        body = json.loads(request.data) if request.data else {}
        if url.path.endswith("/r2/buckets/openpandect/domains/managed"):
            return self.response({"enabled": False})
        if url.path.endswith("/r2/buckets/openpandect/domains/custom"):
            return self.response({"domains": []})
        prefix = f"/client/v4/accounts/{R2_CONFIG['account']}/ai-search/namespaces/"
        assert url.path.startswith(prefix), url.path
        parts = url.path.removeprefix(prefix).split("/")
        assert parts[0] == R2_CONFIG["namespace"]
        if len(parts) == 1:
            return self.response(
                {"name": parts[0], "public_endpoint_params": {"enabled": False}}
            )
        if len(parts) == 2 and method == "POST":
            index_id = body["id"]
            assert body["source_params"]["include_items"] == [
                f"ai-search/{index_id}/**"
            ]
            assert "prefix" not in body["source_params"]
            self.instances[index_id] = body | {"namespace": parts[0], "paused": False}
            self.jobs[index_id] = {}
            self.indexed_objects[index_id] = {}
            return self.response(self.instances[index_id])
        index_id, *resource = parts[2:]
        if not resource:
            if index_id not in self.instances and missing_ok:
                return None, 0
            if method == "PUT":
                self.instances[index_id].update(body)
            return self.response(self.instances[index_id])

        if resource == ["jobs"] and method == "POST":
            if self.throttle_next_job_at is not None:
                retry_at, self.throttle_next_job_at = self.throttle_next_job_at, None
                raise HostedSearchError(
                    "search_rate_limit", retry_at=retry_at, provider_throttled=True
                )
            if self.next_job_result is not None:
                job, self.next_job_result = self.next_job_result, None
                self.jobs[index_id][job["id"]] = job
                return self.response(job)
            # An accepted manual source job can resume the Cloudflare instance.
            self.instances[index_id]["paused"] = False
            job_id = uuid4().hex
            self.jobs[index_id][job_id] = {
                "id": job_id,
                "source": "user",
                "description": body["description"],
                "started_at": SYNTHETIC_JOB_TIME,
            }
            if self.lose_next_job_response:
                self.lose_next_job_response = False
                self.response_lost.add(job_id)
                raise HostedSearchError("search_unavailable")
            return self.response(self.jobs[index_id][job_id])
        if resource == ["jobs"]:
            return self.response(list(self.jobs[index_id].values()))
        if resource[0] == "jobs" and len(resource) == 2:
            job = self.jobs[index_id][resource[1]]
            if method == "PATCH":
                assert body == {"action": "cancel"}
                self.cancelled_jobs.append((index_id, job["id"]))
                job.update(ended_at=SYNTHETIC_JOB_TIME, end_reason="cancelled")
                if self.lose_next_cancel_response:
                    self.lose_next_cancel_response = False
                    raise HostedSearchError("search_unavailable")
            elif not self.hold_jobs and not job.get("ended_at"):
                if not self.hold_inventory:
                    self.refresh_inventory(index_id)
                job["ended_at"] = SYNTHETIC_JOB_TIME
            return self.response(job)

        if resource == ["items"]:
            params = parse_qs(url.query)
            if "source" in params:
                assert params["source"] == ["r2:openpandect"]
            if "key" not in params:
                self.unfiltered_inventory_reads.append(index_id)
            rows = [
                self.item_row(key, fields)
                for key, fields in sorted(self.indexed_objects[index_id].items())
                if "key" not in params or params["key"] == [key]
            ]
            total = len(rows)
            page = int(params.get("page", [1])[0])
            size = int(params.get("per_page", [50])[0])
            rows = rows[(page - 1) * size : page * size]
            return self.response(
                rows,
                result_info={
                    "total_count": total,
                    "page": page,
                    "count": len(rows),
                    "per_page": size,
                },
            )
        if resource[0] == "items" and len(resource) == 2:
            if method == "GET":
                self.item_id_reads.append((index_id, resource[1]))
            for key, fields in self.indexed_objects[index_id].items():
                row = self.item_row(key, fields)
                if row["id"] == resource[1]:
                    if method == "PATCH":
                        assert body == {"next_action": "INDEX"}
                        self.retried_item_keys.append(key)
                        self.item_overrides.pop(key, None)
                        return self.response(row | {"status": "queued"})
                    if method == "DELETE":
                        self.deleted_item_keys.append(key)
                        if not self.hold_item_deletions:
                            del self.indexed_objects[index_id][key]
                        return self.response({})
                    assert method == "GET"
                    return self.response(row)
            if missing_ok:
                return None, 0
        if resource == ["search"]:
            matches = [
                {"item": {"key": key}, "text": fields["Body"].decode()}
                for key, fields in self.indexed_objects[index_id].items()
                if body["query"] in fields["Body"].decode()
            ]
            if self.foreign_match is not None:
                matches.insert(0, self.foreign_match)
            return self.response({"chunks": matches[:50]})
        raise AssertionError((resource, method))

    def item_row(self, key, fields):
        return {
            "id": key.rsplit("/", 1)[1][:32],
            "key": key,
            "status": "completed",
            "source_id": "r2:openpandect",
            "file_size": len(fields["Body"]),
            "metadata": fields["Metadata"],
            **self.item_overrides.get(key, {}),
        }


class R2IndexReconciliationTests(TransactionTestCase):
    def setUp(self):
        self.enterContext(
            self.settings(PANDECT_R2=R2_STORAGE, PANDECT_CLOUDFLARE_SEARCH=R2_CONFIG)
        )
        self.bucket = SyntheticBucket()
        self.provider = SyntheticSearchProvider(self.bucket)
        self.enterContext(patch.object(r2, "_client", return_value=self.bucket))
        self.enterContext(patch.object(cloudflare, "exchange", self.provider.exchange))
        budget = self.enterContext(patch.object(cloudflare.rate_limit, "budget"))
        budget.return_value.__enter__.return_value.reserve.return_value = None
        budget.return_value.__enter__.return_value.cooldown.return_value = None
        budget.return_value.__enter__.return_value.throttle.side_effect = (
            lambda retry_at: retry_at
        )
        self.owner = get_user_model().objects.create_user(
            username="r2-owner", email="r2-owner@example.test"
        )
        EmailAddress.objects.create(
            user=self.owner, email=self.owner.email, verified=True, primary=True
        )

    def case_index(self, name):
        case = Case.objects.create(
            name=name,
            owner=self.owner,
            external_ai_enabled=True,
            external_analysis_approval={"hosted_search": cloudflare.destination()},
        )
        index = lifecycle.case_setting_changed(case)
        self.assertEqual(index.r2_bucket, "openpandect")
        return case, index

    def evidence(self, case, text, count):
        return [
            TextEvidence.objects.create(
                case=case,
                uploaded_by=self.owner,
                title=f"Synthetic evidence {number}",
                body=f"{text} evidence passage {number}",
            )
            for number in range(count)
        ]

    @staticmethod
    def receipts(index):
        return HostedSearchItem.objects.filter(source__index=index)

    def deliver(self, index):
        index.refresh_from_db()
        self.assertEqual(index.status, "queued", index.error_code)
        lifecycle.sync_index.call(str(index.pk), str(index.token))
        index.refresh_from_db()

    def deliver_until(self, index, condition):
        for _ in range(120):
            if condition():
                return
            self.deliver(index)
        self.fail(f"Index did not reach the expected state ({index.status}).")

    def test_switch_retires_builtin_without_changing_external_approval(self):
        case = Case.objects.create(
            name="Synthetic built-in case",
            owner=self.owner,
            external_ai_enabled=True,
            external_analysis_approval={"hosted_search": cloudflare.destination()},
        )
        with self.settings(PANDECT_CLOUDFLARE_SEARCH=CONFIG):
            builtin = lifecycle.case_setting_changed(case)
        revision, approval = case.external_ai_revision, case.external_analysis_approval
        self.assertEqual(builtin.r2_bucket, "")
        self.assertEqual(lifecycle.case_setting_changed(case).pk, builtin.pk)
        self.assertTrue(prepare_case_search(case, self.owner, use_r2=True))

        case.refresh_from_db()
        builtin.refresh_from_db()
        replacement = HostedSearchIndex.objects.get(case_key=case.pk, retired=False)
        self.assertEqual(case.external_ai_revision, revision)
        self.assertEqual(case.external_analysis_approval, approval)
        self.assertEqual(replacement.revision, revision)
        self.assertEqual(replacement.r2_bucket, "openpandect")
        self.assertNotEqual(replacement.instance, builtin.instance)
        self.assertTrue(builtin.retired)
        self.assertEqual(builtin.status, "queued")
        self.client.force_login(self.owner)
        response = self.client.get(reverse("cases:case_settings", args=[case.pk]))
        self.assertContains(response, "Search passages are staged")
        self.assertContains(response, "<strong>openpandect</strong>", html=True)

    def test_bulk_add_remove_and_case_isolation_through_worker_and_search(self):
        case, index = self.case_index("Synthetic case A")
        other_case, other = self.case_index("Synthetic case B")
        originals = self.evidence(case, "synthetic-a", 75)
        self.evidence(other_case, "synthetic-b", 2)

        self.provider.hold_jobs = True
        self.deliver(index)
        instance = self.provider.instances[index.instance]
        self.assertIs(instance["paused"], True)
        instance["paused"] = False
        with patch.object(r2_reconciliation, "PUT_PAGE", 64):
            self.deliver_until(index, lambda: len(self.bucket.objects) > 1)
        self.assertIs(instance["paused"], True)
        self.assertLess(len(self.bucket.put_keys), len(originals))
        # A long upload backlog should not force a sync between write deliveries.
        index.r2_sync["staged_at"] = (timezone.now() - timedelta(hours=1)).isoformat()
        index.save(update_fields=["r2_sync"])
        self.deliver_until(index, lambda: bool(self.provider.jobs.get(index.instance)))
        self.assertIs(instance["paused"], False)
        self.assertEqual(len(self.bucket.objects) - 1, len(originals))
        self.assertEqual(
            self.receipts(index).filter(status="poll").count(), len(originals)
        )
        self.assertEqual(self.receipts(index).filter(status="completed").count(), 0)
        self.assertEqual(self.provider.indexed_objects[index.instance], {})
        self.provider.hold_jobs = False
        self.deliver_until(index, lambda: index.status == "ready")
        self.deliver_until(other, lambda: other.status == "ready")
        self.assertIs(instance["paused"], True)
        self.assertEqual(
            self.receipts(index).filter(status="completed").count(), len(originals)
        )
        self.assertEqual(len(self.provider.jobs[index.instance]), 1)
        self.assertEqual(len(self.provider.jobs[other.instance]), 1)
        self.assertIn(index.instance, self.provider.unfiltered_inventory_reads)
        self.assertNotIn(other.instance, self.provider.unfiltered_inventory_reads)

        foreign_key, foreign = next(
            iter(self.provider.indexed_objects[other.instance].items())
        )
        self.provider.foreign_match = {
            "item": {"key": foreign_key},
            "text": foreign["Body"].decode(),
        }
        self.assertTrue(hosted.hits(case, self.owner, "synthetic-a"))
        self.assertEqual(hosted.hits(case, self.owner, "synthetic-b"), [])
        self.assertTrue(hosted.hits(other_case, self.owner, "synthetic-b"))

        set_evidence_archive(
            self.owner, case.pk, "text", originals[0].pk, archived=True
        )
        self.assertEqual(hosted.hits(case, self.owner, originals[0].body), [])
        self.assertTrue(hosted.hits(case, self.owner, originals[-1].body))
        TextEvidence.objects.filter(
            case=case, pk__in=[original.pk for original in originals[1:]]
        ).delete()
        self.provider.hold_jobs = True
        self.deliver_until(index, lambda: len(self.provider.jobs[index.instance]) == 2)
        self.assertTrue(self.receipts(index).exists())
        self.assertEqual(
            len(self.provider.indexed_objects[index.instance]), len(originals)
        )
        delete_limit = r2_reconciliation.SYNC_CHANGE_LIMIT
        self.assertEqual(
            [len(batch) for batch in self.bucket.deleted_batches], [delete_limit]
        )
        self.assertTrue(
            all(
                key.startswith(r2.prefix(index))
                for batch in self.bucket.deleted_batches
                for key in batch
            )
        )
        self.provider.hold_jobs = False
        self.provider.hold_inventory = True
        self.deliver(index)
        self.assertEqual(index.status, "queued")
        self.assertEqual(self.receipts(index).count(), len(originals))
        self.provider.refresh_inventory(index.instance)
        self.provider.hold_inventory = False
        self.deliver_until(index, lambda: index.status == "ready")
        self.assertIs(instance["paused"], True)
        self.assertFalse(self.receipts(index).exists())
        self.assertEqual(
            len(self.provider.jobs[index.instance]),
            1 + ceil(len(originals) / delete_limit),
        )
        self.assertEqual(self.provider.indexed_objects[index.instance], {})
        self.assertEqual(len(self.provider.indexed_objects[other.instance]), 2)
        self.assertIn("evidence/synthetic-original.txt", self.bucket.objects)

        # Simulate an inventory that takes more pages than this delta has keys.
        # Exact verification resumes across deliveries without scanning the case.
        self.provider.hold_inventory = False
        self.evidence(other_case, "synthetic-b-later", 9)
        other.refresh_from_db()
        with patch.object(cloudflare, "INVENTORY_PAGE_SIZE", 1):
            self.provider.hold_jobs = True
            self.deliver_until(
                other, lambda: len(self.provider.jobs[other.instance]) == 2
            )
            self.assertTrue(hosted.hits(other_case, self.owner, "synthetic-b"))
            self.assertIs(self.provider.instances[other.instance]["paused"], False)
            self.provider.hold_jobs = False
            self.deliver_until(other, lambda: other.status == "ready")
        self.assertIs(self.provider.instances[other.instance]["paused"], True)
        self.assertEqual(self.receipts(other).filter(status="completed").count(), 11)
        self.assertNotIn(other.instance, self.provider.unfiltered_inventory_reads)

    def test_one_early_sync_then_all_remaining_uploads_share_a_job(self):
        case, index = self.case_index("Synthetic initial discovery")
        self.evidence(case, "synthetic-discovery", 37)
        with (
            patch.object(r2_reconciliation, "PUT_PAGE", 6),
            patch.object(r2_reconciliation, "FIRST_SYNC_SIZE", 12),
        ):
            self.deliver_until(index, lambda: "job" in index.r2_sync)
            self.assertEqual(len(self.bucket.put_keys), 12)
            self.deliver_until(
                index, lambda: len(self.provider.jobs[index.instance]) == 2
            )
            self.assertEqual(
                self.receipts(index).filter(status="completed").count(), 12
            )
            self.assertEqual(len(self.bucket.put_keys), 37)
            self.deliver_until(index, lambda: index.status == "ready")
        self.assertEqual(len(self.provider.jobs[index.instance]), 2)
        self.assertEqual(self.receipts(index).filter(status="completed").count(), 37)

    def test_bulk_job_exposes_verified_pages_while_other_items_are_running(self):
        case, index = self.case_index("Synthetic progressive indexing")
        self.evidence(case, "synthetic-progressive", 17)
        self.provider.hold_jobs = True
        self.deliver_until(index, lambda: "job" in index.r2_sync)
        self.provider.refresh_inventory(index.instance)
        receipts = self.receipts(index).order_by("pk")
        first = receipts.first()
        running_key = r2.key(index, first.filename)
        self.provider.item_overrides[running_key] = {"status": "running"}

        with patch.object(cloudflare, "INVENTORY_PAGE_SIZE", 4):
            self.deliver_until(
                index, lambda: receipts.filter(status="completed").exists()
            )
            # A large sync may run for hours while still making verified progress.
            old = (timezone.now() - timedelta(hours=2)).isoformat()
            index.r2_sync.update(job_at=old, started_at=old)
            index.save(update_fields=["r2_sync"])
            self.deliver_until(
                index, lambda: receipts.filter(status="completed").count() == 16
            )
            self.assertEqual(index.status, "queued")
            self.assertEqual(self.provider.cancelled_jobs, [])
            self.assertEqual(receipts.get(status="poll"), first)
            hits = hosted.hits(case, self.owner, "synthetic-progressive", limit=20)
            self.assertEqual(len(hits), 16)
            self.assertNotIn(
                str(first.source.source_key),
                [found.locator["pk"] for found, _, _ in hits],
            )

            del self.provider.item_overrides[running_key]
            self.provider.hold_jobs = False
            self.deliver_until(index, lambda: index.status == "ready")
        self.assertEqual(receipts.filter(status="completed").count(), 17)
        self.assertEqual(len(self.provider.jobs[index.instance]), 1)

    def test_bulk_sync_verifies_later_pages_before_rescanning_throttled_keys(self):
        case, index = self.case_index("Synthetic bulk rate limit")
        self.evidence(case, "synthetic-bulk-throttle", 17)
        self.deliver_until(index, lambda: "job" in index.r2_sync)
        receipts = self.receipts(index).order_by("pk")
        first = receipts.first()
        key = r2.key(index, first.filename)
        self.provider.item_overrides[key] = {
            "status": "skipped",
            "error": "vectorize_rate_limited",
        }
        with patch.object(cloudflare, "INVENTORY_PAGE_SIZE", 4):
            self.deliver_until(
                index, lambda: receipts.filter(status="completed").count() == 16
            )
            self.assertEqual(receipts.get(status="poll"), first)
            index.r2_sync["repair_at"] = timezone.now().isoformat()
            index.save(update_fields=["r2_sync"])
            self.deliver_until(index, lambda: "source_retry_at" in index.r2_sync)
            self.assertEqual(len(self.provider.jobs[index.instance]), 1)
            del self.provider.item_overrides[key]
            index.r2_sync["source_retry_at"] = timezone.now().isoformat()
            index.save(update_fields=["r2_sync"])
            self.deliver_until(index, lambda: index.status == "ready")

        self.assertEqual(receipts.filter(status="completed").count(), 17)
        self.assertEqual(len(self.provider.jobs[index.instance]), 2)
        self.assertEqual(len(self.bucket.put_keys), 17)
        self.assertEqual(self.provider.retried_item_keys, [])

    def test_retrying_the_final_pause_preserves_a_verified_inventory(self):
        case, index = self.case_index("Synthetic final pause")
        self.evidence(case, "synthetic-pause", 17)
        self.deliver_until(index, lambda: "job" in index.r2_sync)
        with patch.object(cloudflare, "INVENTORY_PAGE_SIZE", 4):
            with patch.object(
                cloudflare,
                "pause_r2_instance",
                side_effect=HostedSearchError("search_unavailable"),
            ):
                self.deliver_until(
                    index, lambda: index.error_code == "search_unavailable"
                )
            self.assertFalse(self.provider.instances[index.instance]["paused"])
            self.deliver_until(index, lambda: index.status == "ready")
        self.assertTrue(self.provider.instances[index.instance]["paused"])
        self.assertEqual(
            self.provider.unfiltered_inventory_reads.count(index.instance), 5
        )
        self.assertEqual(self.receipts(index).filter(status="completed").count(), 17)

    def test_final_scan_retracts_and_repairs_a_retryable_early_result(self):
        case, index = self.case_index("Synthetic early retry")
        self.evidence(case, "synthetic-early-retry", 17)
        self.provider.hold_jobs = True
        self.deliver_until(index, lambda: "job" in index.r2_sync)
        self.provider.refresh_inventory(index.instance)
        self.deliver(index)
        item = self.receipts(index).filter(status="completed").first()
        key = r2.key(index, item.filename)
        self.provider.item_overrides[key] = {
            "status": "error",
            "error": "vectorize_ingestion_timeout",
        }
        self.provider.hold_jobs = False
        self.deliver(index)
        item.refresh_from_db()
        self.assertEqual(item.status, "poll")
        index.r2_sync["repair_at"] = timezone.now().isoformat()
        index.save(update_fields=["r2_sync"])
        self.deliver_until(index, lambda: index.status == "ready")
        self.assertEqual(self.provider.retried_item_keys, [key])
        self.assertEqual(self.receipts(index).filter(status="completed").count(), 17)

    def test_repeated_throttled_key_cannot_hide_an_exact_retry(self):
        case, index = self.case_index("Synthetic shifted inventory")
        self.evidence(case, "synthetic-shift", 17)
        self.deliver_until(index, lambda: "job" in index.r2_sync)
        first, *_, last = sorted(self.bucket.put_keys)
        self.provider.item_overrides[first] = {
            "status": "skipped",
            "error": "vectorize_rate_limited",
        }
        self.provider.item_overrides[last] = {
            "status": "error",
            "error": "vectorize_ingestion_timeout",
        }
        with patch.object(cloudflare, "INVENTORY_PAGE_SIZE", 16):
            self.deliver(index)
            rows, total = cloudflare.inventory_page(index, 1)
            index.r2_sync["repair_at"] = timezone.now().isoformat()
            index.save(update_fields=["r2_sync"])
            # The last page repeats the throttle instead of listing the timeout.
            with patch.object(
                cloudflare, "inventory_page", return_value=(rows[:1], total)
            ):
                self.deliver(index)
        self.assertEqual(self.provider.retried_item_keys, [last])
        self.assertIn("source_retry_at", index.r2_sync)

    def test_final_scan_rechecks_metadata_of_early_results(self):
        case, index = self.case_index("Synthetic metadata drift")
        self.evidence(case, "synthetic-metadata", 17)
        self.provider.hold_jobs = True
        self.deliver_until(index, lambda: "job" in index.r2_sync)
        self.provider.refresh_inventory(index.instance)
        self.deliver(index)
        item = self.receipts(index).filter(status="completed").first()
        key = r2.key(index, item.filename)
        self.provider.item_overrides[key] = {"file_size": 0}
        self.provider.hold_jobs = False
        self.deliver(index)
        self.assertEqual(index.error_code, "search_inventory_changed")
        self.assertEqual(index.status, "queued")
        del self.provider.item_overrides[key]
        self.deliver_until(index, lambda: index.status == "ready")

    def test_bulk_recheck_removes_multiple_pages_of_signed_orphans_before_sync(self):
        case, index = self.case_index("Synthetic orphan recovery")
        self.evidence(case, "synthetic-orphans", 17)
        self.deliver_until(index, lambda: index.status == "ready")
        original_keys = set(self.bucket.objects)
        for _ in range(19):
            self.bucket.objects[r2.key(index, receipt_filename(index))] = {
                "Body": b"orphan",
                "Metadata": {},
            }
        self.assertTrue(recheck_case_search(case, self.owner, index.pk))
        lifecycle.sync_index.call(str(index.pk), str(index.token))
        index.refresh_from_db()
        with patch.object(r2, "BATCH_LIMIT", 18):
            self.deliver_until(index, lambda: index.status == "ready")
        self.assertEqual(set(self.bucket.objects), original_keys)
        self.assertEqual(len(self.provider.jobs[index.instance]), 2)
        self.assertIsNotNone(index.recheck.rechecked_at)

    def test_parallel_writes_account_for_attempts_and_retry_only_failed_keys(self):
        case, index = self.case_index("Synthetic parallel writes")
        self.evidence(case, "synthetic-parallel", 2 * r2.WRITE_WORKERS)
        self.deliver_until(index, lambda: "staging" in index.r2_sync)
        receipts = self.receipts(index)
        failed_key = r2.key(index, receipts.first().filename)
        put = self.bucket.put_object
        # Two waves must run concurrently, including the wave with a failure.
        wave = Barrier(r2.WRITE_WORKERS, timeout=20)

        def put_in_parallel(**kwargs):
            wave.wait()
            if kwargs["Key"] == failed_key:
                raise OSError("Synthetic failure")
            return put(**kwargs)

        with patch.object(self.bucket, "put_object", put_in_parallel):
            self.deliver(index)
        self.assertEqual(index.error_code, "search_unavailable")
        self.assertEqual(receipts.filter(status="queued").count(), 1)
        self.assertEqual(
            receipts.filter(status="poll").count(), 2 * r2.WRITE_WORKERS - 1
        )
        usage = GatewayRequest.objects.filter(case=case, operation="search_index")
        self.assertEqual(usage.filter(status="search_unavailable").count(), 1)
        self.assertEqual(
            usage.filter(status="complete").count(), len(self.bucket.put_keys)
        )
        self.deliver(index)
        self.assertNotIn("staging", index.r2_sync)
        self.assertEqual(self.bucket.put_keys[-1], failed_key)
        self.assertEqual(len(set(self.bucket.put_keys)), receipts.count())
        self.assertEqual(len(self.bucket.put_keys), receipts.count())
        self.assertCountEqual(
            usage.filter(status="complete").values_list("request_bytes", flat=True),
            [len(self.bucket.objects[key]["Body"]) for key in self.bucket.put_keys],
        )

    def test_failed_staging_accounting_retries_without_repeating_the_upload(self):
        case, index = self.case_index("Synthetic staging accounting")
        self.evidence(case, "synthetic-accounting", 2)
        self.deliver_until(index, lambda: "staging" in index.r2_sync)
        with (
            patch("core.celery_tasks.send_task_delivery") as publish,
            patch.object(
                cloudflare, "record_usage_batch", side_effect=OperationalError
            ),
            self.assertLogs("pandect.providers", "WARNING"),
        ):
            self.deliver(index)
        self.assertCountEqual(
            [call.args[0].task_path for call in publish.call_args_list],
            [lifecycle.sync_index.module_path, lifecycle.retry_usage.module_path],
        )
        retry = TaskDelivery.objects.get(task_path=lifecycle.retry_usage.module_path)
        self.assertEqual(GatewayRequest.objects.filter(case=case).count(), 0)
        self.assertTrue(execute_delivery(retry.pk))
        self.assertEqual(GatewayRequest.objects.filter(case=case).count(), 2)
        self.assertEqual(len(self.bucket.put_keys), 2)

    def test_slow_preparation_yields_after_one_window_without_losing_progress(self):
        case, index = self.case_index("Synthetic slow file checks")
        self.evidence(case, "synthetic-slow-prep", 3)
        with patch.object(lifecycle, "PREPARE_SECONDS", 0):
            self.deliver_until(index, lambda: self.receipts(index).exists())
            self.assertEqual(self.receipts(index).count(), 1)
        self.deliver_until(index, lambda: index.status == "ready")
        self.assertEqual(len(self.bucket.put_keys), 3)
        self.assertEqual(self.receipts(index).filter(status="completed").count(), 3)

    def test_thread_connection_loss_keeps_confirmed_writes(self):
        case, index = self.case_index("Synthetic disconnected thread")
        self.evidence(case, "synthetic-db-retry", 3)
        self.deliver_until(index, lambda: "staging" in index.r2_sync)
        check = cloudflare.check_external_services

        def disconnect_on_second_write(target):
            if len(self.bucket.put_keys) == 1:
                raise OperationalError("Synthetic connection lost")
            return check(target)

        with (
            patch.object(r2, "WRITE_WORKERS", 1),
            patch.object(
                cloudflare, "check_external_services", disconnect_on_second_write
            ),
        ):
            self.deliver(index)
        self.assertEqual(index.error_code, "search_unavailable")
        self.assertEqual(self.receipts(index).filter(status="poll").count(), 1)
        usage = GatewayRequest.objects.filter(case=case, operation="search_index")
        self.assertEqual(usage.count(), 1)
        self.deliver(index)
        self.assertEqual(self.receipts(index).filter(status="poll").count(), 3)
        self.assertEqual(len(self.bucket.put_keys), 3)
        self.assertEqual(usage.count(), 3)

    def test_worker_replays_only_committed_staging_after_a_lost_write_response(self):
        case, index = self.case_index("Synthetic staging reservation")
        self.evidence(case, "synthetic-earlier", 16)
        self.deliver_until(index, lambda: len(self.bucket.put_keys) == 16)
        earlier_keys = list(self.bucket.put_keys)
        (reserved,) = self.evidence(case, "synthetic-reserved", 1)
        self.deliver_until(index, lambda: "staging" in index.r2_sync)
        item = self.receipts(index).get(source__source_key=reserved.pk)
        key = r2.key(index, item.filename)
        reservation = {"operation": "put", "keys": [str(item.pk)]}
        self.assertEqual(index.r2_sync["staging"], reservation)
        self.assertEqual(self.bucket.put_keys, earlier_keys)
        put_object = self.bucket.put_object

        def write_with_one_lost_response(**kwargs):
            state = HostedSearchIndex.objects.get(pk=index.pk).r2_sync
            self.assertEqual(state["staging"], reservation)
            self.assertEqual(kwargs["Key"], key)
            result = put_object(**kwargs)
            if len(self.bucket.put_keys) == len(earlier_keys) + 1:
                raise OSError("Synthetic response lost after writing the object")
            return result

        with patch.object(self.bucket, "put_object", write_with_one_lost_response):
            self.deliver(index)
            self.assertEqual(index.error_code, "search_unavailable")
            self.assertEqual(index.r2_sync["staging"], reservation)
            self.evidence(case, "synthetic-arrived-later", 1)
            self.deliver(index)

        self.assertEqual(self.bucket.put_keys, [*earlier_keys, key, key])
        self.assertEqual(index.r2_sync["staged"], 17)
        self.assertNotIn("staging", index.r2_sync)
        self.deliver_until(index, lambda: index.status == "ready")
        self.assertTrue(
            self.receipts(index).filter(pk=item.pk, status="completed").exists()
        )
        self.assertEqual(self.receipts(index).filter(status="completed").count(), 18)
        self.assertEqual(len(self.provider.jobs[index.instance]), 1)

    def test_full_recheck_waits_for_the_existing_staged_batch(self):
        case, index = self.case_index("Synthetic pending recheck")
        self.evidence(case, "synthetic-first-batch", 1)
        self.deliver_until(index, lambda: bool(self.bucket.put_keys))
        first = self.receipts(index).get(status="poll")
        first_key = r2.key(index, first.filename)
        self.assertEqual(index.r2_sync["staged"], 1)
        self.assertNotIn("batch", index.r2_sync)
        self.evidence(case, "synthetic-after-stage", 2)
        self.assertTrue(recheck_case_search(case, self.owner, index.pk))

        self.provider.hold_jobs = True
        self.deliver_until(index, lambda: bool(self.provider.jobs.get(index.instance)))
        self.assertEqual(self.bucket.put_keys, [first_key])
        self.assertEqual(index.r2_sync["staged"], 1)
        self.assertEqual(index.recheck.page, 0)
        self.assertIsNone(index.recheck.rechecked_at)

        self.provider.hold_jobs = False
        self.deliver_until(index, lambda: not index.r2_sync)
        first.refresh_from_db()
        self.assertEqual(first.status, "completed")
        self.assertEqual(index.recheck.page, 0)
        self.assertEqual(
            set(self.provider.indexed_objects[index.instance]), {first_key}
        )

        self.deliver_until(index, lambda: index.status == "ready")
        self.assertEqual(self.receipts(index).filter(status="completed").count(), 3)
        self.assertIsNone(index.recheck.page)
        self.assertIsNotNone(index.recheck.rechecked_at)

    def test_worker_recovers_lost_job_acknowledgement(self):
        case, index = self.case_index("Synthetic acknowledgement case")
        (original,) = self.evidence(case, "synthetic-retry", 1)
        retry_at = timezone.now() + timedelta(minutes=10)
        self.provider.throttle_next_job_at = retry_at
        self.provider.lose_next_job_response = True
        self.deliver_until(index, lambda: index.error_code == "search_rate_limit")
        self.assertEqual(self.provider.jobs[index.instance], {})
        retry = TaskDelivery.objects.get(
            task_path=lifecycle.sync_index.module_path,
            args_kwargs__args=[str(index.pk), str(index.token)],
        )
        self.assertGreaterEqual(retry.run_after, retry_at)

        self.deliver_until(index, lambda: bool(self.provider.response_lost))
        self.assertEqual(self.receipts(index).filter(status="completed").count(), 0)
        self.deliver_until(index, lambda: index.status == "ready")
        self.assertEqual(len(self.provider.jobs[index.instance]), 1)
        self.assertEqual(self.receipts(index).filter(status="completed").count(), 1)

        set_evidence_archive(self.owner, case.pk, "text", original.pk, archived=True)
        index.refresh_from_db()
        self.deliver_until(index, lambda: index.status == "ready")
        self.assertFalse(self.receipts(index).exists())
        self.assertEqual(self.provider.indexed_objects[index.instance], {})
        self.assertNotIn(index.instance, self.provider.unfiltered_inventory_reads)

    def test_worker_defers_unrelated_source_jobs_before_and_during_creation(self):
        case, index = self.case_index("Synthetic bootstrap job")
        (original,) = self.evidence(case, "synthetic-bootstrap", 1)
        self.deliver(index)
        bootstrap = {
            "id": "scheduled-bootstrap",
            "source": "schedule",
            "description": "Initial indexing",
            "started_at": SYNTHETIC_JOB_TIME,
        }
        jobs = self.provider.jobs[index.instance]
        jobs[bootstrap["id"]] = bootstrap
        started = timezone.now()

        self.deliver_until(index, lambda: index.error_code == "search_rate_limit")
        batch = index.r2_sync["batch"]
        self.assertNotIn("job", index.r2_sync)
        self.assertEqual(list(jobs.values()), [bootstrap])
        retry = TaskDelivery.objects.get(
            task_path=lifecycle.sync_index.module_path,
            args_kwargs__args=[str(index.pk), str(index.token)],
        )
        self.assertGreaterEqual(retry.run_after, started + timedelta(seconds=30))

        bootstrap["ended_at"] = SYNTHETIC_JOB_TIME
        raced = bootstrap | {"id": "new-scheduled-job", "ended_at": None}
        self.provider.next_job_result = raced
        self.deliver(index)
        self.assertEqual(list(jobs.values()), [bootstrap, raced])
        self.assertEqual(index.error_code, "search_rate_limit")
        self.assertEqual(index.r2_sync["batch"], batch)
        self.assertNotIn("job", index.r2_sync)
        self.assertEqual(self.provider.cancelled_jobs, [])

        raced["ended_at"] = SYNTHETIC_JOB_TIME
        self.deliver_until(index, lambda: index.status == "ready")

        owned = [job for job in jobs.values() if job["source"] == "user"]
        self.assertEqual([job["description"] for job in owned], [f"pandect:{batch}"])
        receipt = self.receipts(index).get(status="completed")
        self.assertEqual(self.bucket.put_keys, [r2.key(index, receipt.filename)])
        self.assertEqual(self.provider.cancelled_jobs, [])
        self.assertTrue(hosted.hits(case, self.owner, original.body))

    def test_vectorize_rate_limits_share_one_delayed_rescan(self):
        case, index = self.case_index("Synthetic Vectorize rate limit")
        failed, throttled, peer = self.evidence(case, "synthetic-vectorize", 3)
        self.deliver_until(index, lambda: bool(self.provider.jobs.get(index.instance)))
        batch = index.r2_sync["batch"]
        started_at = index.r2_sync["started_at"]
        failed_item = self.receipts(index).get(source__source_key=failed.pk)
        throttled_item = self.receipts(index).get(source__source_key=throttled.pk)
        peer_item = self.receipts(index).get(source__source_key=peer.pk)
        failed_key = r2.key(index, failed_item.filename)
        throttled_key = r2.key(index, throttled_item.filename)
        peer_key = r2.key(index, peer_item.filename)
        self.provider.item_overrides[failed_key] = {
            "status": "skipped",
            "error": "vectorize_rate_limited: synthetic provider throttle",
        }
        self.provider.item_overrides[throttled_key] = {
            "status": "error",
            "error": {"code": "vectorize_rate_limited"},
        }

        self.deliver_until(
            index,
            lambda: (
                self.receipts(index)
                .filter(pk=peer_item.pk, status="completed")
                .exists()
            ),
        )
        self.assertTrue(hosted.hits(case, self.owner, peer.body))
        self.assertEqual(hosted.hits(case, self.owner, failed.body), [])
        self.assertEqual(self.provider.retried_item_keys, [])
        self.assertGreater(
            datetime.fromisoformat(index.r2_sync["repair_at"]), timezone.now()
        )

        index.r2_sync["repair_at"] = timezone.now().isoformat()
        index.save(update_fields=["r2_sync"])
        with patch.object(r2_reconciliation, "REPAIR_PAGE", 1):
            self.deliver(index)
            self.assertEqual(index.r2_sync["batch"], batch)
            self.assertIn("repair_cursor", index.r2_sync)
            self.assertEqual(index.r2_sync.get("repair_attempt", 0), 0)
            self.deliver(index)
        self.assertNotEqual(index.r2_sync["batch"], batch)
        self.assertEqual(index.r2_sync["started_at"], started_at)
        self.assertEqual(index.r2_sync["repair_attempt"], 1)
        self.assertEqual(index.r2_sync["staged"], 3)
        self.assertGreater(
            datetime.fromisoformat(index.r2_sync["source_retry_at"]), timezone.now()
        )
        self.deliver(index)
        self.assertEqual(len(self.provider.jobs[index.instance]), 1)

        del self.provider.item_overrides[failed_key]
        del self.provider.item_overrides[throttled_key]
        index.r2_sync["source_retry_at"] = timezone.now().isoformat()
        index.save(update_fields=["r2_sync"])
        self.deliver_until(index, lambda: index.status == "ready")

        self.assertTrue(hosted.hits(case, self.owner, failed.body))
        self.assertEqual(self.provider.retried_item_keys, [])
        self.assertCountEqual(
            self.bucket.put_keys, [failed_key, throttled_key, peer_key]
        )
        self.assertEqual(len(self.provider.jobs[index.instance]), 2)
        self.assertEqual(self.receipts(index).filter(status="completed").count(), 3)

    def test_vectorize_ingestion_timeout_repairs_the_exact_item(self):
        case, index = self.case_index("Synthetic Vectorize ingestion timeout")
        self.evidence(case, "synthetic-vectorize-timeout", 1)
        self.deliver_until(index, lambda: bool(self.provider.jobs.get(index.instance)))
        item = self.receipts(index).get()
        key = r2.key(index, item.filename)
        self.provider.item_overrides[key] = {
            "status": "error",
            "error": "vectorize_ingestion_timeout",
        }

        self.deliver(index)
        index.r2_sync["repair_at"] = timezone.now().isoformat()
        index.save(update_fields=["r2_sync"])
        self.deliver_until(index, lambda: index.status == "ready")

        self.assertEqual(self.provider.retried_item_keys, [key])
        self.assertEqual(self.bucket.put_keys, [key])
        self.assertEqual(len(self.provider.jobs[index.instance]), 1)
        self.assertTrue(
            self.receipts(index).filter(pk=item.pk, status="completed").exists()
        )

    def test_running_job_survives_recent_provider_and_receipt_progress(self):
        case, index = self.case_index("Synthetic active source job")
        running, peer = self.evidence(case, "synthetic-running-progress", 2)
        self.provider.hold_jobs = True
        self.deliver_until(index, lambda: bool(self.provider.jobs.get(index.instance)))
        job_id = index.r2_sync["job"]
        job = self.provider.jobs[index.instance][job_id]
        now = timezone.now()
        window = r2_reconciliation.SYNC_JOB_TIMEOUT
        old = (now - window - timedelta(seconds=1)).isoformat()
        index.r2_sync.update(job_at=old, started_at=old)
        index.save(update_fields=["r2_sync"])
        job["last_seen_at"] = now.strftime("%Y-%m-%d %H:%M:%S")

        self.deliver(index)
        self.assertEqual(self.provider.cancelled_jobs, [])

        running_item = self.receipts(index).get(source__source_key=running.pk)
        self.provider.item_overrides[r2.key(index, running_item.filename)] = {
            "status": "running"
        }
        self.provider.refresh_inventory(index.instance)
        heartbeat_expired = now + window + timedelta(seconds=1)
        with patch.object(timezone, "now", return_value=heartbeat_expired):
            self.deliver(index)
        self.assertEqual(self.provider.cancelled_jobs, [])
        self.assertTrue(
            self.receipts(index)
            .filter(source__source_key=peer.pk, status="completed")
            .exists()
        )
        self.assertTrue(hosted.hits(case, self.owner, peer.body))

        with patch.object(
            timezone,
            "now",
            return_value=heartbeat_expired + window + timedelta(seconds=1),
        ):
            self.deliver(index)
        self.assertEqual(self.provider.cancelled_jobs, [(index.instance, job_id)])

    def test_cancellation_rechecks_heartbeat_but_enforces_maximum_age(self):
        case, index = self.case_index("Synthetic cancellation race")
        self.evidence(case, "synthetic-cancel-race", 1)
        self.provider.hold_jobs = True
        self.deliver_until(index, lambda: bool(self.provider.jobs.get(index.instance)))
        job_id = index.r2_sync["job"]
        job = self.provider.jobs[index.instance][job_id]
        now = timezone.now()
        job_at = now - r2_reconciliation.SYNC_JOB_TIMEOUT - timedelta(seconds=2)
        index.r2_sync.update(job_at=job_at.isoformat(), started_at=job_at.isoformat())
        index.save(update_fields=["r2_sync"])
        status_reads = 0

        def exchange(request, *args, **kwargs):
            nonlocal status_reads
            if request.get_method() == "GET" and urlsplit(
                request.full_url
            ).path.endswith(f"/jobs/{job_id}"):
                status_reads += 1
                if status_reads == 2:
                    job["last_seen_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
            return self.provider.exchange(request, *args, **kwargs)

        with patch.object(cloudflare, "exchange", side_effect=exchange):
            self.deliver(index)
        self.assertEqual(status_reads, 2)
        self.assertEqual(self.provider.cancelled_jobs, [])

        deadline = job_at + r2_reconciliation.SYNC_JOB_MAX_AGE + timedelta(seconds=1)
        job["last_seen_at"] = deadline.strftime("%Y-%m-%d %H:%M:%S")
        with patch.object(timezone, "now", return_value=deadline):
            self.deliver(index)
        self.assertEqual(self.provider.cancelled_jobs, [(index.instance, job_id)])

    def test_stalled_source_job_is_cancelled_and_its_exact_items_are_repaired(self):
        case, index = self.case_index("Synthetic stalled source job")
        removed, peer = self.evidence(case, "synthetic-stall", 2)
        self.deliver_until(index, lambda: index.status == "ready")
        removed_item = self.receipts(index).get(source__source_key=removed.pk)
        peer_item = self.receipts(index).get(source__source_key=peer.pk)
        removed_key = r2.key(index, removed_item.filename)
        peer_key = r2.key(index, peer_item.filename)
        set_evidence_archive(self.owner, case.pk, "text", removed.pk, archived=True)
        (added,) = self.evidence(case, "synthetic-stall-added", 1)
        index.refresh_from_db()
        self.provider.hold_jobs = True
        self.deliver_until(index, lambda: len(self.provider.jobs[index.instance]) == 2)
        stalled_job = next(reversed(self.provider.jobs[index.instance]))
        added_item = self.receipts(index).get(source__source_key=added.pk)
        added_key = r2.key(index, added_item.filename)
        self.provider.indexed_objects[index.instance][added_key] = self.bucket.objects[
            added_key
        ]
        self.provider.item_overrides[added_key] = {"status": "running"}

        with (
            patch.object(r2_reconciliation, "SYNC_JOB_TIMEOUT", timedelta(0)),
            patch.object(r2_reconciliation, "REPAIR_DELAYS", (0, 0, 0)),
        ):
            self.deliver_until(index, lambda: bool(self.provider.cancelled_jobs))
            self.provider.hold_jobs = False
            self.deliver_until(index, lambda: index.status == "ready")

        self.assertEqual(self.provider.cancelled_jobs, [(index.instance, stalled_job)])
        self.assertEqual(self.provider.retried_item_keys, [added_key])
        self.assertEqual(self.provider.deleted_item_keys, [removed_key])
        self.assertIn(removed_key, self.bucket.head_keys)
        self.assertCountEqual(self.bucket.put_keys, [removed_key, peer_key, added_key])
        self.assertEqual(
            set(self.bucket.objects) - {"evidence/synthetic-original.txt"},
            {peer_key, added_key},
        )
        self.assertEqual(
            set(self.provider.indexed_objects[index.instance]), {peer_key, added_key}
        )
        self.assertEqual(self.receipts(index).filter(status="completed").count(), 2)
        self.assertIs(self.provider.instances[index.instance]["paused"], True)

    def test_stale_deleted_item_requires_a_fresh_source_sync_and_exact_absence(self):
        case, index = self.case_index("Synthetic stale deletion")
        removed, peer = self.evidence(case, "synthetic-deletion", 2)
        self.deliver_until(index, lambda: index.status == "ready")
        receipt = self.receipts(index).get(source__source_key=removed.pk)
        removed_key = r2.key(index, receipt.filename)
        set_evidence_archive(self.owner, case.pk, "text", removed.pk, archived=True)
        index.refresh_from_db()
        self.provider.hold_inventory = True
        self.provider.hold_item_deletions = True
        self.deliver_until(index, lambda: len(self.provider.jobs[index.instance]) == 2)
        batch = index.r2_sync["batch"]
        started_at = index.r2_sync["started_at"]
        put_keys = list(self.bucket.put_keys)
        self.assertNotIn(removed_key, self.bucket.objects)
        self.assertIn(removed_key, self.provider.indexed_objects[index.instance])

        self.deliver(index)
        index.r2_sync["repair_at"] = timezone.now().isoformat()
        index.save(update_fields=["r2_sync"])
        self.deliver(index)

        self.assertEqual(self.bucket.head_keys, [removed_key])
        self.assertEqual(self.provider.deleted_item_keys, [removed_key])
        self.assertIn(removed_key, self.provider.indexed_objects[index.instance])
        self.assertTrue(
            self.receipts(index).filter(pk=receipt.pk, r2_removed=True).exists()
        )
        self.assertNotEqual(index.r2_sync["batch"], batch)
        self.assertEqual(index.r2_sync["started_at"], started_at)
        self.assertEqual(index.r2_sync["repair_attempt"], 1)
        self.assertEqual(index.r2_sync["staged"], 1)
        self.assertNotIn("job", index.r2_sync)
        self.assertNotIn("repair_at", index.r2_sync)
        self.assertGreater(
            datetime.fromisoformat(index.r2_sync["source_retry_at"]), timezone.now()
        )
        self.deliver(index)
        self.assertEqual(len(self.provider.jobs[index.instance]), 2)

        self.provider.hold_inventory = False
        index.r2_sync["source_retry_at"] = timezone.now().isoformat()
        index.save(update_fields=["r2_sync"])
        self.deliver(index)
        self.assertEqual(len(self.provider.jobs[index.instance]), 3)
        self.assertEqual(index.r2_sync["repair_attempt"], 1)
        self.assertTrue(self.receipts(index).filter(pk=receipt.pk).exists())
        self.deliver_until(index, lambda: index.status == "ready")

        self.assertNotIn(removed_key, self.provider.indexed_objects[index.instance])
        self.assertFalse(self.receipts(index).filter(pk=receipt.pk).exists())
        self.assertIn((index.instance, receipt.remote_id), self.provider.item_id_reads)
        self.assertEqual(self.bucket.deleted_batches, [[removed_key]])
        self.assertEqual(self.bucket.put_keys, put_keys)
        self.assertTrue(hosted.hits(case, self.owner, peer.body))

    def test_recent_verified_progress_allows_passive_polling_after_repairs(self):
        case, index = self.case_index("Synthetic slow provider progress")
        running, peer = self.evidence(case, "synthetic-progress", 2)
        self.deliver_until(index, lambda: bool(self.provider.jobs.get(index.instance)))
        running_item = self.receipts(index).get(source__source_key=running.pk)
        running_key = r2.key(index, running_item.filename)
        self.provider.item_overrides[running_key] = {"status": "running"}
        self.deliver(index)
        self.assertTrue(hosted.hits(case, self.owner, peer.body))
        self.assertIn("last_progress", index.r2_sync)
        old = timezone.now() - r2_reconciliation.SYNC_JOB_TIMEOUT - timedelta(seconds=1)
        running_item.attempt_started_at = old
        running_item.save(update_fields=["attempt_started_at"])

        for _ in range(len(r2_reconciliation.REPAIR_DELAYS) + 1):
            index.r2_sync["repair_at"] = timezone.now().isoformat()
            index.save(update_fields=["r2_sync"])
            self.deliver(index)
            self.assertEqual(index.r2_sync.get("repair_attempt", 0), 0)
        self.assertEqual(self.provider.retried_item_keys, [])

        index.r2_sync.update(
            repair_attempt=len(r2_reconciliation.REPAIR_DELAYS),
            repair_at=timezone.now().isoformat(),
        )
        index.save(update_fields=["r2_sync"])
        self.deliver(index)
        self.assertEqual(index.status, "queued")
        self.assertEqual(index.error_code, "")
        self.assertEqual(self.provider.retried_item_keys, [])
        self.assertEqual(len(self.provider.jobs[index.instance]), 1)

        index.r2_sync.update(last_progress=old.isoformat(), repair_at=old.isoformat())
        index.failures = len(lifecycle.RETRY_DELAYS)
        index.save(update_fields=["r2_sync", "failures"])
        self.deliver(index)
        self.assertEqual(index.status, "failed")
        self.assertEqual(index.error_code, "search_inventory_changed")
        self.assertEqual(self.provider.retried_item_keys, [])

    def test_cancelled_source_job_rescans_a_staged_key_without_an_index_item(self):
        case, index = self.case_index("Synthetic missing index item")
        (original,) = self.evidence(case, "synthetic-rescan", 1)
        self.provider.hold_jobs = True
        self.provider.lose_next_cancel_response = True
        self.deliver_until(index, lambda: bool(self.provider.jobs.get(index.instance)))
        item = self.receipts(index).get()
        key = r2.key(index, item.filename)
        first_batch = index.r2_sync["batch"]
        first_job = index.r2_sync["job"]
        started_at = (
            timezone.now() - r2_reconciliation.SYNC_JOB_TIMEOUT - timedelta(seconds=1)
        ).isoformat()
        index.r2_sync.update(job_at=started_at, started_at=started_at)
        index.save(update_fields=["r2_sync"])

        self.deliver(index)
        self.assertEqual(index.r2_sync["cancel_attempt"], 1)
        self.assertEqual(index.r2_sync["job"], first_job)
        self.assertGreater(
            datetime.fromisoformat(index.r2_sync["cancel_at"]), timezone.now()
        )
        self.deliver(index)
        self.assertEqual(self.provider.cancelled_jobs, [(index.instance, first_job)])
        self.assertEqual(self.provider.indexed_objects[index.instance], {})
        self.assertIn(key, self.bucket.objects)
        self.assertEqual(self.receipts(index).get().status, "poll")

        index.r2_sync["repair_at"] = timezone.now().isoformat()
        index.save(update_fields=["r2_sync"])
        self.deliver(index)
        self.assertNotEqual(index.r2_sync["batch"], first_batch)
        self.assertEqual(index.r2_sync["started_at"], started_at)
        self.assertEqual(index.r2_sync["repair_attempt"], 1)
        self.assertGreater(
            datetime.fromisoformat(index.r2_sync["source_retry_at"]), timezone.now()
        )
        self.deliver(index)
        self.assertEqual(list(self.provider.jobs[index.instance]), [first_job])

        self.provider.hold_jobs = False
        index.r2_sync["source_retry_at"] = timezone.now().isoformat()
        index.save(update_fields=["r2_sync"])
        self.deliver_until(index, lambda: index.status == "ready")

        item.refresh_from_db()
        self.assertEqual(item.status, "completed")
        self.assertEqual(set(self.provider.indexed_objects[index.instance]), {key})
        self.assertEqual(len(self.provider.jobs[index.instance]), 2)
        self.assertEqual(self.provider.retried_item_keys, [])
        self.assertEqual(self.bucket.put_keys, [key])
        self.assertTrue(hosted.hits(case, self.owner, original.body))

    def test_resume_restores_missing_staged_object_and_removes_signed_orphan(self):
        case, index = self.case_index("Synthetic stalled case")
        self.evidence(case, "synthetic-drift", 1)
        self.deliver_until(index, lambda: bool(self.provider.jobs.get(index.instance)))
        item = self.receipts(index).get()
        self.assertEqual(item.status, "poll")
        retained_key = r2.key(index, item.filename)
        orphan_key = r2.key(index, receipt_filename(index))
        self.bucket.objects[orphan_key] = self.bucket.objects.pop(retained_key)
        self.deliver(index)
        index.r2_sync["started_at"] = (timezone.now() - timedelta(days=2)).isoformat()
        index.failures = len(lifecycle.RETRY_DELAYS)
        index.save(update_fields=["r2_sync", "failures"])
        self.deliver(index)
        self.assertEqual(index.status, "failed")
        self.assertEqual(index.error_code, "search_inventory_changed")
        self.assertTrue(resume_case_search(case, self.owner))
        index.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(item.status, "recover")
        self.assertEqual(index.r2_sync, {})

        self.deliver_until(index, lambda: index.status == "ready")

        self.assertIn(retained_key, self.bucket.objects)
        self.assertNotIn(orphan_key, self.bucket.objects)
        self.assertEqual(
            set(self.provider.indexed_objects[index.instance]), {retained_key}
        )
        self.assertIsNotNone(index.recheck.rechecked_at)
