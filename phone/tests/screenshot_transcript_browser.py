"""Open a reviewed message's highlighted screenshot through its real reader."""

from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from uuid import uuid4

from django.core.files.base import ContentFile
from django.urls import reverse
from django.utils import timezone
from PIL import Image, ImageDraw
from playwright.sync_api import expect

from cases.models import Case
from config.tests.browser_base import BrowserTestCase
from document.models import DocumentEvidence
from image.models import ImageEvidence
from people.models import Person
from phone.models import (
    CommunicationContext,
    ConversationMessageGroup,
    ConversationMessageMembership,
    ScreenshotMessageContext,
    ScreenshotMessageSource,
    TextMessageEvidence,
)


class ScreenshotTranscriptBrowserTests(BrowserTestCase):
    artifact_subdirectory = "screenshot-transcript-browser"

    def test_estimated_message_links_to_its_region_without_javascript(self):
        self.owner = self.make_user("screenshot-transcript-owner")
        case = Case.objects.create(owner=self.owner, name="Synthetic screenshot case")
        sender = Person.objects.create(case=case, first_name="Alex")
        recipient = Person.objects.create(case=case, first_name="Blair")
        message = TextMessageEvidence.objects.create(
            case=case,
            uploaded_by=self.owner,
            sender=sender,
            recipient=recipient,
            title="Saved screenshot message",
            body="A synthetic text message",
        )
        ScreenshotMessageContext.objects.create(
            case=case,
            message=message,
            import_id=uuid4(),
            app="whatsapp",
            position=0,
            method_version="1",
            estimated_date=date(2026, 11, 12),
            time_set_by=self.owner,
            time_set_at=timezone.now(),
        )

        image = Image.new("RGB", (200, 400), "#20262c")
        ImageDraw.Draw(image).rectangle((50, 100, 150, 200), fill="#ddddcc")
        data = BytesIO()
        image.save(data, format="PNG")
        screenshot = ImageEvidence.objects.create(
            case=case,
            uploaded_by=self.owner,
            title="Retained phone screenshot",
            file=ContentFile(data.getvalue(), name="synthetic-screen.png"),
        )
        ScreenshotMessageSource.objects.create(
            case=case,
            image=screenshot,
            message=message,
            source_sha256=screenshot.sha256,
            position=0,
            side="right",
            region=[0.25, 0.25, 0.75, 0.5],
        )
        path = reverse(
            "phone:conversation_detail",
            args=(case.pk, *sorted((sender.pk, recipient.pk))),
            query={"message": message.pk},
        )

        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(self.live_server_url + path)
                expect(
                    page.get_by_role("heading", name="Thursday, 12 November 2026")
                ).to_be_visible()
                expect(page.get_by_text("Estimated date", exact=True)).to_be_visible()
                page.get_by_text("Message source", exact=True).click()
                page.get_by_role(
                    "link", name="Retained phone screenshot · View message region"
                ).click()
                marked = page.locator("#message-region")
                preview = marked.get_by_role(
                    "img", name="Marked region in the retained screenshot"
                )
                expect(preview).to_be_visible()
                page.wait_for_function(
                    "document.querySelector('#message-region img').naturalWidth > 0"
                )

                for width in (1440, 390):
                    page.set_viewport_size({"width": width, "height": 900})
                    image_box = preview.bounding_box()
                    region_box = marked.locator("rect").evaluate("""rect => {
                        const box = rect.getBBox(), matrix = rect.getScreenCTM();
                        const start = new DOMPoint(box.x, box.y)
                            .matrixTransform(matrix);
                        const end = new DOMPoint(box.x + box.width, box.y + box.height)
                            .matrixTransform(matrix);
                        return {x: start.x, y: start.y,
                                width: end.x - start.x, height: end.y - start.y};
                    }""")
                    self.assertAlmostEqual(
                        region_box["x"] - image_box["x"],
                        image_box["width"] / 4,
                        delta=1,
                    )
                    self.assertAlmostEqual(
                        region_box["y"] - image_box["y"],
                        image_box["height"] / 4,
                        delta=1,
                    )
                    self.assertAlmostEqual(
                        region_box["width"], image_box["width"] / 2, delta=1
                    )
                    self.assertAlmostEqual(
                        region_box["height"], image_box["height"] / 4, delta=1
                    )
                    self.capture(page, engine, f"message-region-{width}")

    def test_confirmed_match_keeps_anchor_time_and_opens_exact_screenshot(self):
        self.owner = self.make_user("matched-screenshot-owner")
        case = Case.objects.create(owner=self.owner, name="Synthetic matched messages")
        sender = Person.objects.create(case=case, first_name="Alex")
        recipient = Person.objects.create(case=case, first_name="Blair")
        clock = datetime(2026, 11, 20, 20, 14, tzinfo=UTC)
        common = {
            "case": case,
            "uploaded_by": self.owner,
            "sender": sender,
            "recipient": recipient,
        }
        anchor = TextMessageEvidence.objects.create(
            **common,
            title="Export message",
            body="Meet at seven.",
            occurred_at=clock,
        )
        export = DocumentEvidence.objects.create(
            case=case,
            uploaded_by=self.owner,
            title="Retained chat export",
            file=ContentFile(b"Synthetic message export", name="chat.csv"),
        )
        CommunicationContext.objects.create(
            case=case,
            message=anchor,
            source_document=export,
            source_sha256=export.sha256,
            source_row=1,
            source_start=0,
            source_end=1,
            parser_version="synthetic-v1",
            timezone="UTC",
            raw_sender="Alex",
        )
        candidate = TextMessageEvidence.objects.create(
            **common,
            title="Screenshot message",
            body="Meet at seven by the lighthouse.",
            occurred_at=clock + timedelta(minutes=2),
        )
        data = BytesIO()
        with Image.new("RGB", (100, 200), "white") as pixels:
            pixels.save(data, format="PNG")
        screenshot = ImageEvidence.objects.create(
            case=case,
            uploaded_by=self.owner,
            title="Retained lighthouse screenshot",
            file=ContentFile(data.getvalue(), name="lighthouse.png"),
        )
        region = ScreenshotMessageSource.objects.create(
            case=case,
            message=candidate,
            image=screenshot,
            source_sha256=screenshot.sha256,
            position=0,
            side="right",
            region=[0.2, 0.3, 0.8, 0.6],
        )
        ScreenshotMessageContext.objects.create(
            case=case,
            message=candidate,
            import_id=uuid4(),
            app="whatsapp",
            position=0,
            method_version="1",
            time_source_kind="image",
            time_source_id=screenshot.pk,
            time_source_sha256=screenshot.sha256,
            time_set_at=timezone.now(),
            time_set_by=self.owner,
            time_zone="UTC",
        )
        group = ConversationMessageGroup.objects.create(
            case=case, sender=sender, recipient=recipient, anchor=anchor
        )
        ConversationMessageMembership.objects.create(
            group=group, message=anchor, matched_by=self.owner, is_anchor_copy=True
        )
        ConversationMessageMembership.objects.create(
            group=group, message=candidate, matched_by=self.owner
        )
        url = self.url(
            "phone:conversation_detail",
            case_id=case.pk,
            first_person_id=min(sender.pk, recipient.pk),
            second_person_id=max(sender.pk, recipient.pk),
        )
        region_url = reverse(
            "core:evidence:detail",
            args=(case.pk, "image", screenshot.pk),
            query={"message_region": region.pk},
            fragment="message-region",
        )
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                page.set_viewport_size({"width": 1440, "height": 900})
                self.sign_in(page)
                page.goto(url)
                rows = page.locator(".conversation-messages [data-message-key]")
                expect(rows).to_have_count(1)
                expect(rows).to_have_attribute("data-message-key", str(group.pk))
                sent_at = rows.locator(".conversation-message-header time")
                expect(sent_at).to_be_visible()
                self.assertEqual(
                    datetime.fromisoformat(sent_at.get_attribute("datetime")), clock
                )

                rows.get_by_role("link", name="Match details", exact=True).click()
                sources = page.get_by_role("region", name="Matched sources")
                expect(sources).to_be_visible()
                expect(
                    sources.get_by_text("The sources show different sent times.")
                ).to_be_visible()
                expect(
                    page.get_by_role("link", name=export.title, exact=True)
                ).to_be_visible()
                exact_source = sources.get_by_role(
                    "link", name=candidate.title, exact=True
                )

                page.set_viewport_size({"width": 390, "height": 844})
                exact_source.click()
                expect(exact_source).to_have_attribute("aria-current", "true")
                expect(rows).to_have_count(1)
                expect(rows).to_have_attribute("data-message-key", str(group.pk))
                self.assertEqual(
                    datetime.fromisoformat(sent_at.get_attribute("datetime")), clock
                )
                expect(page.get_by_text(candidate.body, exact=True)).to_be_visible()
                original_clock = page.locator(
                    "[data-message-panel] .conversation-message-meta time"
                )
                expect(original_clock).to_be_visible()
                self.assertEqual(
                    datetime.fromisoformat(original_clock.get_attribute("datetime")),
                    candidate.occurred_at,
                )
                source_link = page.get_by_role(
                    "link", name=f"{screenshot.title} · View message region", exact=True
                )
                expect(source_link).to_have_attribute("href", region_url)
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 391
                )
                self.capture(page, engine, "matched-screenshot-details")
                source_link.click()
                expect(page.locator("#message-region")).to_be_visible()
