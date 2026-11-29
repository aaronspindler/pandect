"""Open a reviewed message's highlighted screenshot through its real reader."""

from datetime import date
from io import BytesIO
from uuid import uuid4

from django.core.files.base import ContentFile
from django.urls import reverse
from django.utils import timezone
from PIL import Image, ImageDraw
from playwright.sync_api import expect

from cases.models import Case
from config.tests.browser_base import BrowserTestCase
from image.models import ImageEvidence
from people.models import Person
from phone.models import (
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
