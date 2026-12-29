"""Read synthetic originals and seek recordings in both supported browsers."""

from itertools import product
from urllib.parse import parse_qs, urljoin, urlsplit

from django.core.files.base import ContentFile
from playwright.sync_api import expect

from audio.models import AudioEvidence
from cases.models import Case, CaseMembership
from config.tests.browser_base import BrowserTestCase, CaseBrowserTestCase
from core.analysis.services import start_run
from core.analysis.tests.testing import wav_bytes
from core.analysis.worker import process_run
from document.models import DocumentEvidence
from document.tests.test_analysis import pdf_bytes
from document.tests.test_references import iped_csv, iped_row, message
from document.tests.test_transactions import reviewed_statement


class ReferenceBrowserTests(CaseBrowserTestCase):
    artifact_subdirectory = "reference-browser"

    def original(self, name, content):
        return DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title=name,
            file=ContentFile(content, name=name),
        )

    def finish(self, page, javascript):
        page.get_by_role("button", name="Start analysis").press("Enter")
        expect(page.get_by_role("button", name="Cancel processing")).to_be_visible()
        self.db(process_run, urlsplit(page.url).path.rstrip("/").split("/")[-1])
        if not javascript:
            page.get_by_role("link", name="Refresh status").press("Enter")

    def test_keyboard_recheck_opens_the_newly_supplied_message(self):
        for name in ("alpha", "beta"):
            self.original(
                name + ".eml", message(name, "In-Reply-To: <absent@test>\r\n")
            )
        self.original("arrival.eml", message("absent"))
        chooser = self.url("core:analysis:create", case_id=self.case.pk)
        for engine, javascript in product(self.engines, (True, False)):
            with (
                self.subTest(engine=engine, javascript=javascript),
                self.browser_page(engine, java_script_enabled=javascript) as (_, page),
            ):
                self.authenticate(page)
                capture = engine if javascript else engine + "-no-js"
                page.goto(chooser)
                page.get_by_role(
                    "link", name="Check email references", exact=True
                ).press("Enter")
                for label in ("alpha.eml", "beta.eml"):
                    page.get_by_role("checkbox", name=label).press("Space")
                self.finish(page, javascript)
                expect(
                    page.get_by_role("heading", name="No match in selection")
                ).to_be_visible(timeout=15000)
                expect(page.locator(".analysis-source-excerpt")).to_have_count(2)
                self.assert_viewport_reflow(page, capture, "missing")
                page.get_by_role("link", name="alpha.eml · Line 3").press("Enter")
                line = page.locator("#reference-line")
                expect(line).to_be_focused()
                expect(line).to_contain_text("In-Reply-To: <absent@test>")
                self.capture(page, capture, "header")
                page.get_by_role("link", name="Back to finding").press("Enter")
                page.get_by_role("button", name="Add emails and recheck").press("Enter")
                for label in ("alpha.eml", "beta.eml"):
                    expect(page.get_by_role("checkbox", name=label)).to_be_checked()
                addition = page.get_by_role("checkbox", name="arrival.eml")
                expect(addition).not_to_be_checked()
                addition.press("Space")
                self.finish(page, javascript)
                expect(page.get_by_role("heading", name="One candidate")).to_be_visible(
                    timeout=15000
                )
                page.get_by_role("link", name="arrival.eml · Line 2").press("Enter")
                expect(line).to_be_focused()
                expect(line).to_contain_text("Message-ID: <absent@test>")

    def test_report_inventory_page_row_and_return(self):
        self.original("report.pdf", pdf_bytes("Exhibit A", "Exhibit B"))
        self.original(
            "list.csv",
            iped_csv(iped_row("A", "proof.txt", path="=<script>"), iped_row("C")),
        )
        self.original("proof.txt", b"synthetic receipt")
        chooser = self.url("core:analysis:create", case_id=self.case.pk)
        for engine, javascript in product(self.engines, (True, False)):
            with (
                self.subTest(engine=engine, javascript=javascript),
                self.browser_page(engine, java_script_enabled=javascript) as (_, page),
            ):
                self.authenticate(page)
                capture = engine if javascript else engine + "-no-js"
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                page.goto(chooser + "?operation=exhibit_inventory")
                for filename, role in (
                    ("report.pdf", "report"),
                    ("list.csv", "inventory"),
                    ("proof.txt", "auto"),
                ):
                    page.get_by_role("combobox", name=filename).select_option(role)
                self.assert_viewport_reflow(page, capture, "inventory")
                page.get_by_role(
                    "checkbox", name="I checked that this inventory"
                ).press("Space")
                self.finish(page, javascript)
                gap = page.get_by_role(
                    "article", name="Missing from selected inventory"
                )
                expect(gap).to_be_visible(timeout=15000)
                gap.scroll_into_view_if_needed()
                self.capture(page, capture, "exhibit-gap")
                gap.get_by_role("link", name="report.pdf · Page 2").press("Enter")
                expect(page.locator("#document-preview")).to_contain_text("Page 2 of 2")
                page.get_by_role("link", name="Back to comparison").press("Enter")
                expect(
                    gap.get_by_role("link", name="Missing from selected inventory")
                ).to_be_focused()
                row = page.get_by_role("article", name="Possible match")
                row.scroll_into_view_if_needed()
                self.assert_viewport_reflow(page, capture, "possible")
                row.get_by_role("link", name="list.csv · Row 2").press("Enter")
                line = page.locator("#reference-line")
                expect(line).to_be_focused()
                expect(line).to_contain_text("=<script>")
                expect(
                    page.locator("#document-preview a, #document-preview script")
                ).to_have_count(0)
                self.capture(page, capture, "csv")
                page.get_by_role("link", name="Back to comparison").press("Enter")
                expect(row.get_by_role("link", name="Possible match")).to_be_focused()


