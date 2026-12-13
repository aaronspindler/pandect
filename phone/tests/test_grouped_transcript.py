"""Exercise confirmed transcript entries and their independent source records."""

from datetime import UTC, datetime, timedelta
from io import BytesIO
from unittest.mock import patch
from uuid import UUID, uuid4

from django.core.files.base import ContentFile
from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from cases.transfer_graph import capture
from cases.transfer_large_records import DiskRecords
from cases.transfer_publication import insert
from cases.transfer_records import GraphError
from cases.transfer_validation import validate
from core.evidence.deletion import execute_deletion, plan_deletion
from core.evidence.retention import set_evidence_archive
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from image.models import ImageEvidence
from people.models import Person
from phone.conversations import pair_revision
from phone.models import (
    CommunicationContext,
    ConversationMessageGroup,
    ConversationMessageMembership,
    ScreenshotMessageContext,
    ScreenshotMessageSource,
    TextMessageEvidence,
)


class GroupedTranscriptTests(EvidenceViewTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.correspondent = Person.objects.create(case=cls.case, first_name="Blair")
        cls.clock = datetime(2026, 11, 20, 20, 14, tzinfo=UTC)

    def message(self, body, **fields):
        return TextMessageEvidence.objects.create(
            **(
                {
                    "case": self.case,
                    "title": body,
                    "body": body,
                    "uploaded_by": self.users["owner"],
                    "sender": self.person,
                    "recipient": self.correspondent,
                    "occurred_at": self.clock,
                }
                | fields
            )
        )

    def exported_message(self, pk):
        message = self.message("Meet at seven", id=pk)
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title=f"Retained export {pk.int}",
            file=ContentFile(b"Fixture export", name="messages.csv"),
        )
        CommunicationContext.objects.create(
            case=self.case,
            message=message,
            source_document=document,
            source_sha256=document.sha256,
            source_row=1,
            source_start=0,
            source_end=1,
            parser_version="synthetic-v1",
            timezone="UTC",
            raw_sender="Synthetic source account",
            native_message_id="copied-native-id",
        )
        return message

    def screenshot_message(self, body, *, supporting_message=None, reverse_pair=False):
        message = self.message(
            body,
            sender=self.correspondent if reverse_pair else self.person,
            recipient=self.person if reverse_pair else self.correspondent,
            occurred_at=self.clock + timedelta(minutes=2),
        )
        data = BytesIO()
        Image.new("RGB", (80, 160), "white").save(data, format="PNG")
        image = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            title=f"Screenshot of {body}",
            file=ContentFile(data.getvalue(), name="fixture.png"),
        )
        ScreenshotMessageSource.objects.create(
            case=self.case,
            message=message,
            image=image,
            source_sha256=image.sha256,
            position=0,
            region=[0.1, 0.2, 0.6, 0.7],
            raw_text=message.body,
            side="right",
        )
        source = supporting_message or image
        ScreenshotMessageContext.objects.create(
            case=self.case,
            message=message,
            import_id=uuid4(),
            position=0,
            app="messenger",
            method_version="1",
            time_source_kind="text-message" if supporting_message else "image",
            time_source_id=source.pk,
            time_source_sha256=source.sha256,
            time_set_by=self.users["editor"],
            time_set_at=timezone.now(),
            time_zone="UTC",
        )
        return message

    def add(self, group, message, *, anchor_copy=False):
        return ConversationMessageMembership.objects.create(
            group=group,
            message=message,
            is_anchor_copy=anchor_copy,
            matched_by=self.users["editor"],
        )

    def group(self, anchor, *copies):
        group = ConversationMessageGroup.objects.create(
            case=self.case,
            sender=self.person,
            recipient=self.correspondent,
            anchor=anchor,
        )
        for message in (anchor, *copies):
            self.add(group, message, anchor_copy=True)
        return group

    def url_for(self, view="conversation_detail"):
        return reverse(
            f"phone:{view}",
            args=(self.case.pk, *sorted((self.person.pk, self.correspondent.pk))),
        )

    def test_search_and_exact_sources_keep_group_identity_and_anchor_clock(self):
        anchor = self.exported_message(UUID(int=1))
        copy = self.exported_message(UUID(int=2))
        group = self.group(anchor, copy)
        screenshot = self.screenshot_message("Meet at seven by the lighthouse")
        self.add(group, screenshot)
        self.login("viewer")

        with timezone.override("UTC"):
            for term in ("lighthouse", "Meet at seven"):
                response = self.client.get(self.url_for(), {"q": term})
                self.assertContains(response, "Match 1 of 1")
                self.assertEqual(list(response.context["page_obj"]), [anchor])
                self.assertContains(response, f'data-message-key="{group.pk}"')
                self.assertContains(response, "20:14:00 UTC")
            selected = self.client.get(self.url_for(), {"message": screenshot.pk})
            self.assertEqual(selected.context["selected_message"], screenshot)
            self.assertEqual(list(selected.context["page_obj"]), [anchor])
            self.assertContains(selected, "The sources show different sent times.")
            self.assertContains(selected, "20:16:00 UTC")
            self.assertContains(selected, "View message region")
            self.assertNotContains(selected, "Remove match")

        for archived, displayed in ((True, copy), (False, anchor)):
            set_evidence_archive(
                self.users["owner"],
                self.case.pk,
                "text-message",
                anchor.pk,
                archived=archived,
            )
            response = self.client.get(self.url_for(), {"message": copy.pk})
            self.assertEqual(response.context["selected_message"], copy)
            self.assertEqual(list(response.context["page_obj"]), [displayed])
            self.assertContains(response, f'data-message-key="{group.pk}"')
        comparison = self.client.get(
            self.url_for("conversation_compare_pane"),
            {"focus": str(group.pk)},
        )
        self.assertEqual(comparison.context["match_id"], group.pk)
        self.assertEqual(list(comparison.context["page_obj"]), [anchor])

    def test_inferred_copies_keep_their_own_source_links_after_explicit_matching(self):
        anchor, alternate, third, fourth = [
            self.exported_message(UUID(int=index)) for index in range(1, 5)
        ]
        group = self.group(anchor, alternate)
        screenshot = self.screenshot_message("Confirmed independently")
        self.add(group, screenshot)
        self.login("viewer")
        response = self.client.get(self.url_for(), {"copies": third.pk})
        self.assertEqual(list(response.context["page_obj"]), [anchor, third])
        copy_page = response.context["page_obj"].object_list[1].copy_page
        self.assertEqual(
            {source.message_id for source in copy_page}, {third.pk, fourth.pk}
        )

    def test_removing_match_refreshes_reader_revision_but_not_analysis(self):
        anchor = self.exported_message(UUID(int=1))
        group = self.group(anchor)
        screenshot = self.screenshot_message("Matched text")
        membership = self.add(group, screenshot)
        revision = pair_revision(self.case, self.person, self.correspondent)
        self.login("viewer")
        compare = self.url_for("conversation_compare_pane")
        result = self.client.get(compare, {"focus": screenshot.pk})
        self.assertEqual(list(result.context["page_obj"]), [anchor])
        remove = reverse(
            "phone:remove_conversation_match", args=(self.case.pk, screenshot.pk)
        )
        self.assertEqual(self.client.post(remove).status_code, 403)
        self.login("editor")
        self.assertEqual(self.client.post(remove).status_code, 302)
        membership.refresh_from_db()
        self.assertEqual(membership.removed_by, self.users["editor"])
        self.assertEqual(
            revision, pair_revision(self.case, self.person, self.correspondent)
        )
        before = result.context["conversation_revision"]
        self.assertEqual(
            self.client.get(compare, {"revision": before}).status_code, 409
        )
        self.assertEqual(
            list(self.client.get(compare).context["page_obj"]), [anchor, screenshot]
        )
        history = self.client.get(self.url_for(), {"message": anchor.pk})
        self.assertContains(history, "Removed matches")

    def test_deletion_uses_surviving_sources_after_the_sent_time_cascade(self):
        anchor = self.exported_message(UUID(int=1))
        group = self.group(anchor)
        dependent = self.screenshot_message(
            "Depends on the anchor", supporting_message=anchor
        )
        survivor = self.screenshot_message("Independent screenshot")
        self.add(group, dependent)
        self.add(group, survivor)
        plan = plan_deletion(anchor, "text-message")
        self.assertFalse(plan.blocker)
        group_entry = next(
            row
            for row in plan.entries
            if row["type"] == "Conversation match" and row["id"] == str(group.pk)
        )
        self.assertEqual(group_entry["representative"], str(survivor.pk))
        set_evidence_archive(
            self.users["owner"],
            self.case.pk,
            "text-message",
            survivor.pk,
            archived=True,
        )
        self.assertNotEqual(
            plan.fingerprint, plan_deletion(anchor, "text-message").fingerprint
        )
        set_evidence_archive(
            self.users["owner"],
            self.case.pk,
            "text-message",
            survivor.pk,
            archived=False,
        )
        operator = self.users["owner"]
        operator.is_superuser = True
        operator.save(update_fields=("is_superuser",))
        execute_deletion(plan_deletion(anchor, "text-message"), operator)
        self.assertFalse(TextMessageEvidence.objects.filter(pk=dependent.pk).exists())
        group.refresh_from_db()
        self.assertIsNone(group.anchor_id)
        self.assertEqual(
            list(group.memberships.values_list("message_id", flat=True)), [survivor.pk]
        )
        self.login("viewer")
        result = self.client.get(self.url_for(), {"message": survivor.pk})
        self.assertContains(result, f'data-message-key="{group.pk}"')
        self.assertEqual(list(result.context["page_obj"]), [survivor])

    def test_large_transfer_of_matched_screenshots_uses_the_disk_index(self):
        anchor = self.screenshot_message("Earlier reviewed screenshot")
        group = self.group(anchor)
        self.add(group, self.screenshot_message("Later reviewed screenshot"))
        with (
            DiskRecords.open(2**20) as spool,
            patch.object(spool, "validation_keys", wraps=spool.validation_keys) as keys,
        ):
            graph, _ = capture(self.case, records=spool)
            self.assertNotIn("phone.communicationcontext", graph["records"])
            keys.assert_called_once()

    def test_transfer_preserves_review_and_rejects_reverse_direction(self):
        anchor = self.exported_message(UUID(int=1))
        group = self.group(anchor)
        screenshot = self.screenshot_message("Matching screenshot")
        reverse_record = self.screenshot_message(
            "Reply in the other direction", reverse_pair=True
        )
        member = self.add(group, screenshot)
        label = "phone.conversationmessagemembership"
        for disk in (False, True):
            with self.subTest(disk=disk), DiskRecords.open(2**20) as spool:
                graph, files = capture(self.case, records=spool if disk else None)
                records = graph["records"]
                row = next(
                    record
                    for record in records[label]
                    if record["id"] == str(member.pk)
                )
                bad = row | {"message_id": str(reverse_record.pk)}
                if disk:
                    spool.replace(label, bad)
                else:
                    records[label] = [
                        bad if item == row else item for item in records[label]
                    ]
                with self.assertRaisesMessage(
                    GraphError, "Invalid conversation match membership"
                ):
                    validate(graph)
                if disk:
                    spool.replace(label, row)
                else:
                    records[label] = [
                        row if item == bad else item for item in records[label]
                    ]
                with transaction.atomic():
                    # Keep the originals for the other format's round trip.
                    type(self.case).objects.get(pk=self.case.pk).delete()
                    restored = insert(
                        graph,
                        self.users["outsider"],
                        "Restored case",
                        {file["id"]: file["key"] for file in files},
                    )
                    restored_match = ConversationMessageMembership.objects.get(
                        pk=member.pk
                    )
                    self.assertEqual(restored_match.group.case, restored)
                    self.assertEqual(restored_match.group.anchor_id, anchor.pk)
                    self.assertEqual(restored_match.message_id, screenshot.pk)
                    self.assertEqual(restored_match.matched_at, member.matched_at)
                    self.assertEqual(
                        restored_match.matched_by.historical_attribution.label, "editor"
                    )
                    transaction.set_rollback(True)
