"""Read synthetic originals and seek recordings in both supported browsers."""

import json
import re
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

    def test_assemblyline_report_by_keyboard_and_return_to_verified_pair(self):
        from document.tests.assemblyline_fixtures import (
            FIRST,
            ORIGINAL,
            ROOT,
            submission,
        )

        data = submission()
        full = data["api_response"]
        full["file_tree"][ROOT]["truncated"] = True
        full["results"][FIRST]["result"]["sections"][0]["title_text"] = (
            '<img src="https://ignored.invalid/frame"> Printed copy'
        )
        report = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Dispatch record",
            file=ContentFile(json.dumps(data).encode(), name="report.json"),
        )
        original = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Supply list",
            file=ContentFile(ORIGINAL, name="supplies.txt"),
        )
        viewer = self.make_user("file-reader")
        CaseMembership.objects.create(case=self.case, user=viewer, role="viewer")
        remote = []

        def block(route):
            remote.append(route.request.url)
            route.abort()

        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.authenticate(page, viewer)
                page.route("https://ignored.invalid/**", block)
                page.goto(self.detail_url(report))
                page.get_by_role("link", name="Review Assemblyline report").press(
                    "Enter"
                )
                search = page.get_by_role(
                    "searchbox", name="Find a document", exact=True
                )
                search.fill("supplies.txt")
                search.press("Enter")
                expect(page).to_have_url(re.compile(r"\?q=supplies\.txt$"))
                page.get_by_role("link", name=original.title, exact=True).press("Enter")
                expect(
                    page.get_by_role("heading", name="Root checksum matches")
                ).to_be_visible()
                pair = page.url
                page.get_by_text("Coverage gaps", exact=False).press("Enter")
                expect(
                    page.get_by_text("Truncated or unconfirmed", exact=False)
                ).to_be_visible()
                page.get_by_text("Report references", exact=True).first.press("Enter")
                expect(
                    page.get_by_text("response/supplementary/0", exact=False)
                ).to_be_visible()
                expect(page.get_by_text("Printed copy", exact=False)).to_be_visible()
                expect(page.locator("main img[src*='ignored.invalid']")).to_have_count(
                    0
                )
                self.assert_viewport_reflow(page, engine, "report")
                page.get_by_role("link", name="File 2", exact=True).first.press("Enter")
                expect(page.locator("#report-file-2")).to_be_focused()
                page.get_by_role("link", name=original.title, exact=True).press("Enter")
                expect(
                    page.get_by_text("3 sets of hinges", exact=False)
                ).to_be_visible()
                page.get_by_role("link", name="Back to report check", exact=True).press(
                    "Enter"
                )
                expect(page).to_have_url(pair)
                expect(
                    page.get_by_role("heading", name="Root checksum matches")
                ).to_be_visible()
                page.get_by_role("link", name="Choose another document").press("Enter")
                expect(search).to_have_value("supplies.txt")
        self.assertEqual(remote, [])

    def test_format_check_returns_to_the_matched_original(self):
        from document.tests.test_droid import TIFF, claim, picture, report
        from image.models import ImageEvidence

        image = picture("TIFF")
        scan = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Parcel scan",
            file=ContentFile(image, name="scan.jpg"),
        )
        data = report(
            claim(1, image, TIFF, mismatch=True),
            claim(2, b"unselected", TIFF, digest=""),
        )
        DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Format inventory",
            file=ContentFile(data, name="inventory.csv"),
        )
        chooser = self.url("core:analysis:create", case_id=self.case.pk)
        for engine, javascript in product(self.engines, (True, False)):
            with (
                self.subTest(engine=engine, javascript=javascript),
                self.browser_page(engine, java_script_enabled=javascript) as (_, page),
            ):
                self.authenticate(page)
                capture = engine if javascript else f"{engine}-no-js"
                page.goto(f"{chooser}?source=image:{scan.pk}")
                page.get_by_role(
                    "link", name="Check file formats against DROID", exact=True
                ).press("Enter")
                expect(page.get_by_role("checkbox", name="Parcel scan")).to_be_checked()
                page.get_by_role("checkbox", name="Format inventory").press("Space")
                self.capture(page, capture, "droid-chooser")
                page.get_by_role("button", name="Start analysis").press("Enter")
                expect(
                    page.get_by_role("button", name="Cancel processing")
                ).to_be_visible()
                self.db(process_run, urlsplit(page.url).path.rstrip("/").split("/")[-1])
                if not javascript:
                    page.get_by_role("link", name="Refresh status").press("Enter")
                label = "No preview for reported format"
                found = page.get_by_role("article", name=label)
                expect(found).to_be_visible(timeout=15000)
                expect(found.get_by_text("Tagged Image File Format")).to_be_visible()
                expect(found).to_contain_text("mismatch")
                expect(found.get_by_text("Signature", exact=True)).to_be_visible()
                expect(found.get_by_text("jpg", exact=True)).to_be_visible()
                unbound = page.get_by_role("article", name="Unbound row")
                expect(unbound).to_contain_text("Missing or invalid checksum")
                expect(unbound.get_by_role("link", name="Parcel scan")).to_have_count(0)
                expect(page.locator('[href*="example.invalid"]')).to_have_count(0)
                for theme in ("light", "dark"):
                    page.emulate_media(color_scheme=theme, reduced_motion="reduce")
                    found.scroll_into_view_if_needed()
                    self.assert_viewport_reflow(page, capture, f"droid-{theme}")
                page.emulate_media(forced_colors="active")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                self.capture(page, capture, "droid-forced-zoom")
                found.get_by_role("link", name="Parcel scan", exact=True).press("Enter")
                expect(page.get_by_role("heading", level=1)).to_contain_text(
                    "Parcel scan"
                )
                page.get_by_role("link", name="Back to comparison").press("Enter")
                expect(found.get_by_role("link", name=label)).to_be_focused()
                found.get_by_role("link", name=label).press("Enter")
                expect(page.get_by_role("heading", level=1)).to_have_text(label)
                self.capture(page, capture, "droid-focused")
                page.get_by_role(
                    "link", name="Format inventory", exact=True
                ).first.press("Enter")
                expect(page.get_by_role("heading", level=1)).to_contain_text(
                    "Format inventory"
                )
                page.get_by_role("link", name="Back to finding").press("Enter")
                expect(page.get_by_role("heading", level=1)).to_have_text(label)

    def test_calendar_dates_and_exact_property_return(self):
        from document.tests.test_calendar import MARCH, calendar_file

        source = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Handover invitations",
            file=ContentFile(calendar_file(), name="handover.ics"),
        )
        viewer = self.make_user("calendar-viewer")
        CaseMembership.objects.create(case=self.case, user=viewer, role="viewer")
        remote = []

        def block(route):
            remote.append(route.request.url)
            route.abort()

        for engine, javascript in product(self.engines, (True, False)):
            with (
                self.subTest(engine=engine, javascript=javascript),
                self.browser_page(engine, java_script_enabled=javascript) as (_, page),
            ):
                self.authenticate(page, viewer)
                capture = engine if javascript else f"{engine}-no-js"
                page.route("https://example.test/**", block)
                page.goto(self.detail_url(source) + "?type=document")
                preview = page.locator("#document-preview")
                expect(
                    preview.get_by_text("Calendar invitations", exact=True)
                ).to_be_visible()
                preview.get_by_label("From date").fill(MARCH[0])
                preview.get_by_label("Through date").fill(MARCH[1])
                preview.get_by_role("button", name="Show starts").press("Enter")
                expect(preview.get_by_text("Starts and exceptions")).to_be_visible()
                expect(preview.get_by_text("Moved", exact=True)).to_have_count(2)
                expect(preview.get_by_text("Cancelled", exact=True)).to_have_count(2)
                self.assertEqual(
                    parse_qs(urlsplit(page.url).query)["type"], ["document"]
                )
                event = page.locator("#calendar-event-5")
                event.locator("summary").press("Enter")
                source_link = event.get_by_role("link", name="Line 11", exact=True)
                source_link.press("Enter")
                raw = page.locator("#calendar-line-11")
                expect(raw).to_contain_text(
                    "DTSTART;TZID=America/New_York:20260301T090000"
                )
                expect(raw).to_be_in_viewport()
                self.capture(page, capture, "calendar-source")
                address = page.url
                page.goto("about:blank")
                page.goto(address)
                expect(raw).to_be_in_viewport()
                page.reload()
                expect(page.locator("#calendar-line-11:target")).to_be_visible()
                # Chromium can reset a nested scroll pane on refresh without
                # scripts. The fresh-link check above applies to both modes.
                if javascript or engine == "webkit":
                    expect(raw).to_be_in_viewport()
                raw.get_by_role("link", name="Back to version on line 5").press("Enter")
                expect(event).to_be_in_viewport()
                self.assertEqual(urlsplit(page.url).fragment, "calendar-event-5")
                self.assertEqual(
                    parse_qs(urlsplit(page.url).query)["calendar_to"], [MARCH[1]]
                )
                for theme in ("light", "dark"):
                    page.emulate_media(color_scheme=theme, reduced_motion="reduce")
                    for width, height in (
                        (1440, 900),
                        (1440, 1024),
                        (768, 1024),
                        (390, 844),
                        (320, 844),
                    ):
                        page.set_viewport_size({"width": width, "height": height})
                        preview.evaluate(
                            "node => node.scrollIntoView({block: 'start'})"
                        )
                        self.assertLessEqual(
                            page.evaluate("document.documentElement.scrollWidth"),
                            width + 1,
                        )
                        self.assertLessEqual(
                            preview.evaluate("n => n.scrollWidth - n.clientWidth"), 1
                        )
                        self.capture(
                            page, capture, f"calendar-{theme}-{width}x{height}"
                        )
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                expect(preview.get_by_text("Starts and exceptions")).to_be_visible()
                self.assertLessEqual(
                    preview.evaluate("n => n.scrollWidth - n.clientWidth"), 1
                )
                self.capture(page, capture, "calendar-large-type")
                page.emulate_media(forced_colors="active")
                event.scroll_into_view_if_needed()
                self.capture(page, capture, "calendar-forced")
                preview.get_by_role("link", name="Clear dates").press("Enter")
                expect(preview.get_by_text("Starts and exceptions")).to_have_count(0)
                self.assertNotIn("calendar_from", page.url)
                self.assertEqual(remote, [])

    def test_itinerary_review_returns_from_inert_email_fields(self):
        from document.tests.test_travel import (
            EARLY,
            LATE,
            document,
            email_bytes,
            reservation,
        )

        document(self.case, "First.eml", email_bytes(plain=True))
        document(
            self.case,
            "Later.eml",
            email_bytes(
                2,
                status="Amended",
                depart=LATE,
                markup=reservation(),
                extra='<img src="https://example.test/track"><a href="https://example.test/flight">Open</a>',
            ),
        )
        document(
            self.case, "Final.eml", email_bytes(3, status="Cancelled", depart=LATE)
        )
        chooser = self.url("core:analysis:create", case_id=self.case.pk)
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
                page.route("https://**/*", block)
                page.goto(chooser)
                page.get_by_role(
                    "link", name="Compare flight itineraries", exact=True
                ).press("Enter")
                expect(
                    page.get_by_role("checkbox", name="Two-page original")
                ).to_have_count(0)
                for title in ("Final.eml", "First.eml", "Later.eml"):
                    choice = page.get_by_role("checkbox", name=title)
                    choice.press("Space")
                    expect(choice).to_be_checked()
                self.capture(page, capture, "flight-selection")
                page.get_by_role("button", name="Start analysis").press("Enter")
                expect(
                    page.get_by_role("button", name="Cancel processing")
                ).to_be_visible()
                self.db(process_run, urlsplit(page.url).path.rstrip("/").split("/")[-1])
                if not javascript:
                    page.get_by_role("link", name="Refresh status").press("Enter")
                revision = page.locator("#finding-2")
                expect(revision).to_contain_text("Amended itinerary", timeout=15000)
                expect(revision).to_contain_text("Departure changed")
                expect(revision).to_contain_text("Conflicting markup")
                expect(page.locator("#finding-3")).to_contain_text(
                    "Cancelled itinerary"
                )
                departure = revision.get_by_role("link", name="Departure", exact=True)
                departure.focus()
                self.assert_viewport_reflow(page, capture, "flight-comparison")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                departure.scroll_into_view_if_needed()
                self.capture(page, capture, "flight-dark")
                page.emulate_media(forced_colors="active")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                self.capture(page, capture, "flight-zoom")
                page.emulate_media(forced_colors="none")
                page.evaluate("document.documentElement.style.fontSize = ''")
                departure.press("Enter")
                cited = page.locator("#cited-passage")
                expect(cited).to_be_in_viewport()
                expect(cited.locator("mark")).to_have_text(f"Departure: {LATE}")
                expect(cited).to_contain_text("reservationFor.departureTime")
                expect(cited).to_contain_text(EARLY)
                expect(page.locator('[href^="https://example.test"]')).to_have_count(0)
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                self.capture(page, capture, "flight-source")
                page.get_by_role("link", name="Back to itineraries").press("Enter")
                expect(departure).to_be_focused()
                page.set_viewport_size({"width": 1440, "height": 900})
                revision.get_by_role("link", name="Message date", exact=True).press(
                    "Enter"
                )
                expect(cited.locator("mark")).to_contain_text("02 May 2027")
                self.capture(page, capture, "flight-date")
                self.assertEqual(remote, [])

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

    def test_find_a_renamed_file_and_return_from_the_exact_email_part(self):
        from document.tests.test_email_attachments import (
            CHANGED,
            ENCODED,
            RECEIPT,
            mail,
        )

        actor = self.make_user("attachment-editor")
        CaseMembership.objects.create(case=self.case, user=actor, role="editor")
        target = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Shop receipt",
            file=ContentFile(RECEIPT, name="receipt.csv"),
        )
        content = mail(
            ("scan-7.csv", CHANGED),
            ("scan-7.csv", RECEIPT),
            ("scan\u202e.csv.exe", RECEIPT),
        )
        before, ending = content.rsplit(ENCODED, 1)
        content = before + b"!" + ENCODED + ending
        DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Delivery confirmation",
            file=ContentFile(content, name="delivery.eml"),
        )
        chooser = self.url("core:analysis:create", case_id=self.case.pk)
        for engine, javascript in product(self.engines, (True, False)):
            with (
                self.subTest(engine=engine, javascript=javascript),
                self.browser_page(engine, java_script_enabled=javascript) as (_, page),
            ):
                self.authenticate(page, actor)
                capture = engine if javascript else f"{engine}-no-js"
                page.goto(f"{chooser}?source=document:{target.pk}")
                page.get_by_role(
                    "link", name="Find a file in email attachments", exact=True
                ).press("Enter")
                receipt = page.get_by_role("checkbox", name="Shop receipt")
                expect(receipt).to_be_checked()
                self.capture(page, capture, "attachment-chooser")
                start = page.get_by_role("button", name="Start analysis")
                start.press("Enter")
                expect(
                    page.get_by_text(
                        "Choose one file to find and 1–8 .eml documents."
                    ).first
                ).to_be_visible()
                expect(receipt).to_be_checked()
                page.get_by_role("checkbox", name="Delivery confirmation").press(
                    "Space"
                )
                self.capture(page, capture, "attachment-selection-error")
                start.press("Enter")
                expect(
                    page.get_by_role("button", name="Cancel processing")
                ).to_be_visible()
                self.db(process_run, urlsplit(page.url).path.rstrip("/").split("/")[-1])
                if not javascript:
                    page.get_by_role("link", name="Refresh status").press("Enter")
                match = page.get_by_role("article", name="Matching attachment")
                expect(match).to_be_visible(timeout=15000)
                expect(match).to_contain_text("scan-7.csv")
                expect(
                    page.get_by_role("article", name="Different attachment")
                ).to_contain_text("scan-7.csv")
                withheld = page.get_by_role("article", name="Part withheld")
                expect(withheld).to_contain_text("direction controls")
                expect(withheld).to_contain_text("extensions")
                expect(withheld).to_contain_text("Invalid or noncanonical Base64")
                for theme in ("light", "dark"):
                    page.emulate_media(color_scheme=theme, reduced_motion="reduce")
                    match.scroll_into_view_if_needed()
                    self.assert_viewport_reflow(page, capture, f"attachment-{theme}")
                page.emulate_media(forced_colors="active")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                self.capture(page, capture, "attachment-forced-zoom")
                page.set_viewport_size({"width": 1440, "height": 900})
                match.get_by_role("link", name="Delivery confirmation · Part 3").press(
                    "Enter"
                )
                part = page.locator('[id="email-part-3"]')
                expect(part).to_be_visible()
                expect(part).to_be_focused()
                expect(part).to_contain_text("Cited part 3")
                expect(part).to_contain_text("scan-7.csv")
                expect(page.locator("#document-preview")).not_to_contain_text(
                    "book,10.00"
                )
                self.capture(page, capture, "attachment-original")
                page.get_by_role("link", name="Back to comparison").press("Enter")
                expect(
                    match.get_by_role("link", name="Matching attachment")
                ).to_be_focused()
                match.get_by_role("link", name="Shop receipt").press("Enter")
                expect(page.get_by_text("book,10.00", exact=False)).to_be_visible()
                page.get_by_role("link", name="Back to comparison").press("Enter")
                expect(
                    match.get_by_role("link", name="Matching attachment")
                ).to_be_focused()

    def test_app_orders_link_to_the_receipt_and_bank_without_combining_payments(self):
        from unittest.mock import patch

        from document.tests.test_app_orders import documents

        orders, bank = documents(self.case)
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(doc.pk)} for doc in (orders, bank)],
        )
        process_run(run.pk)
        url = self.url("core:analysis:detail", case_id=self.case.pk, run_id=run.pk)
        for engine, javascript in product(self.engines, (True, False)):
            with (
                self.subTest(engine=engine, javascript=javascript),
                self.browser_page(engine, java_script_enabled=javascript) as (_, page),
            ):
                self.authenticate(page)
                capture = engine if javascript else f"{engine}-no-js"
                picker = self.url("core:analysis:create", case_id=self.case.pk)
                page.goto(f"{picker}?operation=native_text")
                for title in (orders.title, bank.title):
                    choice = page.get_by_role("checkbox", name=title)
                    expect(choice).to_have_count(1)
                    choice.press("Space")
                    expect(choice).to_be_checked()
                self.capture(page, capture, "order-selection")
                page.goto(url)
                page.get_by_role("link", name="Review 6 app order rows").press("Enter")
                table = page.get_by_role("table", name="App order history")
                expect(table).to_be_visible()
                expect(table).to_contain_text("1 of 2 items listed")
                expect(table).to_contain_text("Possible same refund")
                renewal = table.get_by_role("row").filter(has_text="Renewal")
                period = renewal.get_by_role("link", name="2027-03-01/2027-03-31")
                period.focus()
                expect(period).to_be_focused()
                for theme in ("light", "dark"):
                    page.emulate_media(color_scheme=theme, reduced_motion="reduce")
                    self.assert_viewport_reflow(page, capture, f"order-{theme}")
                period.scroll_into_view_if_needed()
                self.capture(page, capture, "order-renewal")
                page.emulate_media(forced_colors="active")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                period.scroll_into_view_if_needed()
                self.capture(page, capture, "order-zoom")
                page.evaluate("document.documentElement.style.fontSize = ''")
                page.emulate_media(forced_colors="none")
                period.press("Enter")
                expect(page.locator("#document-preview rect")).to_have_count(1)
                expect(
                    page.get_by_text("Marked on page 1", exact=False)
                ).to_be_visible()
                preview = page.get_by_role(
                    "img",
                    name="Original PDF page with the selected statement text marked",
                )
                expect(preview).to_have_js_property("naturalWidth", 1360)
                mark = page.locator("#document-preview rect")
                expect(mark).to_be_visible()
                mark.scroll_into_view_if_needed()
                self.capture(page, capture, "order-period")
                page.set_viewport_size({"width": 1440, "height": 900})
                mark.scroll_into_view_if_needed()
                self.capture(page, capture, "order-period-wide")
                page.get_by_role("link", name="Back to app orders").press("Enter")
                expect(period).to_be_focused()
                page.set_viewport_size({"width": 1440, "height": 900})
                renewal.get_by_role("link", name="Compare item 2, line 1").press(
                    "Enter"
                )
                other = page.get_by_role("table", name="Statement activity")
                charge = other.get_by_role("row").filter(has_text="Recurring charge")
                expect(charge).to_contain_text("Possible same payment")
                expect(charge.get_by_role("link", name="1", exact=True)).to_be_focused()
                self.capture(page, capture, "order-bank")
                charge.get_by_role("link", name="Compare item 1, line 3").press("Enter")
                expect(
                    renewal.get_by_role("link", name="3", exact=True)
                ).to_be_focused()
                self.capture(page, capture, "order-return")
                page.set_viewport_size({"width": 390, "height": 844})
                with patch("core.usage_budget.reserve_request", return_value=False):
                    self.assertEqual(page.reload().status, 429)
                    expect(
                        page.get_by_text("Try again in a minute.", exact=False)
                    ).to_be_visible()
                    expect(table).to_have_count(0)
                    self.capture(page, capture, "order-limited")
                with patch("core.storage.monotonic", return_value=float("inf")):
                    self.assertEqual(page.reload().status, 503)
                    expect(
                        page.get_by_text("Original verification is busy.", exact=False)
                    ).to_be_visible()
                    expect(table).to_have_count(0)
                    self.capture(page, capture, "order-busy")
                self.assertEqual(page.reload().status, 200)
                expect(table).to_be_visible()

    def test_bank_preview_uses_masked_source_fields_and_returns_to_rows(self):
        from document.tests.test_bank_csv import ACCOUNT, sample

        source = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Card activity",
            file=ContentFile(sample(), name="activity.csv"),
        )
        for engine, javascript in product(self.engines, (True, False)):
            with (
                self.subTest(engine=engine, javascript=javascript),
                self.browser_page(engine, java_script_enabled=javascript) as (_, page),
            ):
                self.authenticate(page)
                page.goto(self.detail_url(source))
                capture = engine if javascript else f"{engine}-no-js"
                preview = page.get_by_role("region", name="Bank activity")
                expect(preview).not_to_contain_text(ACCOUNT)
                expect(preview).to_contain_text("1 held for review")
                preview.get_by_role("link", name="1 held for review").press("Enter")
                held = page.locator("#bank-row-10:target")
                expect(held).to_be_in_viewport()
                expect(held).to_contain_text("Check amount sign")
                link = preview.get_by_role("link", name="Possible replacement · Row 3")
                for theme in ("light", "dark"):
                    page.emulate_media(color_scheme=theme, reduced_motion="reduce")
                    link.focus()
                    expect(link).to_be_focused()
                    self.assert_viewport_reflow(page, capture, f"bank-{theme}")
                link.press("Enter")
                expect(page.locator("#bank-row-3:target")).to_be_in_viewport()
                amount = preview.get_by_role("link", name="Row 3, Amount · -12.30")
                amount.press("Enter")
                target = page.locator(f"#bank-{source.sha256}-3-7:target")
                expect(target).to_be_in_viewport()
                expect(target).to_have_text("-12.30")
                self.capture(page, capture, "bank-source")
                preview.get_by_role("link", name="Back to row 3").press("Enter")
                expect(page.locator("#bank-row-3:target")).to_be_in_viewport()
                page.evaluate("document.documentElement.style.fontSize='200%'")
                page.emulate_media(forced_colors="active")
                amount.focus()
                expect(amount).to_be_in_viewport()
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                self.capture(page, capture, "bank-zoom")
                preview.get_by_role("link", name="Show unmasked text").press("Enter")
                expect(
                    page.get_by_role("region", name="Decoded document text")
                ).to_contain_text(ACCOUNT)
                page.get_by_role("link", name="Return to masked preview").press("Enter")
                expect(preview).to_be_visible()
                expect(preview).not_to_contain_text(ACCOUNT)

    def test_booked_amount_and_heading_open_original_page(self):
        from document.tests.test_booked import net_page
        from document.tests.test_statement import statement_pdf

        source = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Booked amounts",
            file=ContentFile(statement_pdf(net_page()), name="booked.pdf"),
        )
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(source.pk)}],
        )
        process_run(run.pk)
        url = self.url("core:analysis:detail", case_id=self.case.pk, run_id=run.pk)
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.authenticate(page)
                page.goto(url)
                table = page.get_by_role("table", name="Statement activity")
                expect(table).to_contain_text("Total only")
                expect(table).to_contain_text("Balance only")
                for name, label, x, y in (
                    ("Booked", "heading", 68, 670),
                    ("2026-08-29", "date", 148, 650),
                    ("Net (CAD)", "unit", 575, 670),
                    ("+2.00", "refund", 575, 610),
                ):
                    table.get_by_role("link", name=name, exact=True).press("Enter")
                    expect(page.locator("#document-preview")).to_contain_text(name)
                    expect(page.locator("#document-preview img")).to_have_js_property(
                        "naturalWidth", 1360
                    )
                    mark = page.locator("#document-preview rect")
                    expect(mark).to_be_visible()
                    mark.scroll_into_view_if_needed()
                    self.assertAlmostEqual(
                        float(mark.get_attribute("x")) * 6.8 + 3.4, x, delta=3
                    )
                    bottom = float(mark.get_attribute("y")) + float(
                        mark.get_attribute("height")
                    )
                    self.assertAlmostEqual((100 - bottom) * 7.92 + 3.96, y, delta=3)
                    self.capture(page, engine, f"booked-{label}")
                    page.get_by_role("link", name="Back to statement").press("Enter")
                    expect(table).to_be_visible()

    def test_captured_response_selection_is_local_and_keyboard_accessible(self):
        from document.tests.test_warc import PRIVATE, response

        item = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Ferry office notices",
            file=ContentFile(
                response(status=404) + response(b"other-item", number=2),
                name="ferry.warc",
            ),
        )
        viewer = self.make_user("web-capture-viewer")
        CaseMembership.objects.create(case=self.case, user=viewer)
        for engine, javascript in product(self.engines, (True, False)):
            with (
                self.subTest(engine=engine, javascript=javascript),
                self.browser_page(engine, java_script_enabled=javascript) as (
                    context,
                    page,
                ),
            ):
                self.authenticate(page, viewer)
                external = []

                def local_only(route, external=external):
                    if (
                        urlsplit(route.request.url).netloc
                        != urlsplit(self.live_server_url).netloc
                    ):
                        external.append(route.request.resource_type)
                        return route.abort()
                    return route.continue_()

                context.route("**/*", local_only)
                page.goto(self.detail_url(item) + "?type=document")
                selector = page.get_by_role("combobox", name="WARC record")
                expect(selector).to_have_value("")
                selector.select_option("2")
                page.get_by_role("button", name="Open record", exact=True).press(
                    "Enter"
                )
                heading = page.get_by_role(
                    "heading", name="HTTP 200 · harbour.example.test"
                )
                expect(heading).to_be_visible()
                params = parse_qs(urlsplit(page.url).query)
                self.assertEqual(params["type"], ["document"])
                self.assertEqual(params["warc_record"], ["2"])
                page.reload()
                expect(selector).to_have_value("2")
                disclosure = page.get_by_text(
                    "Record reference and checksums", exact=True
                )
                disclosure.press("Enter")
                expect(disclosure).to_be_focused()
                expect(
                    page.locator("#document-preview").get_by_text(item.sha256)
                ).to_be_visible()
                for marker in PRIVATE:
                    self.assertNotIn(marker, page.content())
                self.assert_viewport_reflow(
                    page, engine if javascript else f"{engine}-no-js", "warc"
                )
                selector.select_option("1")
                page.get_by_role("button", name="Open record", exact=True).press(
                    "Enter"
                )
                expect(
                    page.get_by_text(
                        "The server reported this resource missing", exact=False
                    )
                ).to_be_visible()
                expect(heading).to_have_count(0)
                self.assertEqual(external, [])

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

    def test_bagit_delivery_receipt_and_original(self):
        from document.tests.test_bagit import INVOICE, delivery, package

        files = delivery()
        del files[INVOICE]
        files["data/read me.txt"] = b"Edited"
        files["data/added.txt"] = b"New"
        source = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Invoice delivery",
            file=ContentFile(package(files), name="delivery.zip"),
        )
        chooser = self.url("core:analysis:create", case_id=self.case.pk)
        for engine, javascript in product(self.engines, (True, False)):
            with (
                self.subTest(engine=engine, javascript=javascript),
                self.browser_page(engine, java_script_enabled=javascript) as (_, page),
            ):
                self.authenticate(page)
                capture = engine if javascript else f"{engine}-no-js"
                page.goto(f"{chooser}?source=document:{source.pk}")
                page.get_by_role(
                    "link", name="Check a BagIt delivery", exact=True
                ).press("Enter")
                expect(
                    page.get_by_role("checkbox", name="Invoice delivery")
                ).to_be_checked()
                self.capture(page, capture, "bagit-chooser")
                page.get_by_role("button", name="Start analysis").press("Enter")
                expect(
                    page.get_by_role("button", name="Cancel processing")
                ).to_be_visible()
                self.db(process_run, urlsplit(page.url).path.rstrip("/").split("/")[-1])
                if not javascript:
                    page.get_by_role("link", name="Refresh status").press("Enter")
                missing = page.get_by_role("article", name="Missing")
                expect(missing).to_be_visible(timeout=15000)
                expect(missing).to_contain_text("data/invoice.txt")
                expect(
                    missing.get_by_text("manifest-sha256.txt · line 1")
                ).to_be_visible()
                changed = page.get_by_role("article", name="Changed")
                expect(changed).to_contain_text("data/read me.txt")
                expect(page.get_by_role("article", name="Unlisted")).to_contain_text(
                    "data/added.txt"
                )
                for theme in ("light", "dark"):
                    page.emulate_media(color_scheme=theme, reduced_motion="reduce")
                    missing.scroll_into_view_if_needed()
                    self.assert_viewport_reflow(page, capture, f"bagit-{theme}")
                page.emulate_media(forced_colors="active")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                self.capture(page, capture, "bagit-forced-zoom")
                changed.get_by_role("link", name="Invoice delivery", exact=True).press(
                    "Enter"
                )
                page.get_by_role("link", name="Back to receipt").press("Enter")
                expect(changed.get_by_role("link", name="Changed")).to_be_focused()
                changed.get_by_role("link", name="Changed").press("Enter")
                expect(page.get_by_role("heading", level=1)).to_contain_text("Changed")
                self.capture(page, capture, "bagit-focused")
                page.get_by_role(
                    "link", name="Invoice delivery", exact=True
                ).first.press("Enter")
                expect(page.get_by_role("heading", level=1)).to_contain_text(
                    "Invoice delivery"
                )
                page.get_by_role("link", name="Back to finding").press("Enter")
                expect(page.get_by_role("heading", level=1)).to_contain_text("Changed")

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
