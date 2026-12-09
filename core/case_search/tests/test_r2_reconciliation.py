import json
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from cases.models import Case
from core.case_search import cloudflare, hosted, lifecycle, r2
from core.case_search.cloudflare import HostedSearchError
from core.case_search.indexing import prepare_case_search, resume_case_search
from core.case_search.receipt_keys import receipt_signature
from core.case_search.tests.fixtures import CONFIG
from core.evidence.retention import set_evidence_archive
from core.models import HostedSearchIndex, HostedSearchItem
from text.models import TextEvidence

R2_CONFIG = CONFIG | {
    "r2_bucket": "openpandect",
    "r2_access_key": "synthetic-r2-key",
    "r2_secret_key": "synthetic-r2-secret",
    "r2_token_id": "46adf2c0-30ab-4c39-93be-75c86068dc19",
}


def receipt_filename(index):
    item_id = uuid4().hex
    return f"{item_id}-{receipt_signature(index, item_id)}.txt"


class SyntheticBucket:
    def __init__(self):
        self.objects = {"evidence/synthetic-original.txt": {"Body": b"Original"}}
        self.deleted_batches = []

    def put_object(self, *, Bucket, Key, **fields):
        assert Bucket == "openpandect"
        self.objects[Key] = fields
        return {}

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
        self.enterContext(self.settings(PANDECT_CLOUDFLARE_SEARCH=R2_CONFIG))
        self.enterContext(patch.object(cloudflare, "check_external_services"))
        self.enterContext(patch.object(r2.transaction, "on_commit"))
        self.enterContext(patch.object(r2, "_client", return_value=self.bucket))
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


class SyntheticSearchProvider:
    """Copy a case prefix into AI Search only when its held job finishes."""

    def __init__(self, bucket):
        self.bucket = bucket
        self.instances = {}
        self.jobs = {}
        self.indexed_objects = {}
        self.unfiltered_inventory_reads = []
        self.hold_jobs = False
        self.hold_inventory = False
        self.response_lost = set()
        self.lose_next_job_response = False
        self.foreign_match = None

    @staticmethod
    def response(result, **fields):
        return {"success": True, "result": result, **fields}, 200

    def refresh_inventory(self, index_id):
        prefix = self.instances[index_id]["source_params"]["prefix"]
        self.indexed_objects[index_id] = {
            key: fields
            for key, fields in self.bucket.objects.items()
            if key.startswith(prefix)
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
            assert self.instances[index_id]["paused"] is True
            job_id = uuid4().hex
            self.jobs[index_id][job_id] = {
                "id": job_id,
                "source": "user",
                "description": body["description"],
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
            if not self.hold_jobs and not job.get("ended_at"):
                if not self.hold_inventory:
                    self.refresh_inventory(index_id)
                job["ended_at"] = timezone.now().isoformat()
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
        if resource[0] == "items" and len(resource) == 2 and method == "GET":
            for key, fields in self.indexed_objects[index_id].items():
                row = self.item_row(key, fields)
                if row["id"] == resource[1]:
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

    @staticmethod
    def item_row(key, fields):
        return {
            "id": key.rsplit("/", 1)[1][:32],
            "key": key,
            "status": "completed",
            "source_id": "r2:openpandect",
            "file_size": len(fields["Body"]),
            "metadata": fields["Metadata"],
        }


class R2IndexReconciliationTests(TransactionTestCase):
    def setUp(self):
        self.enterContext(self.settings(PANDECT_CLOUDFLARE_SEARCH=R2_CONFIG))
        self.bucket = SyntheticBucket()
        self.provider = SyntheticSearchProvider(self.bucket)
        self.enterContext(patch.object(r2, "_client", return_value=self.bucket))
        self.enterContext(patch.object(cloudflare, "exchange", self.provider.exchange))
        budget = self.enterContext(patch.object(cloudflare.rate_limit, "budget"))
        budget.return_value.__enter__.return_value.reserve.return_value = None
        budget.return_value.__enter__.return_value.cooldown.return_value = None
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
        originals = self.evidence(case, "synthetic-a", 55)
        self.evidence(other_case, "synthetic-b", 2)

        self.provider.hold_jobs = True
        self.deliver_until(index, lambda: bool(self.provider.jobs.get(index.instance)))
        self.assertEqual(len(self.bucket.objects) - 1, 55)
        self.assertEqual(self.receipts(index).filter(status="completed").count(), 0)
        self.assertEqual(self.provider.indexed_objects[index.instance], {})
        self.provider.hold_jobs = False
        self.deliver_until(index, lambda: index.status == "ready")
        self.deliver_until(other, lambda: other.status == "ready")
        self.assertEqual(self.receipts(index).filter(status="completed").count(), 55)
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
        self.assertEqual(len(self.provider.indexed_objects[index.instance]), 55)
        self.assertTrue(self.bucket.deleted_batches)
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
        self.assertEqual(self.receipts(index).count(), 55)
        self.provider.refresh_inventory(index.instance)
        self.deliver_until(index, lambda: index.status == "ready")
        self.assertFalse(self.receipts(index).exists())
        self.assertEqual(self.provider.indexed_objects[index.instance], {})
        self.assertEqual(len(self.provider.indexed_objects[other.instance]), 2)
        self.assertIn("evidence/synthetic-original.txt", self.bucket.objects)

        # Simulate an inventory that takes more pages than this delta has keys.
        # Exact verification resumes across deliveries without scanning the case.
        self.provider.hold_inventory = False
        self.evidence(other_case, "synthetic-b-later", 9)
        other.refresh_from_db()
        with patch.object(cloudflare, "INVENTORY_PAGE_SIZE", 1):
            self.deliver_until(other, lambda: other.status == "ready")
        self.assertEqual(self.receipts(other).filter(status="completed").count(), 11)
        self.assertNotIn(other.instance, self.provider.unfiltered_inventory_reads)

    def test_worker_recovers_lost_job_acknowledgement(self):
        case, index = self.case_index("Synthetic acknowledgement case")
        (original,) = self.evidence(case, "synthetic-retry", 1)
        self.provider.lose_next_job_response = True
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
