"""Browser journeys for image previews, original downloads, and plate readings."""

import re
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urljoin
from uuid import UUID

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from playwright.sync_api import expect

from cases.models import Case
from config.tests.browser_artifacts import capture_png
from config.tests.browser_base import BrowserTestCase, CaseBrowserTestCase
from core.analysis.services import start_run
from core.analysis.tests.test_openai_gateway import OPENAI
from core.analysis.tests.testing import external_grant_kwargs
from core.analysis.worker import process_run
from image.models import ImageEvidence
from image.tests.testing import jpeg_bytes, plate_scene, qr_image, qr_label


@override_settings(PANDECT_AI_GATEWAY=OPENAI)
class PlateBrowserTests(BrowserTestCase):
    artifact_subdirectory = "plate-browser"

    def setUp(self):
        from image.tests.testing import plate_reply

        super().setUp()
        self.owner = self.make_user("plate-browser-owner")
        self.case = Case.objects.create(owner=self.owner, name="Synthetic plate case")
        external_grant_kwargs(self.case, "plate_ocr")
        self.original = plate_scene(distractors=True)
        self.image = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic vehicle plate",
            file=ContentFile(self.original, name="synthetic-plate.jpeg"),
        )
        self.gateway = self.enterContext(
            patch(
                "core.analysis.gateway.GatewayClient.image_json",
                return_value=plate_reply(),
            )
        )

    def test_uncertain_reading_stays_beside_its_marked_region(self):
        from image.tests.testing import plate_fixture, plate_reply

        image = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Fictional plate",
            file=ContentFile(plate_fixture("ambiguous"), name="unclear.png"),
        )
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "plate_ocr",
            [{"kind": "image", "id": str(image.pk)}],
            **external_grant_kwargs(self.case, "plate_ocr"),
        )
        self.gateway.return_value = plate_reply(
            "TEST 4?2",
            partial=True,
            alternatives=("TEST 4B2", "TEST 482"),
            clue="NORTH",
        )
        process_run(run.pk)
        detail = self.url("core:analysis:detail", case_id=self.case.pk, run_id=run.pk)
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.authenticate(page)
                page.goto(detail + "?finding=1")
                reading = page.get_by_text("Partial or uncertain reading · review only")
                expect(reading).to_be_visible()
                for text in ("TEST 4?2", "TEST 4B2, TEST 482", "NORTH"):
                    expect(page.get_by_text(text, exact=True)).to_be_visible()
                expect(page.get_by_text("Derived comparison key")).to_have_count(0)
                region = page.get_by_role(
                    "img", name="Source image with the possible plate region marked"
                )
                expect(region).to_be_visible()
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
                    page.get_by_text("Recognition status", exact=True).evaluate(
                        "node => node.scrollIntoView({block: 'start'})"
                    )
                    self.capture(page, engine, f"plate-uncertain-{width}x{height}")
                page.set_viewport_size({"width": 1440, "height": 900})
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 1441
                )
                page.evaluate("document.documentElement.style.fontSize = ''")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "plate-uncertain-dark")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "plate-uncertain-forced-colors")
                source = page.locator(".analysis-finding-sources").get_by_role(
                    "link", name=re.compile(image.title)
                )
                source.focus()
                expect(source).to_be_focused()
                source.press("Enter")
                expect(
                    page.get_by_role("heading", name=image.title, exact=True)
                ).to_be_visible()
                page.get_by_role("link", name="Back to finding", exact=True).press(
                    "Enter"
                )
                expect(reading).to_be_visible()
                expect(region).to_be_visible()

    def test_queue_hosted_plate_search_inspect_crops_and_original_region(self):
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(
                    self.url("core:analysis:create", case_id=self.case.pk)
                    + "?operation=plate_ocr"
                )
                page.get_by_label("Image · Synthetic vehicle plate", exact=True).check()
                expect(
                    page.get_by_role("checkbox", name="I approve external processing")
                ).to_have_count(0)
                page.get_by_role("button", name="Start analysis", exact=True).click()
                expect(
                    page.get_by_role("status").filter(has_text=re.compile(r"^Queued$"))
                ).to_be_visible()
                run_id = UUID(page.url.rstrip("/").split("/")[-1])
                self.db(process_run, run_id)
                page.reload()
                expect(
                    page.get_by_role("status").filter(has_text=re.compile(r"^Partial$"))
                ).to_be_visible()
                page.goto(self.url("cases:case_detail", case_id=self.case.pk))
                page.get_by_role("link", name="Images", exact=True).click()
                expect(
                    page.get_by_role("heading", name="Images", exact=True)
                ).to_be_visible()
                image_link = page.get_by_role("link", name=self.image.title)
                thumbnail = page.request.get(
                    urljoin(page.url, image_link.locator("img").get_attribute("src"))
                )
                self.assertEqual(thumbnail.status, 200)
                self.assertIn("no-store", thumbnail.headers["cache-control"])
                self.capture(page, engine, "image-gallery")
                for width in (390, 320):
                    page.set_viewport_size({"width": width, "height": 844})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                self.capture(page, engine, "image-gallery-mobile")
                page.set_viewport_size({"width": 1440, "height": 900})
                image_link.click()
                page.get_by_role("link", name="Back to images").click()
                image_link.click()
                plate_text = re.compile(r"^TEST 482\b", re.IGNORECASE)
                finding_row = (
                    page.locator(".analysis-finding-rows li")
                    .filter(has=page.get_by_role("link", name=plate_text))
                    .first
                )
                finding = finding_row.get_by_role("link", name=plate_text)
                expect(finding).to_be_visible()
                expect(finding).not_to_contain_text("Awaiting review")
                expect(finding).to_contain_text("Partial coverage")
                expect(finding).to_contain_text("Plate-likeness:")
                self.assertEqual(
                    finding.evaluate("node => getComputedStyle(node).display"), "flex"
                )
                self.assertEqual(
                    page.locator(".analysis-finding-rows").evaluate(
                        "node => getComputedStyle(node).listStyleType"
                    ),
                    "none",
                )
                expect(
                    page.get_by_text("Processing history", exact=True)
                ).to_be_hidden()
                expect(page.locator(".analysis-history-row:visible")).to_have_count(0)
                finding_row.get_by_role("link", name="Compare with image").press(
                    "Enter"
                )
                expect(
                    finding_row.get_by_role(
                        "img", name="Processed crop used for this reading"
                    )
                ).to_be_visible()
                expect(
                    finding_row.get_by_role(
                        "img", name="Source image with the possible plate region marked"
                    )
                ).to_be_visible()
                self.capture(page, engine, "image-finding-comparison")
                finding_row.get_by_role("link", name="Hide image comparison").click()
                for width, height in ((1440, 900), (390, 844), (320, 844)):
                    page.set_viewport_size({"width": width, "height": height})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    self.capture(page, engine, f"plate-highlights-{width}x{height}")
                finding.focus()
                expect(finding).to_be_focused()
                self.assertNotEqual(
                    finding.evaluate("node => getComputedStyle(node).outlineStyle"),
                    "none",
                )
                finding.press("Enter")
                expect(page.get_by_role("heading", name=plate_text)).to_be_visible()
                preview = page.locator(".analysis-plate-preview")
                expect(preview).to_be_visible()
                response = page.request.get(
                    urljoin(page.url, preview.get_attribute("src"))
                )
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["content-type"], "image/jpeg")
                self.assertIn("private", response.headers["cache-control"])
                self.assertIn("no-store", response.headers["cache-control"])
                region = page.get_by_text("Region on source image", exact=True)
                source_image = page.get_by_role(
                    "img", name="Source image with the possible plate region marked"
                )
                expect(source_image).to_be_visible()
                region.focus()
                expect(region).to_be_focused()
                region.press("Space")
                expect(source_image).to_be_hidden()
                region.press("Space")
                expect(source_image).to_be_visible()
                page.set_viewport_size({"width": 1440, "height": 900})
                toggle = page.get_by_role("link", name="Show weak regions", exact=True)
                toggle.focus()
                expect(toggle).to_be_focused()
                toggle.press("Enter")
                expect(page.locator(".analysis-finding-link")).to_have_count(5)
                page.locator("#finding-link-1").click()
                expect(
                    page.get_by_text(
                        "Below the default plate filter",
                        exact=False,
                    )
                ).to_be_visible()
                self.capture(page, engine, "plate-weak-regions")
                page.get_by_role(
                    "link", name="All findings in this result", exact=True
                ).click()
                page.wait_for_url("**#finding-link-1")
                expect(page.locator("#finding-link-1")).to_be_focused()
                page.get_by_role("link", name="Hide weak regions", exact=True).click()
                expect(page.get_by_role("heading", name=plate_text)).to_be_visible()
                expect(
                    page.get_by_text("Plate-likeness score", exact=True)
                ).to_be_visible()
                expect(source_image).to_be_visible()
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
                    preview.scroll_into_view_if_needed()
                    self.capture(page, engine, f"plate-reading-{width}x{height}")
                page.emulate_media(color_scheme="dark")
                self.capture(page, engine, "plate-reading-dark")
                page.emulate_media(forced_colors="active", reduced_motion="reduce")
                self.capture(page, engine, "plate-reading-forced-colors")
                page.goto(
                    self.url(
                        "core:evidence:detail",
                        case_id=self.case.pk,
                        kind="image",
                        evidence_id=self.image.pk,
                    )
                )
                with page.expect_download() as waiting:
                    page.get_by_role(
                        "link", name="Download original", exact=True
                    ).first.click()
                self.assertEqual(Path(waiting.value.path()).read_bytes(), self.original)
        self.assertTrue(self.gateway.called)


