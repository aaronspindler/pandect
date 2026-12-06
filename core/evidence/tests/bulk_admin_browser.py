"""Browser journeys for evidence deletion from the Django admin."""

import json
from pathlib import Path
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from playwright.sync_api import expect

from cases.models import Case
from config.tests.browser_base import BrowserTestCase
from core.evidence.bulk_deletion import finish_bulk_deletion
from core.models.task_delivery import TaskDelivery, TaskStatus
from core.task_delivery import execute_delivery
from document.models import DocumentEvidence
from people.models import Person
from phone.admin import TextMessageEvidenceAdmin
from phone.models import ConversationDeletion, TextMessageEvidence


@override_settings(DEBUG=True)
class BulkEvidenceAdminBrowserTests(BrowserTestCase):
    @patch.object(TextMessageEvidenceAdmin, "list_per_page", 2)
    def test_filter_text_messages_and_delete_all_matches(self):
        self.owner = self.make_user("text-message-admin")
        self.owner.is_staff = self.owner.is_superuser = True
        self.owner.save(update_fields=["is_staff", "is_superuser"])
        case = Case.objects.create(owner=self.owner, name="Synthetic messages")
        alice, bob, carol = [
            Person.objects.create(case=case, first_name=name)
            for name in ("Alice", "Bob", "Carol")
        ]
        unrelated = TextMessageEvidence.objects.create(
            case=case,
            uploaded_by=self.owner,
            title="Unrelated message",
            sender=carol,
            recipient=alice,
            body="Synthetic message body",
        )
        url = self.url("admin:phone_textmessageevidence_changelist")
        for engine in self.engines:
            for title, sender, recipient in (
                ("First outgoing message", alice, bob),
                ("Reply from Bob", bob, alice),
                ("Second outgoing message", alice, bob),
            ):
                TextMessageEvidence.objects.create(
                    case=case,
                    uploaded_by=self.owner,
                    title=title,
                    sender=sender,
                    recipient=recipient,
                    body="Synthetic message body",
                )
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(url)
                filters = page.locator("#changelist-filter")
                sender = filters.get_by_role("link", name=f"Alice ({case.name})")
                sender.focus()
                sender.press("Enter")
                results = page.locator("#result_list")
                expect(results.get_by_text("First outgoing message")).to_be_visible()
                expect(results.get_by_text("Second outgoing message")).to_be_visible()
                expect(results.get_by_text("Reply from Bob")).to_have_count(0)

                filters.get_by_role("link", name="Clear all filters").click()
                pair = filters.get_by_role(
                    "link", name=f"Alice ↔ Bob ({case.name})", exact=True
                )
                pair.click()
                expect(results.get_by_text("Second outgoing message")).to_be_visible()
                expect(results.get_by_text("Reply from Bob")).to_be_visible()
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    pair.scroll_into_view_if_needed()
                    expect(pair).to_be_in_viewport()
                    self.assertLessEqual(
                        page.evaluate(
                            "document.documentElement.scrollWidth - innerWidth"
                        ),
                        1,
                    )
                    self.capture(page, engine, f"text-message-admin-{width}-{height}")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "text-message-admin-dark")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "text-message-admin-forced-colors")

                page.set_viewport_size({"width": 1440, "height": 900})
                page.locator("#action-toggle").check()
                page.get_by_role("button", name="Select all 3", exact=False).click()
                page.locator('select[name="action"]').select_option("delete_selected")
                page.get_by_role("button", name="Run", exact=True).click()
                expect(
                    page.get_by_text(
                        "This permanently deletes 3 selected evidence records"
                    )
                ).to_be_visible()
                page.get_by_role(
                    "checkbox", name="I confirm permanent deletion."
                ).check()
                page.get_by_role(
                    "button", name="Permanently delete selected evidence"
                ).click()
                expect(
                    page.get_by_text(
                        "Permanently deleted 3 evidence records.", exact=True
                    )
                ).to_be_visible()
                self.assertEqual(
                    self.db(
                        list, TextMessageEvidence.objects.values_list("pk", flat=True)
                    ),
                    [unrelated.pk],
                )

    def test_review_cancel_and_confirm_without_javascript(self):
        self.owner = self.make_user("bulk-admin")
        self.owner.is_staff = self.owner.is_superuser = True
        self.owner.save(update_fields=["is_staff", "is_superuser"])
        case = Case.objects.create(owner=self.owner, name="Synthetic bulk cleanup")
        other_case = Case.objects.create(owner=self.owner, name="Other cleanup case")
        for engine in self.engines:
            items = [
                DocumentEvidence.objects.create(
                    case=case if number == 0 else other_case,
                    uploaded_by=self.owner,
                    title=f"Synthetic source {engine} {number}",
                    file=SimpleUploadedFile("original.txt", b"Synthetic original"),
                )
                for number in range(2)
            ]
            url = self.url("admin:document_documentevidence_changelist")
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)

                def review(selected_items, changelist_url):
                    page.goto(changelist_url)
                    for item in selected_items:
                        page.locator(
                            f'input[name="_selected_action"][value="{item.pk}"]'
                        ).check()
                    page.locator('select[name="action"]').select_option(
                        "delete_selected"
                    )
                    page.get_by_role("button", name="Run", exact=True).click()
                    expect(
                        page.get_by_role(
                            "heading", name="Delete selected evidence", exact=True
                        )
                    ).to_be_visible()

                review(items, url)
                expect(
                    page.get_by_text("2 records and 2 stored files will be deleted.")
                ).to_be_visible()
                expect(
                    page.get_by_role("rowheader", name=case.name, exact=True)
                ).to_be_visible()
                expect(
                    page.get_by_role("rowheader", name=other_case.name, exact=True)
                ).to_be_visible()
                expect(page.get_by_text(items[0].title, exact=True)).to_have_count(0)
                page.get_by_role("button", name="Cancel", exact=True).click()
                self.assertEqual(self.db(DocumentEvidence.objects.count), 2)
                review(items, url)
                confirm = page.get_by_role(
                    "button", name="Permanently delete selected evidence", exact=True
                )
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    confirm.scroll_into_view_if_needed()
                    self.assertLessEqual(
                        page.evaluate(
                            "document.documentElement.scrollWidth - innerWidth"
                        ),
                        1,
                    )
                    self.capture(page, engine, f"bulk-delete-{width}-{height}")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth - innerWidth"),
                    1,
                )
                # Platform font metrics must not make branding overflow at 200%.
                branding = page.locator("#site-name")
                branding.evaluate("node => node.style.fontFamily = 'monospace'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth - innerWidth"),
                    1,
                )
                self.capture(page, engine, "bulk-delete-large-text-wide-font")
                branding.evaluate("node => node.style.fontFamily = ''")
                page.evaluate("document.documentElement.style.fontSize = ''")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "bulk-delete-dark")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "bulk-delete-forced-colors")
                checkbox = page.get_by_role(
                    "checkbox", name="I confirm permanent deletion.", exact=True
                )
                checkbox.focus()
                checkbox.press("Space")
                confirm.focus()
                expect(confirm).to_be_focused()
                self.assertNotEqual(
                    confirm.evaluate("node => getComputedStyle(node).outlineStyle"),
                    "none",
                )
                self.assertGreaterEqual(confirm.bounding_box()["height"], 44)
                confirm.press("Enter")
                expect(
                    page.get_by_text(
                        "Permanently deleted 2 evidence records.", exact=True
                    )
                ).to_be_visible()
                self.assertEqual(self.db(DocumentEvidence.objects.count), 0)
                for item in items:
                    self.assertFalse(item.file.storage.exists(item.file.name))

                single = self.db(
                    DocumentEvidence.objects.create,
                    case=case,
                    uploaded_by=self.owner,
                    title="Synthetic single source",
                    file=SimpleUploadedFile("single.txt", b"Synthetic original"),
                )
                single_url = self.url(
                    "admin:document_documentevidence_delete", object_id=single.pk
                )
                page.goto(single_url)
                expect(
                    page.get_by_role("heading", name="Deletion summary")
                ).to_be_visible()
                expect(
                    page.get_by_role("rowheader", name=case.name, exact=True)
                ).to_be_visible()
                for width, height in ((1440, 900), (390, 844)):
                    page.set_viewport_size({"width": width, "height": height})
                    self.assertLessEqual(
                        page.evaluate(
                            "document.documentElement.scrollWidth - innerWidth"
                        ),
                        1,
                    )
                    self.capture(page, engine, f"single-delete-{width}-{height}")
                page.get_by_role("button", name="Cancel", exact=True).click()
                self.assertEqual(self.db(DocumentEvidence.objects.count), 1)
                page.goto(single_url)
                page.get_by_role(
                    "button", name="Permanently delete evidence", exact=True
                ).click()
                expect(page).to_have_url(url)
                self.assertEqual(self.db(DocumentEvidence.objects.count), 0)

    @patch("core.evidence.bulk_deletion.BULK_DELETION_SYNC_ROWS", 1)
    def test_queued_deletion_status_returns_to_filtered_list_without_javascript(self):
        self.owner = self.make_user("bulk-worker-admin")
        self.owner.is_staff = self.owner.is_superuser = True
        self.owner.save(update_fields=["is_staff", "is_superuser"])
        case = Case.objects.create(owner=self.owner, name="Synthetic cleanup")
        changelist = self.url("admin:document_documentevidence_changelist")
        filtered_url = f"{changelist}?q=Synthetic+queued"
        for engine in self.engines:
            item = DocumentEvidence.objects.create(
                case=case,
                uploaded_by=self.owner,
                title="Synthetic queued source",
                file=SimpleUploadedFile("queued.txt", b"Synthetic original"),
            )
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(filtered_url)
                page.locator(
                    f'input[name="_selected_action"][value="{item.pk}"]'
                ).check()
                page.locator('select[name="action"]').select_option("delete_selected")
                page.get_by_role("button", name="Run", exact=True).click()
                page.get_by_role(
                    "checkbox", name="I confirm permanent deletion."
                ).check()
                page.get_by_role(
                    "button", name="Permanently delete selected evidence"
                ).press("Enter")
                expect(page.get_by_role("status")).to_have_text(
                    "Deletion is queued or in progress."
                )
                self.assertTrue(
                    self.db(DocumentEvidence.objects.filter(pk=item.pk).exists)
                )
                self.capture(page, engine, "bulk-deletion-status-queued")
                page.set_viewport_size({"width": 320, "height": 844})
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth - innerWidth"),
                    1,
                )
                page.emulate_media(color_scheme="dark")
                self.capture(page, engine, "bulk-deletion-status-queued-mobile")
                refresh = page.get_by_role("link", name="Refresh status")
                self.assertGreaterEqual(refresh.bounding_box()["height"], 44)
                refresh.focus()
                expect(refresh).to_be_focused()
                delivery = self.db(
                    TaskDelivery.objects.get,
                    task_path=finish_bulk_deletion.module_path,
                    status=TaskStatus.READY,
                )
                self.assertTrue(self.db(execute_delivery, delivery.pk))
                refresh.press("Enter")
                expect(page.get_by_role("status")).to_have_text(
                    "Permanently deleted 1 evidence record."
                )
                self.assertFalse(
                    self.db(DocumentEvidence.objects.filter(pk=item.pk).exists)
                )
                self.assertFalse(item.file.storage.exists(item.file.name))
                page.get_by_role("link", name="Back to evidence list").press("Enter")
                expect(page).to_have_url(filtered_url)


