"""Investigator-confirmed gaps stay separate from later evidence."""

from datetime import UTC, date, datetime
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from django.core.files.base import ContentFile
from django.db import transaction
from django.test import RequestFactory, TestCase, override_settings
from django.urls import resolve, reverse

from cases.deletion import case_deletion_review
from cases.models import CaseMembership, FollowUp, FollowUpChange
from cases.transfer_graph import capture
from cases.transfer_large_records import DiskRecords
from cases.transfer_publication import insert
from cases.transfer_records import GraphError
from cases.transfer_validation import validate
from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.evidence.retention import set_evidence_archive
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from text.models import TextEvidence


def email(case, name, *, reply=True):
    headers = f"Message-ID: <{name}@port.test>\r\n"
    if reply:
        headers += "In-Reply-To: <gate@port.test>\r\n"
    return DocumentEvidence.objects.create(
        case=case,
        uploaded_by=case.owner,
        title=f"{name}.eml",
        file=ContentFile(
            (headers + "\r\nCheck the gate.").encode(), name=f"{name}.eml"
        ),
    )


@override_settings(PANDECT_AIRGAP=True)
class FollowUpTests(EvidenceViewTestMixin, TestCase):
    def link(self, name, *args):
        return reverse("cases:follow_up" + name, args=[self.case.pk, *args])

    def setUp(self):
        super().setUp()
        self.login("editor")
        self.one = email(self.case, "north")
        self.two = email(self.case, "south")
        self.list = self.link("s")
        self.new = self.choose(self.one, self.two)
        self.data = {
            "question": "Find the original gate instruction",
            "gap": "missing",
            "assignee": self.users["owner"].pk,
            "due_on": "2026-12-02",
            "confirm": "on",
            "state": self.client.get(self.new).context["state"],
        }

    def choose(self, *items, task=None):
        picker = (
            self.link("_sources") if not task else self.link("_replacement", task.pk)
        )
        response = self.client.post(
            picker, {"source": [f"document:{item.pk}" for item in items]}
        )
        selected = self.client.get(response.url)
        token = parse_qs(urlsplit(response.url).query)["selection"][0]
        route = self.link("_new") if not task else self.link("_resolve", task.pk)
        self.assertContains(selected, route)
        self.assertNotContains(selected, "Prepare evidence packet")
        return route + "?selection=" + token

    def create(self):
        response = self.client.post(self.new, self.data)
        task = FollowUp.objects.get()
        self.assertRedirects(response, self.link("", task.pk))
        return task, response.url

    def test_one_gap_two_citations_separate_reviewed_later_import(self):
        self.assertFalse(FollowUp.objects.exists())
        self.assertContains(self.client.get(self.new), "north.eml")
        task, detail = self.create()
        self.assertEqual(
            set(task.sources), {f"document:{x.pk}" for x in (self.one, self.two)}
        )
        self.assertRedirects(self.client.post(self.new, self.data), detail)
        initial = task.changes.get()
        self.assertEqual(initial.actor, self.users["editor"])
        self.assertEqual(initial.assignee, self.users["owner"])
        self.assertEqual(initial.due_on, date(2026, 12, 2))
        page = self.client.get(detail)
        self.assertContains(page, "Missing material")
        for doc in (self.one, self.two):
            self.assertContains(page, self.url("detail", doc, kind="document"))
        candidate = email(self.case, "gate", reply=False)
        self.login("owner")
        resolve = self.choose(candidate, task=task)
        review = self.client.get(resolve)
        self.assertContains(review, "gate.eml")
        self.assertContains(review, "north.eml")
        payload = {"state": review.context["state"]}
        self.assertContains(
            self.client.post(resolve, payload), "This field is required"
        )
        self.assertEqual(task.changes.get().status, "open")
        self.assertRedirects(
            self.client.post(resolve, payload | {"confirm": "on"}), detail
        )
        self.assertEqual(
            self.client.post(resolve, payload | {"confirm": "on"}).status_code, 409
        )
        task.refresh_from_db()
        self.assertEqual(len(task.sources), 2)
        change = task.changes.get(number=2)
        self.assertEqual(set(change.sources), {f"document:{candidate.pk}"})
        self.assertEqual(change.actor, self.users["owner"])
        self.assertEqual(change.status, "resolved")
        self.assertNotContains(self.client.get(self.list), task.question)
        self.assertContains(
            self.client.get(self.list, {"status": "resolved"}), task.question
        )
        self.assertContains(self.client.get(detail), "gate.eml")
        self.assertEqual(task.changes.count(), 2)

    def test_picker_redirects_use_the_named_case_routes(self):
        task, _ = self.create()
        for target in (self.link("_sources"), self.link("_replacement", task.pk)):
            with self.subTest(target=target):
                match = resolve(target)
                request = RequestFactory().post(
                    self.list, {"action": "page", "page": "2"}
                )
                request.user = self.users["editor"]
                request.resolver_match = match
                response = match.func(request, **match.kwargs)
                self.assertEqual(response.url, target + "?page=2")

    def test_every_assignment_rechecks_membership_and_stale_submissions(self):
        for role in ("viewer", "outsider"):
            self.client.post(self.new, self.data | {"assignee": self.users[role].pk})
        self.client.post(self.new, self.data | {"confirm": ""})
        self.assertFalse(FollowUp.objects.exists())
        task, url = self.create()
        self.login("owner")
        state = self.client.get(url).context["state"]
        before = case_deletion_review(self.case)[1]
        edit = {"state": state, "assignee": self.users["editor"].pk}
        self.assertRedirects(self.client.post(url, edit), url)
        self.assertNotEqual(before, case_deletion_review(self.case)[1])
        conflict = self.client.post(url, edit)
        self.assertContains(conflict, "Your unsaved changes", status_code=409)
        self.assertNotContains(conflict, 'name="state"', status_code=409)
        self.assertIsNone(task.changes.get(number=2).due_on)
        latest = self.client.get(url).context["state"]
        CaseMembership.objects.filter(user=self.users["editor"]).delete()
        self.assertContains(self.client.get(url), "Needs reassignment")
        self.client.post(url, edit | {"state": latest, "due_on": "2026-10-29"})
        self.assertEqual(task.changes.count(), 2)
        self.login("editor")
        for path in (
            self.list,
            url,
            self.link("_resolve", task.pk),
            self.link("_replacement", task.pk),
            self.new,
        ):
            self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.post(url, edit).status_code, 404)

    def test_overdue_uses_reporting_date_and_keeps_open_as_saved_status(self):
        task, _ = self.create()
        self.case.reporting_timezone = "America/Toronto"
        self.case.save()
        for hour, expected in ((4, False), (5, True)):
            with patch(
                "cases.follow_ups.timezone.now",
                return_value=datetime(2026, 12, 3, hour, tzinfo=UTC),
            ):
                result = self.client.get(self.list, {"status": "overdue"})
                self.assertEqual(task.question in result.text, expected)
                self.assertContains(self.client.get(self.list), task.question)
        self.assertEqual(task.changes.get().status, "open")

    def test_reopen_checks_the_current_review_and_retains_completion_citations(self):
        task, detail = self.create()
        candidate = email(self.case, "gate", reply=False)
        resolve = self.choose(candidate, task=task)
        state = self.client.get(resolve).context["state"]
        payload = {"state": state, "confirm": "on"}
        self.assertEqual(
            self.client.post(self.link("_resolve", task.pk), payload).status_code, 409
        )
        stale = self.client.get(detail).context["state"]
        self.assertRedirects(self.client.post(resolve, payload), detail)
        conflict = self.client.post(
            detail,
            {
                "state": stale,
                "assignee": self.users["editor"].pk,
                "due_on": "2027-11-22",
            },
        )
        self.assertContains(conflict, "Your unsaved changes", status_code=409)
        self.assertContains(conflict, "2027-11-22", status_code=409)
        self.assertNotContains(conflict, "Reopen follow-up", status_code=409)
        self.assertNotContains(conflict, 'name="state"', status_code=409)
        self.assertEqual(task.changes.count(), 2)
        reopened = self.client.post(
            detail,
            {
                "state": self.client.get(detail).context["state"],
                "assignee": self.users["editor"].pk,
            },
        )
        self.assertRedirects(reopened, detail)
        self.assertEqual(self.client.post(resolve, payload).status_code, 409)
        self.assertEqual(task.changes.get(number=3).status, "open")
        self.assertContains(self.client.get(detail), "Review change 2")
        self.assertContains(self.client.get(detail, {"entry": 2}), "gate.eml")
        self.assertEqual(self.client.get(detail, {"entry": 3}).status_code, 404)
        self.assertEqual(task.changes.count(), 3)
        graph, _ = capture(self.case)
        validate(graph)
        with DiskRecords.open(1024**2) as records:
            disk, _ = capture(self.case, records=records)
            validate(disk)
        rows = graph["records"]["cases.followupchange"]
        resolved = next(row for row in rows if row["number"] == 2)
        for field, value in (
            ("number", 1),
            ("number", 4),
            ("due_on", None),
            ("status", "open"),
            ("sources", {"text:" + str(uuid4()): "x" * 64}),
        ):
            before = resolved[field]
            resolved[field] = value
            with self.subTest(field=field, value=value), self.assertRaises(GraphError):
                validate(graph)
            resolved[field] = before

    def test_stale_version_and_stale_candidate_cannot_change_the_gap(self):
        task, detail = self.create()
        candidate = email(self.case, "gate", reply=False)
        resolve = self.choose(candidate, task=task)
        state = self.client.get(resolve).context["state"]
        set_evidence_archive(
            self.users["editor"], self.case.pk, "document", self.one.pk, archived=True
        )
        self.assertEqual(
            self.client.post(resolve, {"state": state, "confirm": "on"}).status_code,
            409,
        )
        state = self.client.get(resolve).context["state"]
        set_evidence_archive(
            self.users["editor"], self.case.pk, "document", candidate.pk, archived=True
        )
        self.assertEqual(
            self.client.post(resolve, {"state": state, "confirm": "on"}).status_code,
            409,
        )
        self.assertEqual(task.changes.get().status, "open")
        self.two.file.storage.delete(self.two.file.name)
        self.assertContains(self.client.get(detail), "Source unavailable", count=2)

    def test_imported_assignment_is_a_historical_identity_and_can_be_reassigned(self):
        task, detail = self.create()
        graph, files = capture(self.case)
        destination = {}
        for row in files:
            key = f"evidence/cases/{self.case.pk}/{row['model']}/{uuid4().hex}"
            path = self.media_root / key
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((self.media_root / row["key"]).read_bytes())
            destination[row["id"]] = key
        self.case.delete()
        with transaction.atomic():
            restored = insert(
                graph, self.users["outsider"], "Recovered case", destination
            )
        self.assertFalse(restored.memberships.exists())
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.login("outsider")
        page = self.client.get(detail)
        self.assertContains(page, "Needs reassignment")
        self.assertContains(page, "editor (imported)")
        self.assertContains(page, "north.eml")
        self.assertRedirects(
            self.client.post(
                detail,
                {"state": page.context["state"], "assignee": self.users["outsider"].pk},
            ),
            detail,
        )
        self.assertTrue(task.changes.get(number=1).assignee.is_historical_actor)
        self.assertEqual(task.changes.get(number=2).actor, self.users["outsider"])

    @override_settings(PANDECT_AIRGAP=False)
    def test_search_keeps_the_handoff_local_and_isolates_packet_actions(self):
        path = self.link("_sources")
        with patch("core.case_search.discovery.related_sources") as external:
            result = self.client.post(
                path, {"action": "filter", "q": "gate", "local_only": "0"}
            )
            self.assertContains(result, "stays local")
            external.assert_not_called()
        token = parse_qs(urlsplit(self.new).query)["selection"][0]
        result = self.client.post(
            path, {"selection": token, "action": "prepare", "title": "Do not disclose"}
        )
        self.assertEqual(urlsplit(result.url).path, path)
        self.assertNotContains(self.client.get(result.url), "Do not disclose")
        self.assertFalse(FollowUp.objects.exists())

    def test_original_reader_keeps_an_edited_version_out_of_a_new_submission(self):
        text = self.text()
        response = self.client.get(self.link("_original", "text", text.pk), follow=True)
        self.assertContains(response, text.title)
        state = response.context["state"]
        TextEvidence.objects.filter(pk=text.pk).update(edited_at=datetime.now(UTC))
        stale = self.client.post(
            response.redirect_chain[-1][0], self.data | {"state": state}
        )
        self.assertContains(stale, "Source unavailable", status_code=409)
        self.assertContains(stale, "Your unsaved changes", status_code=409)
        self.assertNotContains(stale, 'name="state"', status_code=409)
        self.assertFalse(FollowUp.objects.exists())

    def test_read_only_case_access_and_foreign_selections(self):
        task, url = self.create()
        self.login("viewer")
        self.assertContains(self.client.get(url), "south.eml")
        self.assertNotContains(self.client.get(self.list), "New follow-up")
        self.assertEqual(self.client.post(url, self.data).status_code, 403)
        self.assertEqual(self.client.get(self.new).status_code, 403)
        self.assertEqual(
            self.client.get(self.link("_replacement", task.pk)).status_code, 403
        )
        self.login("outsider")
        self.assertEqual(self.client.get(url).status_code, 404)
        self.login("owner")
        self.assertEqual(self.client.get(self.new).status_code, 404)
        foreign = email(self.other_case, "outside")
        self.assertEqual(
            self.client.get(self.link("_original", "document", foreign.pk)).status_code,
            404,
        )
        self.assertEqual(self.client.get(self.link("", uuid4())).status_code, 404)
        self.assertEqual(task.changes.count(), 1)

    def test_archive_blocks_creation_then_leaves_coverage_for_remaining_source(self):
        task, url = self.create()
        other = self.client.get(self.new).context["state"]
        set_evidence_archive(
            self.users["editor"], self.case.pk, "document", self.one.pk, archived=True
        )
        self.assertEqual(
            self.client.post(self.new, self.data | {"state": other}).status_code, 409
        )
        self.assertEqual(FollowUp.objects.count(), 1)
        response = self.client.get(url)
        self.assertContains(response, "Source unavailable")
        self.assertNotContains(response, "north.eml")
        self.assertContains(response, "south.eml")

    def test_exact_finding_and_gap_kind_survive_archival_without_leaking_text(self):
        text = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            title="Claim",
            body="Use portal@port.test instead.",
        )
        run, _ = start_run(
            self.users["editor"],
            self.case.pk,
            "entities",
            [{"kind": "text", "id": str(text.pk)}],
        )
        process_run(run.pk)
        route = self.link("_finding", run.result.pk, 0)
        source = self.client.get(route)
        self.assertContains(source, "portal@port.test")
        response = self.client.post(
            route, self.data | {"state": source.context["state"], "gap": "conflict"}
        )
        self.assertEqual(response.status_code, 302)
        task = FollowUp.objects.get()
        self.assertEqual(
            task.sources, {"result_id": str(run.result.pk), "item_index": 0}
        )
        self.assertContains(self.client.get(response.url), "Conflicting matches")
        set_evidence_archive(
            self.users["editor"], self.case.pk, "text", text.pk, archived=True
        )
        page = self.client.get(response.url)
        self.assertContains(page, "Source unavailable")
        self.assertNotContains(page, "portal@port.test")
        self.assertEqual(self.client.get(route).status_code, 404)

    def test_transfer_and_retained_references_in_deletion_inventory(self):
        task, url = self.create()
        graph, _ = capture(self.case)
        validate(graph)
        scope = graph["records"]["cases.followup"][0]
        for invalid in (
            {},
            {"text:wrong": "a" * 64},
            {"item_index": True, "result_id": str(uuid4())},
        ):
            with self.assertRaises(GraphError):
                scope["sources"] = invalid
                validate(graph)
        self.login("owner")
        user = self.users["owner"]
        user.is_superuser = True
        user.save(update_fields=["is_superuser"])
        delete = self.url("delete", self.one, kind="document")
        review = self.client.get(delete)
        self.assertContains(review, "Follow-up citation")
        self.assertEqual(
            self.client.post(
                delete,
                {"confirm": "on", "revision": review.context["deletion_revision"]},
            ).status_code,
            302,
        )
        graph, _ = capture(self.case)
        validate(graph)
        self.assertIn(str(self.one.pk), {ref["id"] for ref in graph["unavailable"]})
        self.assertContains(self.client.get(url), "Source unavailable")
        self.assertEqual(case_deletion_review(self.case)[0]["follow_up_count"], 1)
        self.assertEqual(FollowUpChange.objects.get().task, task)

    def test_late_revocation_hides_the_page_even_if_storage_fails(self):
        task, detail = self.create()
        for role, url, succeeds in (
            ("viewer", detail, True),
            ("editor", self.new, False),
            ("editor", self.link("_resolve", task.pk), True),
        ):
            with self.subTest(role=role, url=url):
                self.login(role)
                user = self.users[role]

                def revoke(*args, user=user, succeeds=succeeds, **kwargs):
                    CaseMembership.objects.filter(user=user, case=self.case).delete()
                    return succeeds

                with patch(
                    "core.analysis.source_resolution.original_exists",
                    side_effect=revoke,
                ):
                    response = self.client.get(url)
                CaseMembership.objects.get_or_create(
                    user=user, case=self.case, role=role
                )
                self.assertEqual(response.status_code, 404)
                self.assertNotIn(task.question, response.text)
                self.assertNotIn(self.one.title, response.text)

    def test_archive_during_a_read_withholds_the_link_without_a_second_probe(self):
        _, detail = self.create()

        def archive(*args, **kwargs):
            set_evidence_archive(
                self.users["owner"],
                self.case.pk,
                "document",
                self.one.pk,
                archived=True,
            )
            return True

        with patch(
            "core.analysis.source_resolution.original_exists", side_effect=archive
        ) as probes:
            response = self.client.get(detail)
        self.assertEqual(probes.call_count, 2)
        self.assertContains(response, "Source unavailable", count=1)
        self.assertNotContains(response, "north.eml")
        self.assertContains(response, "south.eml")

    def test_post_rechecks_versions_and_membership_after_storage(self):
        def archive(*args, **kwargs):
            set_evidence_archive(
                self.users["owner"],
                self.case.pk,
                "document",
                self.one.pk,
                archived=True,
            )
            return True

        with patch(
            "core.analysis.source_resolution.original_exists", side_effect=archive
        ):
            response = self.client.post(self.new, self.data)
        self.assertContains(response, "Source unavailable", status_code=409)
        self.assertFalse(FollowUp.objects.exists())
        route = self.choose(self.two)
        state = self.client.get(route).context["state"]

        def revoke(*args, **kwargs):
            CaseMembership.objects.filter(user=self.users["editor"]).delete()
            return True

        with patch(
            "core.analysis.source_resolution.original_exists", side_effect=revoke
        ):
            self.assertEqual(
                self.client.post(route, self.data | {"state": state}).status_code, 404
            )
        self.assertFalse(FollowUp.objects.exists())

    def test_old_source_and_completion_links_recheck_the_exact_versions(self):
        original = self.text()
        route = self.client.get(self.link("_original", "text", original.pk)).url
        link = self.client.post(
            route, self.data | {"state": self.client.get(route).context["state"]}
        ).url
        task = FollowUp.objects.get()
        resolve = self.choose(self.two, task=task)
        self.client.post(
            resolve,
            {"state": self.client.get(resolve).context["state"], "confirm": "on"},
        )
        display = self.client.get(link)
        source = display.context["sources"][0]["target"]["url"]
        completion = display.context["completion"][0]["target"]["url"]
        for url in (source, completion):
            self.assertContains(self.client.get(url), "Back to follow-up")
        TextEvidence.objects.filter(pk=original.pk).update(
            title="Changed title", edited_at=datetime.now(UTC)
        )
        for archived in (True, False):
            set_evidence_archive(
                self.users["owner"],
                self.case.pk,
                "document",
                self.two.pk,
                archived=archived,
            )
        for url, fragment in ((source, "source-1"), (completion, "completion-1")):
            with self.subTest(fragment=fragment):
                response = self.client.get(url, follow=True)
                self.assertContains(response, "Source unavailable", count=2)
                self.assertEqual(
                    urlsplit(response.redirect_chain[-1][0]).fragment, fragment
                )
                self.assertNotContains(response, "Changed title")
        self.login("outsider")
        self.assertEqual(self.client.get(completion).status_code, 404)

    def test_reopen_reviews_current_completion_even_after_viewing_history(self):
        task, detail = self.create()
        replacement = email(self.case, "replacement", reply=False)
        resolve = self.choose(replacement, task=task)
        state = self.client.get(resolve).context["state"]
        self.assertRedirects(
            self.client.post(resolve, {"state": state, "confirm": "on"}), detail
        )
        earlier = self.client.get(detail)
        set_evidence_archive(
            self.users["owner"], self.case.pk, "document", replacement.pk, archived=True
        )
        payload = {
            "state": earlier.context["state"],
            "assignee": self.users["owner"].pk,
        }
        self.assertContains(
            self.client.post(detail, payload), "Source unavailable", status_code=409
        )
        self.assertEqual(task.changes.count(), 2)
        payload["state"] = self.client.get(detail).context["state"]
        self.assertRedirects(self.client.post(detail, payload), detail)
        history = self.client.get(detail, {"entry": 2})
        self.assertContains(history, "Source unavailable")
        self.assertNotContains(history, 'name="state"')
        self.assertContains(history, "Current assignment")

    def test_transfer_checks_retained_finding_bounds_and_citation_dates(self):
        text = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            title="Claim",
            body="Use office@port.test instead.",
        )
        run, _ = start_run(
            self.users["editor"],
            self.case.pk,
            "entities",
            [{"kind": "text", "id": str(text.pk)}],
        )
        process_run(run.pk)
        route = self.link("_finding", run.result.pk, 0)
        self.client.post(
            route, self.data | {"state": self.client.get(route).context["state"]}
        )
        task = FollowUp.objects.get()
        later = email(self.case, "after", reply=False)
        review = self.choose(later, task=task)
        self.client.post(
            review, {"state": self.client.get(review).context["state"], "confirm": "on"}
        )
        graph, _ = capture(self.case)
        validate(graph)
        records = graph["records"]
        changes = sorted(records["cases.followupchange"], key=lambda row: row["number"])
        sources = records["cases.followup"][0]["sources"]
        for row, key, value in (
            (sources, "item_index", len(run.result.data["items"])),
            (changes[0], "created_at", records["text.textevidence"][0]["created_at"]),
            (changes[1], "created_at", changes[0]["created_at"]),
        ):
            previous = row[key]
            row[key] = value
            with self.subTest(key=key, value=value), self.assertRaises(GraphError):
                validate(graph)
            row[key] = previous
        validate(graph)
