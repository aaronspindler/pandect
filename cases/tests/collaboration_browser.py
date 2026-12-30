"""Explicit Playwright journeys for case collaboration."""

import re
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from django.contrib.auth.models import Permission
from django.core import mail
from django.utils import timezone
from playwright.sync_api import expect

from cases.models import Case, CaseInvitation, CaseMembership, DigestSubscription
from config.tests.browser_base import CaseBrowserTestCase
from core.case_search.tests.fixtures import indexed
from core.task_delivery import execute_delivery
from document.models import DocumentEvidence
from people.models import Person
from text.models import TextEvidence


class CaseCollaborationBrowserTests(CaseBrowserTestCase):
    def test_opt_in_reopen_the_source_and_stop_digests_without_scripts(self):
        # Exercise the real delivery claim against a completed UTC window.
        midnight = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        for engine in self.engines:
            viewer = self.make_user("reviewer-" + engine)
            member = CaseMembership.objects.create(case=self.case, user=viewer)
            inbox = self.url("cases:digests", case_id=self.case.pk)
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(self.url("core:analysis:index", case_id=self.case.pk))
                page.get_by_role("link", name="Case digests", exact=True).press("Enter")
                page.get_by_role(
                    "link", name=f"Offer digest to {viewer.username}"
                ).press("Enter")
                page.get_by_label("Weekly cutoff").select_option(
                    str(midnight.weekday())
                )
                page.get_by_label("Topics").select_option("evidence")
                page.get_by_role("button", name="Offer weekly digest").press("Enter")
                expect(page.get_by_text("Offered", exact=False).last).to_be_visible()
            source = self.make_text_record(f"Gate reopening notice · {engine}")
            TextEvidence.objects.filter(pk=source.pk).update(
                created_at=midnight - timedelta(hours=1)
            )
            with self.browser_page(engine, java_script_enabled=False) as (_, page):
                self.sign_in(page, viewer)
                page.goto(inbox)
                with patch("cases.digest_views.timezone") as clock:
                    clock.now.return_value = midnight - timedelta(days=1)
                    page.get_by_role("button", name="Start my digests").press("Enter")
                    expect(
                        page.get_by_text("Your first digest", exact=False)
                    ).to_be_visible()
                plan = self.db(DigestSubscription.objects.get, membership=member)
                self.db(execute_delivery, plan.delivery_id)
                page.reload()
                page.locator(".record-list a").first.press("Enter")
                expect(
                    page.get_by_role("heading", name="Weekly digest", exact=True)
                ).to_be_visible()
                self.assert_viewport_reflow(page, engine, "weekly-digest")
                page.get_by_role("link", name=source.title).press("Enter")
                page.get_by_role("link", name="Back to digest", exact=True).first.press(
                    "Enter"
                )
                expect(page.get_by_role("link", name=source.title)).to_be_visible()
                detail = page.url
                page.get_by_role("link", name="Back to case digests").press("Enter")
                page.get_by_text("Stop my digests", exact=True).press("Enter")
                page.get_by_role("button", name="Stop and clear my digests").press(
                    "Enter"
                )
                expect(
                    page.get_by_text("You have no weekly digest", exact=False)
                ).to_be_visible()
                self.assertEqual(page.goto(detail).status, 404)

    def test_admin_case_deletion_requires_review_of_a_concurrent_change(self):
        self.owner.is_staff = self.owner.is_superuser = True
        self.owner.save(update_fields=["is_staff", "is_superuser"])
        for engine in self.engines:
            case = Case.objects.create(owner=self.owner, name="Synthetic case")
            person = Person.objects.create(case=case, first_name="Before")
            url = self.url("admin:cases_case_delete", object_id=case.pk)
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(url)
                submit = page.get_by_role("button", name="Yes, delete this case")
                expect(submit).to_be_visible()
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    self.capture(page, engine, f"admin-case-deletion-{width}x{height}")
                person.first_name = "After"
                self.db(person.save)
                submit.focus()
                submit.press("Enter")
                review = page.get_by_role("link", name="Review the current case")
                expect(review).to_be_visible()
                expect(submit).to_have_count(0)
                self.assertTrue(self.db(Case.objects.filter(pk=case.pk).exists))
                review.click()
                expect(submit).to_be_visible()
                submit.click()
                page.wait_for_url(self.url("admin:cases_case_changelist"))
                self.assertFalse(self.db(Case.objects.filter(pk=case.pk).exists))

    def test_read_only_admin_invitation_journey(self):
        self.owner.is_staff = True
        self.owner.save(update_fields=["is_staff"])
        self.owner.user_permissions.set(
            Permission.objects.filter(codename="view_caseinvitation")
        )
        invitation = CaseInvitation.objects.create(
            case=self.case,
            email="synthetic-invitee@example.com",
            invited_by=self.owner,
            expires_at=timezone.now() + timedelta(days=1),
            token_digest=uuid4().hex * 2,
        )
        invitation_list = self.url("admin:cases_caseinvitation_changelist")
        results_url = f"{invitation_list}?{urlencode({'q': invitation.email})}"
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(invitation_list)
                search = page.get_by_role("textbox", name="Search", exact=True)
                search.fill(invitation.email)
                search.press("Enter")
                page.wait_for_url(results_url, wait_until="domcontentloaded")
                item = page.get_by_role("link", name=invitation.email, exact=True)
                item.focus()
                expect(item).to_be_focused()
                item.press("Enter")
                settings = page.get_by_role("link", name="View on site", exact=True)
                expect(settings).to_be_visible()
                expect(
                    page.get_by_role("button", name="Save", exact=True)
                ).to_have_count(0)
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    self.capture(page, engine, f"invitation-admin-{width}-{height}")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                expect(settings).to_be_visible()
                self.capture(page, engine, "invitation-admin-large-text")
                page.evaluate("document.documentElement.style.fontSize = ''")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "invitation-admin-dark")
                page.emulate_media(color_scheme="light", forced_colors="active")
                self.capture(page, engine, "invitation-admin-forced-colors")
                settings.press("Enter")
                expect(page).to_have_url(
                    self.url("cases:case_settings", case_id=self.case.pk)
                )

    def test_management_and_collaboration_journey(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                self.capture(page, engine, "cases-list")
                page.get_by_role("link", name="Create case", exact=True).first.click()
                name = f"Synthetic browser case {engine}"
                page.get_by_label("Case name", exact=True).fill(name)
                expect(page.get_by_label("Description", exact=True)).to_have_count(0)
                self.capture(page, engine, "case-create")
                page.get_by_role("button", name="Create case", exact=True).click()
                expect(
                    page.get_by_role("heading", name="Case overview", exact=True)
                ).to_be_visible()
                case = self.db(Case.objects.get, name=name, owner=self.owner)
                expect(page).to_have_url(
                    self.url("core:analysis:index", case_id=case.pk)
                )
                expect(page.locator(".case-context")).to_have_text("Case " + name)

                page.goto(self.url("people:create", case_id=case.pk))
                page.get_by_label("First name", exact=True).fill("Alex")
                page.get_by_label("Last name", exact=True).fill("Browser Example")
                expect(page.get_by_label("Notes", exact=True)).to_have_count(0)
                page.get_by_role("button", name="Add person", exact=True).click()
                expect(
                    page.get_by_role("heading", name="Alex Browser Example", exact=True)
                ).to_be_visible()
                self.db(
                    Person.objects.filter(case=case).update,
                    notes="Earlier synthetic context.",
                )
                page.get_by_role("link", name="Edit person", exact=True).click()
                expect(page.get_by_label("Notes", exact=True)).to_have_count(0)
                page.get_by_label("Email", exact=True).fill("alex@example.test")
                page.get_by_role("button", name="Save changes", exact=True).click()
                expect(
                    page.get_by_text("Person details saved.", exact=True)
                ).to_be_visible()
                expect(page.get_by_text("Earlier synthetic context.")).to_be_hidden()
                expect(
                    page.get_by_role("link", name="Delete person", exact=True)
                ).to_be_visible()
                page.get_by_role(
                    "link", name="Delete person"
                ).scroll_into_view_if_needed()
                self.capture(page, engine, "person-delete-entry")
                page.locator("details > summary").filter(
                    has_text="Record details"
                ).click()
                expect(page.get_by_text("Earlier synthetic context.")).to_be_visible()
                self.assertEqual(
                    self.db(Person.objects.get, case=case).email,
                    "alex@example.test",
                )

                page.goto(
                    self.url("core:evidence:create", case_id=case.pk) + "?kind=text"
                )
                title = f"Browser captured source {engine}"
                original = "Synthetic original.\n<untrusted> remains source text."
                page.get_by_label("Title", exact=True).fill(title)
                page.get_by_label("Original text", exact=True).fill(original)
                page.get_by_role("button", name="Save text", exact=True).click()
                expect(
                    page.get_by_role("heading", name=title, exact=True)
                ).to_be_visible()
                expect(page.locator(".original-text")).to_have_text(original)
                record = self.db(TextEvidence.objects.get, case=case, title=title)
                checksum = record.sha256
                self.open_evidence_panel(page, "more")
                page.get_by_role("button", name="Archive", exact=True).click()
                expect(
                    page.get_by_role("status").filter(
                        has_text="Evidence archived. Its original is retained."
                    )
                ).to_be_visible()
                self.open_evidence_panel(page, "more")
                expect(
                    page.get_by_role("button", name="Restore", exact=True)
                ).to_be_visible()
                expect(
                    page.get_by_role("link", name="Edit details", exact=True)
                ).to_have_count(0)
                expect(page.get_by_text("Analyze evidence", exact=True)).to_have_count(
                    0
                )
                expect(page.locator(".original-text")).to_have_text(original)
                page.get_by_role("button", name="Restore", exact=True).click()
                expect(
                    page.get_by_role("status").filter(
                        has_text="Evidence restored to the active collection."
                    )
                ).to_be_visible()
                self.open_evidence_panel(page, "more")
                expect(
                    page.get_by_role("button", name="Archive", exact=True)
                ).to_be_visible()
                expect(
                    page.get_by_role("link", name="Edit details", exact=True)
                ).to_be_visible()
                page.locator(".evidence-more > summary").press("Enter")
                page.locator(".original-text").scroll_into_view_if_needed()
                expect(page.locator(".original-text")).to_have_text(original)
                self.db(record.refresh_from_db)
                self.assertFalse(record.is_archived)
                self.assertEqual(record.sha256, checksum)
                self.db(
                    self.enterContext, indexed(case, [("original", "text", record.pk)])
                )

                page.goto(self.url("core:evidence:list", case_id=case.pk))
                page.get_by_label("Filter evidence", exact=True).fill("captured source")
                page.get_by_label("Filter evidence", exact=True).press("Enter")
                expect(page.locator(".evidence-row")).to_have_count(1)
                expect(page.locator(".evidence-row")).to_contain_text(title)

                page.goto(self.url("core:evidence:create", case_id=case.pk))
                files = [
                    {
                        "name": f"synthetic-{index}.txt",
                        "mimeType": "text/plain",
                        "buffer": f"Synthetic batch original {index}.".encode(),
                    }
                    for index in (1, 2)
                ]
                picker = page.locator("#id_file")
                entries = page.locator(".upload-entry")
                for width, height in ((390, 844), (1440, 900)):
                    page.set_viewport_size({"width": width, "height": height})
                    picker.set_input_files(files[0])
                    expect(picker).to_have_value("")
                    expect(entries).to_have_count(1)
                    entries.get_by_label("Title", exact=True).fill("Discarded draft")
                    entries.get_by_role("button", name="Remove from queue").press(
                        "Enter"
                    )
                    expect(entries).to_have_count(0)
                    expect(picker).to_be_focused()
                    expect(
                        page.locator(".bulk-shared-details > summary")
                    ).to_be_visible()
                    expect(
                        page.get_by_role("button", name="Upload files")
                    ).to_be_hidden()
                    self.assertTrue(
                        page.evaluate(
                            "window.dispatchEvent("
                            "new Event('beforeunload', {cancelable: true}))"
                        )
                    )
                    self.capture(page, engine, f"batch-upload-reset-{width}")
                picker.set_input_files(files)
                expect(entries).to_have_count(2)
                first_entry = entries.first
                first_entry.get_by_text("Source details", exact=True).click()
                first_entry.get_by_label("Source", exact=True).fill(
                    "Synthetic batch source"
                )
                first_entry.get_by_label("Source URL", exact=True).fill("invalid-url")
                page.get_by_role("button", name="Upload files", exact=True).click()
                expect(
                    page.locator('.upload-entry[data-state="failed"]')
                ).to_have_count(1)
                expect(page.locator('.upload-entry[data-state="added"]')).to_have_count(
                    1
                )
                source_input = first_entry.get_by_label("Source URL", exact=True)
                expect(source_input).to_have_attribute("aria-invalid", "true")
                expect(source_input).to_have_attribute(
                    "aria-describedby",
                    first_entry.locator(".upload-status").get_attribute("id"),
                )
                first_entry.get_by_label("Source URL", exact=True).fill(
                    "https://example.com/synthetic-source"
                )
                first_entry.get_by_role(
                    "button", name="Retry this file", exact=True
                ).click()
                expect(page.locator('.upload-entry[data-state="added"]')).to_have_count(
                    2
                )
                expect(source_input).not_to_have_attribute("aria-invalid", "true")
                self.assertEqual(
                    self.db(DocumentEvidence.objects.filter(case=case).count),
                    2,
                )
                self.assertEqual(
                    self.db(
                        DocumentEvidence.objects.get,
                        case=case,
                        original_filename="synthetic-1.txt",
                    ).source,
                    "Synthetic batch source",
                )
                self.capture(page, engine, "batch-upload-recovery")

                guest = self.db(self.make_user, f"browser-guest-{engine}")
                page.goto(self.url("cases:case_settings", case_id=case.pk))
                page.get_by_role("link", name="Invite collaborator", exact=True).click()
                page.get_by_label("Email address", exact=True).fill(guest.email)
                page.get_by_label("Case access", exact=True).select_option("editor")
                self.capture(page, engine, "invitation-create")
                page.get_by_role("button", name="Send invitation", exact=True).click()
                expect(
                    page.get_by_role("heading", name="Case settings")
                ).to_be_visible()
                invitation = self.db(
                    CaseInvitation.objects.get, case=case, email=guest.email
                )
                self.assertFalse(invitation.delivery_failed)
                sent = next(
                    item for item in reversed(mail.outbox) if guest.email in item.to
                )
                token = re.search(r"/invitations/([A-Za-z0-9_-]+)/", sent.body)
                self.assertIsNotNone(token)
                with self.browser_page(engine) as (_, guest_page):
                    self.sign_in(guest_page, guest)
                    guest_page.goto(self.url("invitation_accept", token=token[1]))
                    self.capture(guest_page, engine, "invitation-accept")
                    guest_page.get_by_role(
                        "button", name="Accept invitation", exact=True
                    ).click()
                    expect(guest_page).to_have_url(
                        self.url("core:analysis:index", case_id=case.pk)
                    )
                    expect(
                        guest_page.get_by_role(
                            "heading", name="Case overview", exact=True
                        )
                    ).to_be_visible()
                    expect(guest_page.locator(".case-context")).to_have_text(
                        "Case " + name
                    )
                    self.assertEqual(
                        self.db(CaseMembership.objects.get, case=case, user=guest).role,
                        "editor",
                    )
                    page.goto(self.url("cases:case_settings", case_id=case.pk))
                    page.locator(".record-row").filter(
                        has_text=guest.email
                    ).get_by_role(
                        "link", name=f"Edit role for {guest.username}", exact=True
                    ).click()
                    page.locator("select[name='role']").select_option("viewer")
                    self.capture(page, engine, "collaboration-change-access")
                    page.get_by_role("button", name="Save access", exact=True).click()
                    expect(
                        page.get_by_role("heading", name="Case settings")
                    ).to_be_visible()
                    guest_page.goto(self.evidence_url(record, case=case))
                    expect(
                        guest_page.get_by_role("heading", name=title, exact=True)
                    ).to_be_visible()
                    expect(
                        guest_page.get_by_role("button", name="Archive", exact=True)
                    ).to_have_count(0)
                    expect(
                        guest_page.get_by_role("link", name="Edit details", exact=True)
                    ).to_have_count(0)
                    page.get_by_role(
                        "link",
                        name=f"Remove {guest.username} from this case",
                        exact=True,
                    ).click()
                    self.capture(page, engine, "collaboration-remove")
                    page.get_by_role(
                        "checkbox",
                        name="I understand and want to continue.",
                        exact=True,
                    ).check()
                    page.get_by_role(
                        "button", name="Remove collaborator", exact=True
                    ).click()
                    expect(
                        page.get_by_role("heading", name="Case settings")
                    ).to_be_visible()
                    response = guest_page.goto(self.evidence_url(record, case=case))
                    self.assertEqual(response.status, 404)
                    self.assertFalse(
                        self.db(
                            CaseMembership.objects.filter(case=case, user=guest).exists
                        )
                    )
                self.capture(page, engine, "collaboration-settings")
                page.goto(self.url("cases:case_delete", case_id=case.pk))
                for width, height in ((1440, 900), (390, 844), (320, 844)):
                    page.set_viewport_size({"width": width, "height": height})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    self.capture(page, engine, f"case-delete-{width}")

    def test_conversation_reporting_is_visible_and_saves_without_javascript(self):
        for engine in self.engines:
            case = self.db(
                Case.objects.create, owner=self.owner, name="Synthetic reporting case"
            )
            settings_url = self.url("cases:case_settings", case_id=case.pk)
            reporting_url = settings_url + "#conversation-reporting"
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(settings_url)
                expect(
                    page.get_by_role(
                        "heading",
                        name=re.compile(r"^(Conversation reporting|Case details)$"),
                    )
                ).to_have_text(["Case details", "Conversation reporting"])
                reporting = page.get_by_role("region", name="Conversation reporting")
                timezone_picker = reporting.get_by_label(
                    "Reporting timezone", exact=True
                )
                save = reporting.get_by_role(
                    "button", name="Save conversation reporting"
                )
                expect(reporting).to_contain_text("UTC (default)")
                expect(timezone_picker).to_be_visible()
                expect(page.locator("#advanced-models")).not_to_have_attribute(
                    "open", ""
                )
                expect(
                    reporting.get_by_role(
                        "checkbox", name="Automatically analyze daily conversations"
                    )
                ).to_be_visible()
                expect(save).to_be_visible()

                section_link = page.locator('a[href="#conversation-reporting"]')
                section_link.focus()
                expect(section_link).to_be_focused()
                section_link.press("Enter")
                expect(page).to_have_url(reporting_url)
                expect(reporting.get_by_role("heading", level=2)).to_be_in_viewport()

                if engine == "chromium":
                    page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                    self.capture(page, engine, "conversation-reporting-dark")
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "conversation-reporting-forced-colors")
                    page.emulate_media(
                        color_scheme="light",
                        forced_colors="none",
                    )

                timezone_picker.select_option("America/Toronto")
                save.press("Enter")
                expect(
                    page.get_by_text(
                        "Conversation reporting settings saved.", exact=True
                    )
                ).to_be_visible()
                expect(page).to_have_url(reporting_url)
                expect(timezone_picker).to_have_value("America/Toronto")
                self.db(case.refresh_from_db)
                self.assertEqual(case.reporting_timezone, "America/Toronto")