class ConversationDeletionBrowserTests(BrowserTestCase):
    def test_whole_conversation_deletion_without_javascript(self):
        self.owner = self.make_user("conversation-deletion-admin")
        self.owner.is_staff = self.owner.is_superuser = True
        self.owner.save(update_fields=["is_staff", "is_superuser"])
        for engine in self.engines:
            case = Case.objects.create(owner=self.owner, name="Synthetic conversation")
            first, second, other = [
                Person.objects.create(case=case, first_name=name)
                for name in ("Alice", "Bob", "Carol")
            ]
            outgoing, archived_reply, unrelated = [
                TextMessageEvidence.objects.create(
                    case=case,
                    uploaded_by=self.owner,
                    sender=sender,
                    recipient=recipient,
                    title=title,
                    body="Synthetic message body",
                    **archive,
                )
                for sender, recipient, title, archive in (
                    (first, second, "Outgoing message", {}),
                    (
                        second,
                        first,
                        "Archived reply",
                        {
                            "is_archived": True,
                            "archive_changed_at": timezone.now(),
                            "archive_changed_by": self.owner,
                        },
                    ),
                    (first, other, "Unrelated message", {}),
                )
            ]
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                anchor_url = self.url(
                    "admin:phone_textmessageevidence_change", object_id=outgoing.pk
                )
                page.goto(anchor_url)
                page.get_by_role("link", name="Delete conversation messages").press(
                    "Enter"
                )
                expect(page.get_by_text("Alice ↔ Bob", exact=True)).to_be_visible()
                page.get_by_role("button", name="Prepare deletion review").press(
                    "Enter"
                )
                expect(page.get_by_role("status")).to_have_text(
                    "The worker is preparing the deletion inventory."
                )
                self.run_delivery(outgoing.pk)
                page.get_by_role("link", name="Refresh status").press("Enter")
                expect(
                    page.get_by_text("2 conversation messages", exact=True)
                ).to_be_visible()
                with page.expect_download() as download:
                    page.get_by_role(
                        "link", name="Download full inventory (JSON)"
                    ).press("Enter")
                manifest = json.loads(Path(download.value.path()).read_text())
                inventory_ids = {entry["id"] for entry in manifest["entries"]}
                self.assertTrue(
                    {str(outgoing.pk), str(archived_reply.pk)} <= inventory_ids
                )
                self.assertNotIn(str(unrelated.pk), inventory_ids)

                review_url = page.url
                page.get_by_role("link", name="Cancel", exact=True).press("Enter")
                expect(page).to_have_url(anchor_url)
                page.goto(review_url)
                confirm = page.get_by_role(
                    "button", name="Permanently delete conversation messages"
                )
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    confirm.scroll_into_view_if_needed()
                    self.assertLessEqual(
                        page.evaluate(
                            "document.documentElement.scrollWidth - innerWidth"
                        ),
                        1,
                    )
                    self.capture(page, engine, f"conversation-delete-{width}-{height}")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth - innerWidth"),
                    1,
                )
                page.evaluate("document.documentElement.style.fontSize = ''")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "conversation-delete-dark")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "conversation-delete-forced-colors")
                page.get_by_role(
                    "checkbox", name="I confirm permanent deletion."
                ).press("Space")
                confirm.focus()
                expect(confirm).to_be_focused()
                self.assertGreaterEqual(confirm.bounding_box()["height"], 44)
                confirm.press("Enter")
                expect(page.get_by_role("status")).to_have_text(
                    "The worker is rechecking the inventory and deleting the messages."
                )
                self.run_delivery(outgoing.pk)
                page.get_by_role("link", name="Refresh status").press("Enter")
                expect(page.get_by_role("status")).to_have_text(
                    "Permanently deleted 2 conversation messages and related records."
                )
                self.assertEqual(
                    self.db(
                        list,
                        TextMessageEvidence.objects.filter(case=case).values_list(
                            "pk", flat=True
                        ),
                    ),
                    [unrelated.pk],
                )

    def run_delivery(self, anchor_id):
        def execute():
            job = ConversationDeletion.objects.get(anchor_id=anchor_id)
            return execute_delivery(job.delivery_id)

        self.assertTrue(self.db(execute))