class ImagePreviewBrowserTests(CaseBrowserTestCase):
    def test_qr_regions_open_literal_values_and_return_to_the_exact_source(self):
        import numpy as np

        payload = "https://e.invalid/x?a=b&c=2"
        script = '<script>alert("qr")</script>'
        image = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Exhibit labels",
            file=ContentFile(
                qr_image(np.column_stack((qr_label(script), qr_label(payload)))),
                name="labels.png",
            ),
        )
        original_url = self.url(
            "core:evidence:detail",
            case_id=self.case.pk,
            kind="image",
            evidence_id=image.pk,
        )
        requested = []
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.authenticate(page)
                page.on("request", lambda request: requested.append(request.url))
                page.route("https://e.invalid/**", lambda route: route.abort())
                page.goto(original_url + "?type=image")
                page.get_by_text("Analyze evidence", exact=True).press("Space")
                page.get_by_role("link", name="Read QR codes", exact=True).press(
                    "Enter"
                )
                page.get_by_role("button", name="Start analysis", exact=True).press(
                    "Enter"
                )
                expect(
                    page.get_by_role("status").filter(has_text=re.compile(r"^Queued$"))
                ).to_be_visible()
                self.db(
                    process_run, UUID(page.url.split("?")[0].rstrip("/").split("/")[-1])
                )
                page.reload()
                result_url = page.url
                expect(
                    page.get_by_role("link", name="Back to evidence", exact=True)
                ).to_have_attribute(
                    "href", re.compile(r"\?type=image#evidence-reader$")
                )
                expect(page.get_by_text(script, exact=True)).to_be_visible()
                expect(page.get_by_text(payload, exact=True)).to_be_visible()
                expect(page.locator('a[href*="e.invalid"]')).to_have_count(0)
                page.get_by_text("Compare QR codes with the image", exact=True).press(
                    "Space"
                )
                expect(
                    page.get_by_role("img", name="Source image with QR regions marked")
                ).to_be_visible()
                self.capture(page, engine, "qr-regions")
                entry = page.get_by_role("link", name="QR code · region 2", exact=True)
                entry.focus()
                expect(entry).to_be_focused()
                entry.press("Enter")
                page.wait_for_url("**#finding-*")
                expect(page.locator(".analysis-finding:target")).to_be_focused()
                marked = page.get_by_role(
                    "img", name="Source image with the QR region marked"
                )
                expect(marked).to_be_visible()
                expect(page.get_by_text(payload, exact=True)).to_be_visible()
                expect(page.get_by_text(script, exact=True)).to_have_count(0)
                self.assert_viewport_reflow(page, engine, "qr-source")
                cited = page.get_by_role("region", name="Cited evidence")
                cited.get_by_role("link", name=image.title, exact=True).press("Enter")
                expect(
                    page.get_by_role("heading", name=image.title, exact=True)
                ).to_be_visible()
                page.get_by_role("link", name="Back to finding", exact=True).press(
                    "Enter"
                )
                expect(marked).to_be_visible()
                page.wait_for_load_state("load")
            with (
                self.subTest(engine=engine, javascript=True),
                self.browser_page(engine) as (_, page),
            ):
                self.authenticate(page)
                page.on("request", lambda request: requested.append(request.url))
                page.route("https://e.invalid/**", lambda route: route.abort())
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                page.goto(result_url)
                expect(page.get_by_text(script, exact=True)).to_be_visible()
                expect(page.locator('a[href*="e.invalid"]')).to_have_count(0)
                self.capture(page, engine, "qr-values-dark")
                page.emulate_media(forced_colors="active")
                page.set_viewport_size({"width": 360, "height": 800})
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                page.get_by_role("link", name="QR code · region 1", exact=True).focus()
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 361
                )
                self.capture(page, engine, "qr-values-forced-colors")
                page.emulate_media(forced_colors="none")
                page.evaluate("document.documentElement.style.fontSize = ''")
                page.set_viewport_size({"width": 1440, "height": 900})
                page.evaluate("document.documentElement.style.zoom = '4'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"),
                    page.evaluate("document.documentElement.clientWidth") + 1,
                )
                self.capture(page, engine, "qr-values-zoom")
        self.assertTrue(all(url.startswith(self.live_server_url) for url in requested))

    def test_images_sidebar_viewer_zoom_pan_and_no_javascript(self):
        retained = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic image to inspect",
            file=SimpleUploadedFile(
                "preview.jpeg", jpeg_bytes(size=(2300, 1700)), content_type="image/jpeg"
            ),
        )
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "image_metadata",
            [{"kind": "image", "id": str(retained.pk)}],
        )
        process_run(run.pk)
        gallery = (
            self.url("core:evidence:list", case_id=self.case.pk)
            + "?type=image&view=gallery"
        )
        for engine in self.engines:
            with (
                self.subTest(engine=engine, javascript=True),
                self.browser_page(engine) as (_, page),
            ):
                page.set_viewport_size({"width": 1440, "height": 900})
                self.sign_in(page)
                page.goto(self.url("cases:case_detail", case_id=self.case.pk))
                side_link = page.get_by_role(
                    "navigation", name="Case destinations"
                ).get_by_role("link", name="Images", exact=True)
                expect(side_link).to_have_attribute("href", re.compile("type=image"))
                side_link.click()
                expect(side_link).to_have_attribute("aria-current", "location")
                page.get_by_role("link", name=retained.title, exact=True).click()
                expect(side_link).to_have_attribute("aria-current", "location")
                expect(
                    page.get_by_role("heading", name="Image metadata")
                ).to_be_visible()

                zoom = page.get_by_role("button", name="Zoom in", exact=True)
                zoom.focus()
                expect(zoom).to_be_focused()
                for level in ("150% of fit", "200% of fit", "300% of fit"):
                    zoom.press("Enter")
                    expect(page.locator("[data-image-zoom-status]")).to_have_text(level)
                viewport = page.get_by_role("region", name="Image preview", exact=True)
                viewport.focus()
                offset = viewport.evaluate("node => node.scrollLeft")
                viewport.press("ArrowRight")
                page.wait_for_function(
                    """offset =>
                        document.querySelector('#image-viewer-viewport').scrollLeft
                        > offset""",
                    arg=offset,
                    timeout=3000,
                )
                self.capture(page, engine, "images-workspace-zoomed")
                page.get_by_role("button", name="Reset to fit").press("Enter")
                expect(page.locator("[data-image-zoom-status]")).to_have_text("Fit")
                self.assertEqual(viewport.evaluate("node => node.scrollLeft"), 0)
                self.capture(page, engine, "images-workspace-desktop")
                page.get_by_role("link", name="Back to images").click()
                expect(page).to_have_url(
                    re.compile(r"#image-" + str(retained.pk) + "$")
                )

            with (
                self.subTest(engine=engine, javascript=False),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                page.set_viewport_size({"width": 320, "height": 844})
                self.sign_in(page)
                page.goto(self.url("cases:case_detail", case_id=self.case.pk))
                page.locator(".rail-menu > summary").press("Enter")
                page.get_by_role("link", name="Images", exact=True).click()
                expect(page).to_have_url(gallery)
                expect(page.get_by_label("Search images")).to_be_visible()
                page.get_by_label("State", exact=True).select_option("archived")
                page.get_by_role("button", name="Apply filters", exact=True).press(
                    "Enter"
                )
                expect(
                    page.get_by_role("heading", name="No matching images")
                ).to_be_visible()
                page.get_by_role("link", name="Clear filters", exact=True).press(
                    "Enter"
                )
                expect(page).to_have_url(gallery)
                page.get_by_role("link", name=retained.title, exact=True).click()
                expect(
                    page.get_by_role("img", name=f"Image preview of {retained.title}")
                ).to_be_visible()
                expect(
                    page.get_by_role("heading", name="Image metadata")
                ).to_be_visible()
                expect(page.get_by_role("button", name="Zoom in")).to_have_count(0)
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                metadata = page.get_by_role("region", name="Image metadata")
                metadata.get_by_text("File details", exact=True).click()
                expect(
                    metadata.get_by_text(retained.sha256, exact=True)
                ).to_be_visible()
                self.capture(page, engine, "images-workspace-mobile")
                page.get_by_role("link", name="Back to images").click()
                expect(
                    page.get_by_role("heading", name="Images", exact=True)
                ).to_be_visible()

    def test_image_evidence_preview_and_download(self):
        import io

        from PIL import Image, ImageDraw

        buffer = io.BytesIO()
        with Image.new("RGB", (1280, 720), "#dce9ef") as image:
            drawing = ImageDraw.Draw(image)
            drawing.rectangle((0, 390, 1280, 720), fill="#497d96")
            drawing.rectangle((160, 220, 700, 390), fill="#caad8a")
            drawing.polygon(((120, 220), (430, 80), (740, 220)), fill="#775c54")
            drawing.rectangle((360, 270, 470, 390), fill="#584d4a")
            drawing.rectangle((820, 440, 1180, 470), fill="#dcc8a6")
            drawing.line((900, 390, 900, 580), fill="#655449", width=12)
            drawing.line((1100, 390, 1100, 580), fill="#655449", width=12)
            with Image.new("RGB", (32, 24), "gray") as auxiliary:
                image.save(buffer, format="MPO", append_images=[auxiliary])
        original = buffer.getvalue()
        retained = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic harbour photograph",
            source="Synthetic interface fixture",
            description="Illustration used to validate the image evidence preview.",
            file=SimpleUploadedFile(
                "harbour.jpeg", original, content_type="image/jpeg"
            ),
        )
        unavailable = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Unsupported image",
            file=SimpleUploadedFile("unsupported.svg", b"<svg/>", "image/svg+xml"),
        )
        url = self.url(
            "core:evidence:detail",
            case_id=self.case.pk,
            kind="image",
            evidence_id=retained.pk,
        )
        for engine in self.engines:
            with (
                self.subTest(engine=engine, javascript=False),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(url)
                preview = page.get_by_role(
                    "img", name="Image preview of Synthetic harbour photograph"
                )
                expect(preview).to_be_visible()
                # Playwright can inspect DOM properties even with page scripts disabled.
                self.assertTrue(
                    preview.evaluate("img => img.complete && img.naturalWidth > 0")
                )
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
                    self.assertLessEqual(preview.bounding_box()["width"], width)
                    capture_png(
                        page,
                        path=str(
                            self.artifacts
                            / f"{engine}-image-preview-{width}x{height}.png"
                        ),
                        full_page=width < 1280,
                        animations="disabled",
                    )
                page.set_viewport_size({"width": 1440, "height": 900})
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 1441
                )
                self.capture(page, engine, "image-preview-200-percent-text")
                page.evaluate("document.documentElement.style.fontSize = ''")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "image-preview-dark")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "image-preview-forced-colors")
                    page.emulate_media(forced_colors="none")
                download = page.get_by_role(
                    "link", name="Download original", exact=True
                ).first
                download.focus()
                expect(download).to_be_focused()
                self.assertNotEqual(
                    download.evaluate("node => getComputedStyle(node).outlineStyle"),
                    "none",
                )
                with page.expect_download() as saved:
                    download.press("Enter")
                self.assertEqual(Path(saved.value.path()).read_bytes(), original)

            with (
                self.subTest(engine=engine, javascript=True),
                self.browser_page(engine) as (_, page),
            ):
                self.sign_in(page)
                page.goto(url)
                expect(page.locator("#image-preview-caption")).to_have_text("Preview")
                page.goto(
                    self.url(
                        "core:evidence:detail",
                        case_id=self.case.pk,
                        kind="image",
                        evidence_id=unavailable.pk,
                    )
                )
                expect(page.locator("#image-preview-caption")).to_have_text(
                    "Image preview unavailable. Download the original to inspect it."
                )
                expect(page.locator("[data-image-preview] img")).to_be_hidden()
                expect(
                    page.get_by_role("link", name="Download original", exact=True).first
                ).to_be_visible()
                self.capture(page, engine, "image-preview-unavailable")


