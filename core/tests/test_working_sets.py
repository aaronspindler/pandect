"""Ordered, shared case references are independent of marks and originals."""

from uuid import uuid4

from django.core.files.base import ContentFile
from django.test import TestCase
from django.urls import reverse

from cases.models import CaseActivity, CaseMembership
from cases.transfer_graph import capture
from cases.transfer_records import GraphError
from cases.transfer_validation import validated_instances
from core.analysis.services import start_run
from core.analysis.source_selection import snapshot_sources
from core.analysis.worker import process_run
from core.models import AnalysisResult, ImportantItem, ImportantNote, SavedSelection
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from phone.models import CommunicationContext, TextMessageEvidence
from text.models import TextEvidence


class WorkingSetTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("owner")
        self.source = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            title="Message from the gate",
            body="Send to gate@example.test.",
        )
        self.index = self.link("list")
        self.pick = self.link("evidence", "text", self.source.pk)
        self.first = self.create_set("Gate timeline")
        self.detail = self.link("detail", self.first.pk)

    def link(self, name, *args):
        return reverse(f"core:working_sets:{name}", args=[self.case.pk, *args])

    def create_set(self, name):
        response = self.client.post(self.index, {"create": "1", "name": name})
        self.assertEqual(response.status_code, 302)
        return SavedSelection.objects.get(case=self.case, working_set=True, name=name)

    def finding(self, previous=None):
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "entities",
            [{"kind": "text", "id": self.source.pk}],
            previous_run=previous,
        )
        process_run(run.pk)
        return AnalysisResult.objects.get(run=run)

    def test_member_order_merge_stale_edits_and_retained_version(self):
        result = self.finding()
        second = self.create_set("Other explanation")
        old = self.first.revision
        self.assertEqual(
            self.client.post(self.pick, {"add": self.first.pk}).status_code, 302
        )
        self.login("editor")
        add_finding = self.link("finding", result.pk, 0)
        for group in (self.first, second):
            self.assertEqual(
                self.client.post(add_finding, {"add": group.pk}).status_code, 302
            )
        # The same request is safe to retry after another addition.
        self.client.post(self.pick, {"add": self.first.pk})
        self.first.refresh_from_db()
        self.assertEqual(self.first.revision, old + 2)
        self.assertEqual(self.first.updated_by, self.users["editor"])
        self.assertEqual(len(self.first.members), 2)
        self.assertGreater(CaseActivity.objects.get(case=self.case).important, 0)
        self.assertEqual(
            self.client.post(
                self.detail,
                {"action": "up", "position": 2, "revision": self.first.revision},
            ).status_code,
            302,
        )
        self.login("owner")
        for action in ("remove", "delete", "rename", "down"):
            stale = self.client.post(
                self.detail,
                {
                    "action": action,
                    "revision": self.first.revision,
                    "confirm": "on",
                    "position": 1,
                    "name": "Unseen change",
                },
            )
            self.assertContains(stale, "This working set changed", status_code=409)
        self.first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(self.first.members[:1], second.members)
        self.assertEqual(
            self.first.members[0], {"result_id": str(result.pk), "item_index": 0}
        )
        self.finding(previous=result.run)
        self.login("viewer")
        response = self.client.get(self.detail)
        self.assertContains(response, str(result.run_id))
        self.assertNotContains(response, "Remove working set")
        self.assertContains(response, self.source.title)
        self.assertContains(self.client.get(self.index), second.name)
        self.assertEqual(
            self.client.post(self.pick, {"add": self.first.pk}).status_code, 403
        )
        self.assertEqual(
            self.client.post(self.detail, {"action": "remove"}).status_code, 403
        )
        self.assertEqual(
            self.client.post(self.index, {"create": "1", "name": "Third"}).status_code,
            403,
        )
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        for url in (
            self.detail,
            self.index,
            add_finding,
            self.pick,
            self.url("detail", self.source),
        ):
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_full_set_keeps_the_original_and_other_choices_in_the_picker(self):
        other = self.create_set("Available")
        before = self.client.get(self.pick)
        self.assertContains(before, 'aria-label="Add to Gate timeline"')
        members = [
            {"source": {"kind": "text", "evidence_id": str(uuid4())}}
            for _ in range(SavedSelection.MAX_MEMBERS)
        ]
        self.first.members = members
        self.first.save()
        response = self.client.post(self.pick + "?page=1", {"add": self.first.pk})
        self.assertContains(response, "This working set is full", status_code=409)
        self.assertContains(response, self.source.title, status_code=409)
        self.assertContains(response, "Full", status_code=409)
        self.assertNotContains(
            response, 'aria-label="Add to Gate timeline"', status_code=409
        )
        self.assertContains(response, 'aria-label="Add to Available"', status_code=409)
        self.assertFalse(response.has_header("Location"))
        self.first.refresh_from_db()
        self.assertEqual(self.first.members, members)
        self.assertEqual(
            self.client.post(self.pick, {"add": other.pk}).status_code, 302
        )
        renamed = self.client.post(
            self.detail + "?page=2",
            {"action": "rename", "revision": 1, "name": "Filled set"},
        )
        self.assertRedirects(renamed, self.detail, fetch_redirect_response=False)

    def test_pagination_and_moving_the_last_member_across_a_page(self):
        owner = self.users["owner"]
        SavedSelection.objects.bulk_create(
            [
                SavedSelection(
                    case=self.case,
                    working_set=True,
                    name=f"Line {i:02d}",
                    created_by=owner,
                    updated_by=owner,
                )
                for i in range(20)
            ]
        )
        self.assertContains(self.client.get(self.pick), 'href="?page=2"')
        last = self.client.get(self.index, {"page": 2})
        self.assertContains(last, 'href="?page=1"')
        self.assertContains(last, "Line 19")
        self.first.members = [
            {"source": {"kind": "text", "evidence_id": str(self.text().pk)}}
            for _ in range(20)
        ]
        self.first.save()
        added = self.client.post(self.pick, {"add": self.first.pk}, follow=True)
        self.assertContains(added, self.source.title)
        self.assertContains(added, 'href="?page=1"')
        moved = self.client.post(
            self.detail + "?page=2",
            {"action": "up", "position": 21, "revision": 2},
            follow=True,
        )
        self.assertContains(moved, 'href="?page=2"')
        self.assertContains(moved, self.source.title)
        self.assertNotContains(
            self.client.get(self.detail, {"page": 2}), self.source.title
        )

    def test_archived_export_hides_both_message_and_its_finding(self):
        owner = self.users["owner"]
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=owner,
            title="Export",
            file=ContentFile(b"Synthetic export", name="messages.csv"),
        )
        message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=owner,
            title="Check the gate",
            sender=self.person,
            recipient=self.person,
            body="Send to gate@example.test.",
        )
        CommunicationContext.objects.create(
            case=self.case,
            message=message,
            source_document=document,
            source_sha256=document.sha256,
            source_row=1,
            source_start=0,
            source_end=1,
            parser_version="test",
            timezone="UTC",
            raw_sender="Sender",
            native_message_id="1",
        )
        run, _ = start_run(
            owner,
            self.case.pk,
            "entities",
            [{"kind": "text-message", "id": message.pk}],
        )
        process_run(run.pk)
        result = AnalysisResult.objects.get(run=run)
        paths = [
            self.link("evidence", "text-message", message.pk),
            self.link("finding", result.pk, 0),
        ]
        for path in paths:
            self.assertEqual(
                self.client.post(path, {"add": self.first.pk}).status_code, 302
            )
        self.client.post(self.url("archive", document, "document"), {"confirm": "on"})
        for path in paths:
            self.assertEqual(self.client.get(path).status_code, 404)
        self.assertContains(
            self.client.get(self.detail), "Archived or unavailable", count=2
        )
        self.client.post(self.url("restore", document, "document"), {"confirm": "on"})
        self.assertNotContains(self.client.get(self.detail), "Archived or unavailable")

    def test_name_collision_removal_and_archive_do_not_change_marks_or_notes(self):
        self.assertContains(
            self.client.post(self.index, {"create": "1", "name": "  GATE TIMELINE  "}),
            "different name",
            status_code=400,
        )
        mark = self.client.post(
            reverse(
                "core:important:mark_evidence",
                args=[self.case.pk, "text", self.source.pk],
            ),
            {"action": "mark"},
        )
        self.assertEqual(mark.status_code, 302)
        item = ImportantItem.objects.get(evidence_id=self.source.pk)
        note = ImportantNote.objects.create(
            item=item, author=self.users["editor"], body="Follow up."
        )
        self.client.post(self.pick, {"add": self.first.pk})
        self.client.post(
            self.detail, {"action": "rename", "revision": 2, "name": "Alternate"}
        )
        self.assertContains(self.client.get(self.index), "Alternate")
        self.client.post(self.url("archive", self.source), {"confirm": "on"})
        self.source.refresh_from_db()
        self.assertTrue(self.source.is_archived)
        detail = self.client.get(self.detail)
        self.assertContains(detail, "Archived or unavailable")
        self.assertNotContains(detail, self.source.title)
        self.assertEqual(
            self.client.post(self.pick, {"add": self.first.pk}).status_code, 404
        )
        self.assertEqual(
            self.client.post(
                self.detail, {"action": "remove", "revision": 3, "position": 1}
            ).status_code,
            302,
        )
        self.first.refresh_from_db()
        self.assertEqual(self.first.members, [])
        self.assertEqual(
            self.client.post(
                self.detail, {"action": "delete", "revision": 4}
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                self.detail, {"action": "delete", "revision": 4, "confirm": "on"}
            ).status_code,
            302,
        )
        self.assertEqual(self.client.get(self.detail).status_code, 404)
        item.refresh_from_db()
        note.refresh_from_db()
        self.source.refresh_from_db()
        self.assertEqual(self.source.uploaded_by, self.users["editor"])
        self.assertEqual(note.author, self.users["editor"])
        self.assertIsNotNone(item.marked_at)

    def test_old_and_foreign_targets_stay_inaccessible(self):
        owner = self.users["owner"]
        CaseMembership.objects.create(case=self.other_case, user=owner, role="editor")
        foreign = TextEvidence.objects.create(
            case=self.other_case, uploaded_by=owner, title="Elsewhere", body="Other"
        )
        old = SavedSelection.objects.create(
            case=self.case, name="Legacy", created_by=owner, updated_by=owner
        )
        other = SavedSelection.objects.create(
            case=self.other_case,
            name="Other",
            working_set=True,
            created_by=owner,
            updated_by=owner,
        )
        for group in (old, other):
            self.assertNotContains(self.client.get(self.index), group.name + "<")
            self.assertEqual(
                self.client.get(self.link("detail", group.pk)).status_code, 404
            )
            self.assertEqual(
                self.client.post(self.pick, {"add": group.pk}).status_code, 404
            )
        for path in (
            self.link("evidence", "text", foreign.pk),
            self.link("finding", uuid4(), 0),
            self.link("finding", self.finding().pk, 1000),
        ):
            self.assertEqual(
                self.client.post(path, {"add": self.first.pk}).status_code, 404
            )
        self.login("outsider")
        self.assertEqual(self.client.get(self.detail).status_code, 404)
        self.first.refresh_from_db()
        self.assertEqual(self.first.members, [])

    def test_deletion_inventory_and_transfer_retain_unavailable_references(self):
        self.client.post(self.pick, {"add": self.first.pk})
        result = self.finding()
        self.client.post(self.link("finding", result.pk, 0), {"add": self.first.pk})
        owner = self.users["owner"]
        old = SavedSelection.objects.create(
            case=self.case,
            name="Legacy",
            created_by=owner,
            updated_by=owner,
            members=[
                {
                    "type": "source",
                    "source": snapshot_sources(
                        self.case, [{"kind": "text", "id": str(self.source.pk)}]
                    )[0],
                },
                {"type": "finding", "result_id": str(result.pk), "item_index": 0},
                {"kind": "text", "id": str(self.source.pk)},
            ],
        )
        graph, _ = capture(self.case)
        restored = validated_instances(graph)["core.savedselection"]
        self.assertFalse(restored[old.pk].working_set)
        self.assertEqual(restored[old.pk].members, old.members)
        self.assertTrue(restored[self.first.pk].working_set)
        self.assertEqual(len(restored[self.first.pk].members), 2)
        entries = {row["id"]: row for row in graph["records"]["core.savedselection"]}
        finding = entries[str(old.pk)]["members"][1]
        finding["source"] = None
        with self.assertRaises(GraphError):
            validated_instances(graph)
        del finding["source"]
        entry = entries[str(self.first.pk)]
        entry["members"][1]["item_index"] = -1
        with self.assertRaises(GraphError):
            validated_instances(graph)
        owner.is_superuser = True
        owner.save(update_fields=["is_superuser"])
        delete = self.url("delete", self.source)
        review = self.client.get(delete)
        impact = next(
            row
            for row in review.context["deletion_plan"].entries
            if row["type"] == "Working set"
        )
        self.assertEqual(len(impact["members"]), 2)
        legacy = next(
            row
            for row in review.context["deletion_plan"].entries
            if row["type"] == "Shared selection"
        )
        self.assertEqual(
            [member["reference"] for member in legacy["members"]], old.members
        )
        self.client.post(self.detail, {"action": "up", "position": 2, "revision": 3})
        stale = self.client.post(
            delete, {"confirm": "on", "revision": review.context["deletion_revision"]}
        )
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(
            self.client.post(
                delete,
                {"confirm": "on", "revision": stale.context["deletion_revision"]},
            ).status_code,
            302,
        )
        self.assertContains(
            self.client.get(self.detail), "Archived or unavailable", count=2
        )
        graph, _ = capture(self.case)
        self.assertEqual(
            {row["id"] for row in graph["unavailable"]},
            {str(result.pk), str(self.source.pk)},
        )