class OriginalPreviewBrowserTests(BrowserTestCase):
    artifact_subdirectory = "original-preview-browser"

    def setUp(self):
        super().setUp()
        self.owner = self.make_user("original-preview-owner")
        self.case = Case.objects.create(owner=self.owner, name="Synthetic originals")
        self.pdf = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Two-page original",
            file=ContentFile(
                pdf_bytes("Synthetic page one", "Synthetic page two"), name="pages.pdf"
            ),
        )
        self.text = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Escaped text original",
            file=ContentFile(
                b"  <script>source text</script>\r\nSecond line  ", name="text.txt"
            ),
        )
        self.recording = AudioEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic recording",
            file=ContentFile(wav_bytes(seconds=3), name="recording.wav"),
        )
        self.bad = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Encrypted original",
            file=ContentFile(
                pdf_bytes("Encrypted", encrypted=True), name="encrypted.pdf"
            ),
        )

    def detail_url(self, item, kind="document"):
        return self.url(
            "core:evidence:detail", case_id=self.case.pk, kind=kind, evidence_id=item.pk
        )

    def test_email_inspection_uses_inert_keyboard_disclosures(self):
        from document.tests.test_email import manifest_email

        source = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Saved receipt",
            file=ContentFile(manifest_email(), name="receipt.eml"),
        )
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(source.pk)}],
        )
        process_run(run.pk)
        detail = self.url("core:analysis:detail", case_id=self.case.pk, run_id=run.pk)
        remote = []

        def block(route):
            remote.append(route.request.url)
            route.abort()

        for engine, javascript in product(self.engines, (True, False)):
            with (
                self.subTest(engine=engine, javascript=javascript),
                self.browser_page(engine, java_script_enabled=javascript) as (_, page),
            ):
                self.authenticate(page)
                capture = engine if javascript else f"{engine}-no-js"
                page.route("https://example.test/**", block)
                for label, url in (
                    ("preview", self.detail_url(source)),
                    ("result", detail + "?finding=1"),
                ):
                    page.goto(url)
                    parts = page.get_by_text("Skipped email parts (4)", exact=True)
                    parts.press("Enter")
                    expect(parts).to_be_focused()
                    expect(
                        page.get_by_text("forwarded.eml", exact=True)
                    ).to_be_visible()
                    raw = page.get_by_text("Raw email headers", exact=True)
                    page.keyboard.press("Tab")
                    expect(raw).to_be_focused()
                    page.keyboard.press("Enter")
                    expect(
                        page.get_by_text("https://example.test/remote")
                    ).to_be_visible()
                    expect(
                        page.locator('details a[href*="example.test"]')
                    ).to_have_count(0)
                    for width, height in (
                        (1440, 900),
                        (1440, 1024),
                        (768, 1024),
                        (390, 844),
                        (320, 844),
                    ):
                        page.set_viewport_size({"width": width, "height": height})
                        parts.evaluate("node => node.scrollIntoView({block: 'start'})")
                        self.assertLessEqual(
                            page.evaluate("document.documentElement.scrollWidth"),
                            width + 1,
                        )
                        self.capture(page, capture, f"email-{label}-{width}x{height}")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                raw.scroll_into_view_if_needed()
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                self.capture(page, capture, "email-dark-zoom")
                page.emulate_media(forced_colors="active")
                self.capture(page, capture, "email-forced")
                self.assertEqual(remote, [])

    def test_statement_cell_opens_exact_page_and_returns(self):
        source = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic account statement",
            file=ContentFile(reviewed_statement(), name="statement.pdf"),
        )
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(source.pk)}],
        )
        process_run(run.pk)
        url = self.url("core:analysis:detail", case_id=self.case.pk, run_id=run.pk)
        for engine, javascript in product(self.engines, (True, False)):
            with (
                self.subTest(engine=engine, javascript=javascript),
                self.browser_page(engine, java_script_enabled=javascript) as (_, page),
            ):
                self.authenticate(page)
                page.goto(url)
                page.get_by_role("link", name="Review 7 statement rows").press("Enter")
                capture = engine if javascript else f"{engine}-no-js"
                table = page.get_by_role("table", name="Statement activity")
                expect(table).to_be_visible()
                expect(
                    page.get_by_text("Totals withheld.", exact=False)
                ).to_be_visible()
                expect(table.get_by_text("Unclear posting date")).to_be_visible()
                expect(table.get_by_text("Payment unconfirmed")).to_be_visible()
                amount = table.get_by_role("link", name="+2.00", exact=True)
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    amount.focus()
                    expect(amount).to_be_focused()
                    amount.scroll_into_view_if_needed()
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    self.capture(page, capture, f"statement-{width}x{height}")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                amount.scroll_into_view_if_needed()
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                self.capture(page, capture, "statement-dark-zoom")
                page.emulate_media(forced_colors="active")
                self.capture(page, capture, "statement-forced")
                page.emulate_media(forced_colors="none", color_scheme="light")
                amount.press("Enter")
                expect(
                    page.get_by_text("Marked on page 2", exact=False)
                ).to_be_visible()
                image = page.get_by_role(
                    "img",
                    name="Original PDF page with the selected statement text marked",
                )
                expect(image).to_have_js_property("naturalWidth", 1360)
                expect(page.locator("#document-preview rect")).to_have_count(1)
                self.capture(page, capture, "statement-marked-mobile")
                page.set_viewport_size({"width": 1440, "height": 900})
                self.capture(page, capture, "statement-marked-desktop")
                page.get_by_role("link", name="Back to statement").press("Enter")
                expect(amount).to_be_focused()
                expect(table.get_by_role("link", name="Amount (CAD)")).to_be_visible()
                duplicate = table.get_by_role("row").filter(
                    has_text="Possible duplicate"
                )
                compare = duplicate.get_by_role("link", name="Compare item 1, line 1")
                compare.press("Enter")
                purchase = table.get_by_role("link", name="1", exact=True)
                expect(purchase).to_be_focused()
                expect(table.get_by_role("link", name="-12.30")).to_be_visible()
                self.capture(page, capture, "statement-compare")

    def test_long_pdf_name_and_zoom_preserve_the_original_and_page(self):
        name = "Station_directory_" * 11 + "signed.pdf"
        DocumentEvidence.objects.filter(pk=self.pdf.pk).update(
            title=name, original_filename=name
        )
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.set_viewport_size({"width": 390, "height": 844})
                page.goto(self.detail_url(self.pdf))
                number = page.get_by_label("Page number", exact=True).bounding_box()
                go = page.get_by_role("button", name="Go to page").bounding_box()
                self.assertLess(abs(number["y"] - go["y"]), 4)
                title = page.get_by_role("heading", level=1)
                expect(title).to_have_text(name)
                toggle = page.locator(".title-toggle")
                expect(toggle).to_have_attribute("aria-expanded", "false")
                expect(toggle).to_be_visible()
                height = title.bounding_box()["height"]
                toggle.press("Enter")
                expect(toggle).to_have_attribute("aria-expanded", "true")
                self.assertGreater(title.bounding_box()["height"], height)
                toggle.press("Enter")
                area = page.get_by_role("region", name="PDF page preview")
                preview = area.get_by_role("img", name=f"Page 1 of {name}")
                expect(preview).to_have_js_property("naturalWidth", 400)
                expect(preview).to_be_in_viewport()
                page.get_by_role("button", name="Zoom in").press("Enter")
                expect(area).to_have_attribute("tabindex", "0")
                area.focus()
                area.press("ArrowRight")
                page.wait_for_function(
                    "document.querySelector('#image-viewer-viewport').scrollLeft > 0"
                )
                page.get_by_role("button", name="Reset to fit").press("Enter")
                page.get_by_role("link", name="Next page", exact=True).press("Enter")
                expect(
                    area.get_by_role("img", name=f"Page 2 of {name}")
                ).to_have_js_property("naturalWidth", 400)

    def test_pdf_text_and_recording_readers_without_javascript(self):
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(self.detail_url(self.pdf))
                preview = page.get_by_role("img", name="Page 1 of Two-page original")
                expect(preview).to_be_visible()
                page.wait_for_function(
                    "document.querySelector('#document-preview img').naturalWidth > 0"
                )
                next_page = page.get_by_role("link", name="Next page", exact=True)
                next_page.focus()
                expect(next_page).to_be_focused()
                next_page.press("Enter")
                expect(page.get_by_text("Page 2 of 2", exact=True)).to_be_visible()
                expect(
                    page.get_by_role("img", name="Page 2 of Two-page original")
                ).to_have_js_property("naturalWidth", 400)
                page.goto(
                    self.detail_url(self.pdf) + "?q=original&state=all&document_page=2"
                )
                page.get_by_label("Page number", exact=True).fill("1")
                page.get_by_role("button", name="Go to page", exact=True).press("Enter")
                expect(page.get_by_text("Page 1 of 2", exact=True)).to_be_visible()
                self.assertEqual(
                    parse_qs(urlsplit(page.url).query),
                    {"q": ["original"], "state": ["all"], "document_page": ["1"]},
                )
                page.goto(
                    self.detail_url(self.pdf) + "?q=original&state=all&document_page=99"
                )
                expect(
                    page.get_by_text("That page is not in this document.", exact=False)
                ).to_be_visible()
                self.capture(page, engine, "pdf-invalid-page")
                page.get_by_role("link", name="Open first page", exact=True).press(
                    "Enter"
                )
                expect(page.get_by_text("Page 1 of 2", exact=True)).to_be_visible()
                self.assertEqual(
                    parse_qs(urlsplit(page.url).query),
                    {"q": ["original"], "state": ["all"]},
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
                    self.capture(page, engine, f"pdf-{width}x{height}")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                expect(page.get_by_label("Page number", exact=True)).to_be_visible()
                self.capture(page, engine, "pdf-200-percent-text")
                page.evaluate("document.documentElement.style.fontSize = ''")
                page.goto(self.detail_url(self.text))
                expect(
                    page.get_by_role("region", name="Decoded document text")
                ).to_have_text("  <script>source text</script>\nSecond line  ")
                self.assertEqual(page.locator(".evidence-original script").count(), 0)
                self.capture(page, engine, "utf8-320")
                page.goto(self.detail_url(self.bad))
                expect(
                    page.get_by_text("This PDF is encrypted.", exact=False)
                ).to_be_visible()
                expect(
                    page.get_by_role("link", name="Download original", exact=True)
                ).to_be_visible()
                self.capture(page, engine, "encrypted-fallback-320")
                page.goto(self.detail_url(self.recording, "audio"))
                audio = page.get_by_label("Play Synthetic recording", exact=True)
                expect(audio).to_be_visible()
                audio.evaluate("node => { node.preload = 'metadata'; node.load(); }")
                expect(audio).to_have_js_property("duration", 3)
                audio.evaluate("node => { node.currentTime = 1.5; }")
                expect(audio).to_have_js_property("currentTime", 1.5)
                source = page.locator("audio source").get_attribute("src")
                response = page.request.get(
                    urljoin(page.url, source), headers={"Range": "bytes=20-39"}
                )
                self.assertEqual(response.status, 206)
                self.assertEqual(len(response.body()), 20)
                self.capture(page, engine, "audio-320")

    def test_native_recording_playback_and_pdf_appearance(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(self.detail_url(self.recording, "audio"))
                audio = page.get_by_label("Play Synthetic recording", exact=True)
                audio.evaluate("node => node.play()")
                expect(audio).to_have_js_property("paused", False)
                audio.evaluate("node => { node.pause(); node.currentTime = 1.5; }")
                expect(audio).to_have_js_property("currentTime", 1.5)
                page.set_viewport_size({"width": 390, "height": 844})
                self.capture(page, engine, "audio-playing-390")
                page.goto(self.detail_url(self.pdf))
                expect(
                    page.get_by_role("img", name="Page 1 of Two-page original")
                ).to_have_js_property("naturalWidth", 400)
                page.emulate_media(color_scheme="dark")
                self.capture(page, engine, "pdf-dark-390")
                page.emulate_media(forced_colors="active")
                self.capture(page, engine, "pdf-forced-colors-390")

    def test_compare_pdf_text_and_return_from_exact_sources_without_javascript(self):
        from core.analysis.worker import process_run
        from document.tests.test_comparison import extract

        first, _ = extract(
            self.case, "Dock notice", "Safety notice.", "Bay 4 is shut at 8 am."
        )
        extract(
            self.case, "Crew notice", "Safety notice.", "Bay 4 is shut at 9 am.", None
        )
        chooser = self.url("core:analysis:create", case_id=self.case.pk)
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.authenticate(page)
                page.goto(f"{chooser}?source=document:{first.pk}")
                page.get_by_role("link", name="Compare PDF text", exact=True).press(
                    "Enter"
                )
                dock = page.get_by_role("checkbox", name="Dock notice")
                dock.focus()
                expect(dock).to_be_focused()
                dock.press("Space")
                start = page.get_by_role("button", name="Start analysis")
                start.press("Enter")
                expect(
                    page.get_by_text("Choose text from two different PDFs.").first
                ).to_be_visible()
                expect(dock).to_be_checked()
                page.get_by_role("checkbox", name="Crew notice").press("Space")
                start.press("Enter")
                refresh = page.get_by_role("link", name="Refresh status")
                expect(refresh).to_be_visible()
                self.db(process_run, urlsplit(page.url).path.rstrip("/").split("/")[-1])
                refresh.press("Enter")
                changed = page.get_by_role("article", name="Possible wording change")
                expect(changed).to_be_visible()
                expect(changed).to_contain_text("Bay 4 is shut at 8 am.")
                expect(changed).to_contain_text("Bay 4 is shut at 9 am.")
                expect(changed.locator("mark")).to_have_text(["9", "8"])
                self.assert_viewport_reflow(page, engine, "comparison")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "comparison-dark")
                page.emulate_media(forced_colors="active")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                self.capture(page, engine, "comparison-zoom-forced-colors")
                page.set_viewport_size({"width": 1440, "height": 900})
                changed.get_by_role("link", name="Open original").first.press("Enter")
                expect(page.get_by_text("Page 2 of 3", exact=True)).to_be_visible()
                page.get_by_role("link", name="Back to comparison").press("Enter")
                expect(
                    changed.get_by_role("link", name="Possible wording change")
                ).to_be_focused()
                gap = page.get_by_role("article", name="Page without native text")
                gap.get_by_role("link", name="Crew notice", exact=True).press("Enter")
                expect(
                    page.get_by_role("heading", name="Page 3 · no native text")
                ).to_be_visible()
                page.get_by_role("link", name="Back to comparison").press("Enter")
                expect(
                    gap.get_by_role("link", name="Page without native text")
                ).to_be_focused()

    def test_viewer_loses_subsequent_preview_access(self):
        viewer = self.make_user("original-preview-viewer")
        CaseMembership.objects.create(case=self.case, user=viewer)
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page, user=viewer)
                page.goto(self.detail_url(self.pdf))
                image = page.get_by_role("img", name="Page 1 of Two-page original")
                expect(image).to_be_visible()
                source = urljoin(page.url, image.get_attribute("src"))
                self.assertEqual(page.request.get(source).status, 200)
                self.db(
                    CaseMembership.objects.filter(case=self.case, user=viewer).delete
                )
                self.assertEqual(page.request.get(source).status, 404)
                self.db(CaseMembership.objects.create, case=self.case, user=viewer)