class ImageComparisonBrowserTests(CaseBrowserTestCase):
    artifact_subdirectory = "image-comparison"

    def check_previews(self, images, count):
        # Let each reader finish its bounded preview requests before navigating.
        expect(images).to_have_count(count)
        for image in images.all():
            expect(image).to_have_js_property("complete", True)
            expect(image).not_to_have_js_property("naturalWidth", 0)

    def test_pair_review_from_images_and_selected_original(self):
        from urllib.parse import urlsplit

        from image.tests.similarity_scenes import trials

        original, variants = trials("circles", 1003)
        for title, data in (
            ("Winter poster", original),
            ("Window detail", variants["small crop"]),
        ):
            ImageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title=title,
                file=ContentFile(data, name="poster.jpg"),
            )
        gallery = (
            self.url("core:evidence:list", case_id=self.case.pk)
            + "?type=image&view=gallery&state=all"
        )
        for engine in self.engines:
            for scripted in (True, False):
                with (
                    self.subTest(engine=engine, javascript=scripted),
                    self.browser_page(engine, java_script_enabled=scripted) as (
                        _,
                        page,
                    ),
                ):
                    self.authenticate(page)
                    page.goto(gallery)
                    thumbnails = page.locator(".image-gallery img")
                    original_preview = page.locator("[data-image-preview] img")
                    self.check_previews(thumbnails, 2)
                    if not scripted:
                        page.get_by_role("link", name="Winter poster").press("Enter")
                        self.check_previews(original_preview, 1)
                        page.get_by_text("Analyze evidence", exact=True).press("Enter")
                    action = page.get_by_role("link", name="Compare two images")
                    action.focus()
                    expect(action).to_be_focused()
                    action.press("Enter")
                    self.check_previews(
                        page.locator(".image-comparison-choices img"), 2
                    )
                    poster = page.get_by_label("Image · Winter poster", exact=True)
                    start = page.get_by_role(
                        "button", name="Start analysis", exact=True
                    )
                    if scripted:
                        poster.press("Space")
                        start.press("Enter")
                        errors = page.locator("[data-error-summary]")
                        expect(errors).to_be_focused()
                        self.capture(page, engine, "one-selection")
                        errors.get_by_role("link").press("Enter")
                        expect(page.locator("#id_sources_group")).to_be_focused()
                    expect(poster).to_be_checked()
                    page.get_by_label("Image · Window detail", exact=True).press(
                        "Space"
                    )
                    start.press("Enter")
                    expect(
                        page.get_by_role("status").filter(
                            has_text=re.compile("^Queued$")
                        )
                    ).to_be_visible()
                    run_id = UUID(urlsplit(page.url).path.rstrip("/").split("/")[-1])
                    self.db(process_run, run_id)
                    page.reload()
                    lead = page.get_by_role(
                        "heading", name="Possible visual reuse", level=1
                    )
                    expect(lead).to_be_visible()
                    expect(
                        page.get_by_text("even when the text differs")
                    ).to_be_visible()
                    pair = page.locator(".analysis-media-pair")
                    expect(pair.locator("svg rect")).to_have_count(2)
                    self.check_previews(pair.get_by_role("img"), 2)
                    if scripted:
                        self.check_layout(page, engine, pair)
                    page.get_by_text("Finding details", exact=True).press("Enter")
                    expect(
                        page.get_by_text("Consistent point pairs", exact=True)
                    ).to_be_visible()
                    expect(
                        page.get_by_text(
                            "Lowest quarter detail correlation", exact=True
                        )
                    ).to_be_visible()
                    for title in ("Winter poster", "Window detail"):
                        source = pair.get_by_role("link", name=re.compile(title))
                        source.focus()
                        expect(source).to_be_focused()
                        source.press("Enter")
                        expect(
                            page.get_by_role("heading", name=title, level=1)
                        ).to_be_visible()
                        self.check_previews(original_preview, 1)
                        page.get_by_role("link", name="Back to comparison").press(
                            "Enter"
                        )
                        expect(lead).to_be_visible()
                        self.check_previews(pair.get_by_role("img"), 2)
                    page.get_by_role("link", name="Back to evidence", exact=True).press(
                        "Enter"
                    )
                    if not scripted:
                        self.check_previews(original_preview, 1)
                        page.get_by_role("link", name="Back to images").press("Enter")
                    expect(
                        page.get_by_role("heading", name="Images", level=1)
                    ).to_be_visible()
                    self.assertIn("state=all", page.url)
                    self.check_previews(thumbnails, 2)

    def test_reopen_from_filtered_second_page_and_return_after_review(self):
        from urllib.parse import parse_qs, urlsplit

        from core.evidence.collection import PAGE_SIZE
        from image.tests.similarity_scenes import trials

        original, variants = trials("circles", 1003)

        def add(title, data):
            return ImageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title=title,
                file=ContentFile(data, name="poster.jpg"),
            )

        first = add("Winter poster", original)
        second = add("Window detail", variants["small crop"])
        filler = jpeg_bytes()
        for n in range(PAGE_SIZE):
            add(f"Winter view {n}", filler)

        run, _ = start_run(
            self.owner,
            self.case.pk,
            "image_similarity",
            [{"kind": "image", "id": str(item.pk)} for item in (first, second)],
        )
        process_run(run.pk)
        gallery = (
            self.url("core:evidence:list", case_id=self.case.pk)
            + "?type=image&view=gallery&state=all&q=Winter&page=2"
        )
        for engine in self.engines:
            for scripted in (True, False):
                with (
                    self.subTest(engine=engine, javascript=scripted),
                    self.browser_page(engine, java_script_enabled=scripted) as (
                        _,
                        page,
                    ),
                ):
                    self.authenticate(page)
                    page.goto(gallery)
                    self.check_previews(page.locator(".image-gallery img"), 1)
                    thumbnail = page.locator(f"#image-{first.pk}")
                    thumbnail.press("Enter")
                    self.check_previews(page.locator("[data-image-preview] img"), 1)
                    page.get_by_role(
                        "link", name="Saved comparisons", exact=True
                    ).press("Enter")
                    comparison = page.locator(f"#image-comparison-{run.pk}")
                    expect(comparison).to_contain_text("Window detail")
                    if scripted:
                        self.check_previews(page.locator("[data-image-preview] img"), 1)
                        comparison.scroll_into_view_if_needed()
                        self.capture(page, engine, "saved-pairs")
                    comparison.press("Enter")
                    pair = page.locator(".analysis-media-pair")
                    self.check_previews(pair.get_by_role("img"), 2)
                    pair.get_by_role("link", name=re.compile("Window detail")).press(
                        "Enter"
                    )
                    self.check_previews(page.locator("[data-image-preview] img"), 1)
                    page.get_by_role("link", name="Back to comparison").press("Enter")
                    self.check_previews(pair.get_by_role("img"), 2)
                    radio = page.get_by_role("radio", name="Leave unresolved")
                    radio.press("Space")
                    expect(radio).to_be_checked()
                    if scripted:
                        self.capture(page, engine, "reuse-decision")
                    page.get_by_role("button", name="Save decision").press("Enter")
                    expect(
                        page.get_by_text("Unresolved", exact=True).first
                    ).to_be_visible()
                    page.get_by_role("link", name="Back to saved comparisons").press(
                        "Enter"
                    )
                    expect(comparison).to_be_visible()
                    self.assertEqual(
                        urlsplit(page.url).fragment, f"image-comparison-{run.pk}"
                    )
                    page.get_by_role("link", name="Back to images").press("Enter")
                    expect(thumbnail).to_be_visible()
                    self.assertEqual(urlsplit(page.url).fragment, f"image-{first.pk}")
                    self.assertEqual(
                        parse_qs(urlsplit(page.url).query),
                        parse_qs(urlsplit(gallery).query),
                    )
                    thumbnail.press("Enter")
                    page.get_by_role(
                        "link", name="Saved comparisons", exact=True
                    ).press("Enter")
                    expect(comparison).to_be_visible()
                    search = page.locator("#evidence-query")
                    search.fill("poster")
                    if not scripted:
                        search.press("Enter")
                    expect(page).to_have_url(re.compile(r"[?&]q=poster(?:&|#|$)"))
                    comparison.press("Enter")
                    page.get_by_role("link", name="Back to saved comparisons").press(
                        "Enter"
                    )
                    expect(comparison).to_be_visible()
                    self.assertEqual(
                        parse_qs(urlsplit(page.url).query).get("q"), ["poster"]
                    )
                    self.assertNotIn("page", parse_qs(urlsplit(page.url).query))

    def test_generated_scan_study_keeps_one_position_and_both_originals(self):
        from image.tests.form_scans import render_trial

        html = render_trial()
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                page.set_content(html)
                page.set_viewport_size({"width": 1240, "height": 850})
                crops = page.locator(".crop img:visible")
                self.check_previews(crops, 2)
                self.capture(page, engine, "form-scan")
                for field in ("Total", "Date", "Approval"):
                    page.get_by_role("radio", name=field, exact=True).press("Space")
                    expect(page.get_by_role("heading", name=field)).to_be_visible()
                    page.get_by_role("radio", name="Scan A").press("Space")
                    expect(crops).to_have_count(1)
                    first = crops.bounding_box()
                    page.get_by_role("radio", name="Scan B").press("Space")
                    expect(crops).to_have_count(1)
                    self.assertEqual(crops.bounding_box(), first)
                    page.get_by_role("radio", name="Side by side").press("Space")
                    expect(crops).to_have_count(2)
                page.locator("summary:visible").first.press("Enter")
                expect(
                    page.locator(".marked-image-preview:visible rect")
                ).to_have_count(2)
                for width in (1240, 390, 320):
                    page.set_viewport_size({"width": width, "height": 844})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                for key in ("A", "B"):
                    page.get_by_role("link", name=f"Open original {key}").press("Enter")
                    original = page.locator(f"#original-{key.lower()}")
                    original.get_by_role("checkbox").press("Space")
                    expect(original.get_by_role("img")).to_have_js_property(
                        "width", 760
                    )
                    original.get_by_role("link").press("Enter")

    def check_layout(self, page, engine, pair):
        for width, height in (
            (1440, 900),
            (1440, 1024),
            (768, 1024),
            (390, 844),
            (320, 844),
        ):
            page.set_viewport_size({"width": width, "height": height})
            pair.scroll_into_view_if_needed()
            self.assertLessEqual(
                page.evaluate("document.documentElement.scrollWidth"), width + 1
            )
            self.capture(page, engine, f"comparison-{width}x{height}")
        page.set_viewport_size({"width": 1440, "height": 900})
        for style in ("font-size: 200%", "zoom: 4"):
            page.evaluate(
                "style => document.documentElement.style.cssText = style", style
            )
            self.assertLessEqual(
                page.evaluate("document.documentElement.scrollWidth"),
                page.evaluate("document.documentElement.clientWidth") + 1,
            )
        page.evaluate("document.documentElement.style.cssText = ''")
        page.emulate_media(color_scheme="dark", reduced_motion="reduce")
        pair.scroll_into_view_if_needed()
        self.capture(page, engine, "comparison-dark")
        if engine == "chromium":
            page.emulate_media(forced_colors="active")
            self.capture(page, engine, "comparison-forced-colors")
