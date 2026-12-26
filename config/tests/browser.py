"""Explicit Playwright journeys for workspace layout."""

import re
import sys

from django.urls import reverse
from playwright.sync_api import expect

from config.tests.browser_base import CaseBrowserTestCase
from people.models import Person
from vehicle.models import Vehicle


class WorkspaceLayoutBrowserTests(CaseBrowserTestCase):
    def test_shared_workspace_navigation_and_icon_tooltips(self):
        record = self.make_text_record()
        Person.objects.create(case=self.case, first_name="Synthetic contact")
        Vehicle.objects.create(
            case=self.case, make="Synthetic van", license_plate="TEST"
        )
        screens = (
            ("cases:case_list", {}, "cases"),
            ("people:list", {"case_id": self.case.pk}, "people"),
            ("vehicle:list", {"case_id": self.case.pk}, "vehicles"),
            ("core:analysis:index", {"case_id": self.case.pk}, "case-tools"),
            ("core:analysis:processing", {"case_id": self.case.pk}, "processing"),
            ("cases:case_settings", {"case_id": self.case.pk}, "settings"),
            ("account_email", {}, "account"),
        )
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                for route, kwargs, name in screens:
                    page.goto(self.url(route, **kwargs))
                    expect(page.locator(".app-navigation")).to_have_count(1)
                    if kwargs:
                        expect(page.locator(".case-context")).to_have_text(
                            "Case " + self.case.name
                        )
                    elif name == "cases":
                        row = page.get_by_role("link", name=self.case.name, exact=True)
                        expect(row).to_have_accessible_description(
                            re.compile(
                                re.escape(self.case.description)
                                + r".*Owner.*Case updated"
                            )
                        )
                    for width, height in (
                        (1440, 900),
                        (1440, 1024),
                        (768, 1024),
                        (390, 844),
                        (320, 844),
                    ):
                        page.set_viewport_size({"width": width, "height": height})
                        page.evaluate("new Promise(requestAnimationFrame)")
                        control = page.get_by_role("link", name="All cases", exact=True)
                        for link in page.locator(".app-rail-links a").all():
                            expect(link).to_be_visible()
                            self.assertGreaterEqual(link.bounding_box()["width"], 44)
                            self.assertGreaterEqual(link.bounding_box()["height"], 36)
                        if kwargs:
                            labels = page.locator(".app-rail-label:visible")
                            expect(labels).to_have_count(4 if width >= 768 else 3)
                            for label in labels.all():
                                self.assertGreaterEqual(
                                    label.bounding_box()["width"], 30
                                )
                                self.assertLessEqual(label.bounding_box()["height"], 22)
                            menu = page.locator(".rail-menu > summary")
                            destinations = page.get_by_role(
                                "navigation", name="Case destinations"
                            )
                            if width < 1152:
                                expect(destinations).to_be_hidden()
                                menu.press("Enter")
                            expect(destinations.get_by_role("link")).to_have_count(10)
                            if width < 1152:
                                menu.press("Escape")
                                expect(menu).to_be_focused()
                                expect(destinations).to_be_hidden()
                        control.evaluate("node => node.blur()")
                        control.focus()
                        tip = page.get_by_role("tooltip")
                        expect(tip).to_have_text("All cases")
                        expect(tip).to_be_visible()
                        box = tip.bounding_box()
                        self.assertGreaterEqual(box["x"], 0)
                        self.assertLessEqual(box["x"] + box["width"], width)
                        self.assertGreaterEqual(box["y"], 0)
                        self.assertLessEqual(box["y"] + box["height"], height)
                        control.press("Escape")
                        expect(tip).to_be_hidden()
                        expect(control).to_be_focused()
                        expect(control).not_to_have_attribute("aria-describedby")
                        self.assertLessEqual(
                            page.evaluate("document.documentElement.scrollWidth"),
                            width + 1,
                        )
                        self.capture(page, engine, f"shared-{name}-{width}x{height}")
                    page.locator("h1").evaluate(
                        "node => { node.tabIndex = -1; node.focus(); }"
                    )
                    control.hover()
                    expect(tip).to_be_visible()
                    tip.hover()
                    expect(tip).to_be_visible()
                    page.mouse.move(310, 800)
                    expect(tip).to_be_hidden()
                    if name in {"people", "vehicles"}:
                        row = page.locator(".collection-row").first
                        self.assertGreaterEqual(row.bounding_box()["height"], 56)
                        expect(row.locator(".collection-row-meta")).to_be_visible()
                    if kwargs:
                        navigation = page.get_by_role(
                            "navigation", name="Investigation"
                        )
                        for label, target in (
                            ("Case overview", "core:analysis:index"),
                            ("Evidence", "core:evidence:list"),
                            ("Processing", "core:analysis:processing"),
                        ):
                            link = navigation.get_by_role(
                                "link", name=label, exact=True
                            )
                            expect(link).to_be_visible()
                            expect(link).to_have_attribute(
                                "href", reverse(target, args=[self.case.pk])
                            )
                        expect(navigation.locator("details")).to_have_count(0)
                    page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                    self.capture(page, engine, f"shared-{name}-dark-mobile")
                    if engine == "chromium":
                        page.emulate_media(forced_colors="active")
                        control.focus()
                        expect(tip).to_be_visible()
                        self.capture(page, engine, f"shared-{name}-forced-colors")
                        page.emulate_media(forced_colors="none")
                    page.set_viewport_size({"width": 1440, "height": 900})
                    page.evaluate("document.documentElement.style.fontSize = '200%'")
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), 1441
                    )
                    self.assertLessEqual(
                        page.locator("h1").bounding_box()["height"],
                        page.locator("h1").evaluate(
                            "node => parseFloat(getComputedStyle(node).lineHeight) * 3"
                        ),
                    )
                    for icon in page.locator(".app-navigation .icon").all():
                        if icon.is_visible():
                            self.assertGreaterEqual(icon.bounding_box()["width"], 24)
                    self.capture(page, engine, f"shared-{name}-200-percent-text")
                    page.emulate_media(color_scheme="light")
                    if name == "case-tools":
                        page.evaluate("document.documentElement.style.fontSize = ''")
                        page.set_viewport_size({"width": 2560, "height": 900})
                        control.blur()
                        expect(page.locator(".rail-menu > summary")).to_be_hidden()
                        expect(
                            page.get_by_role("navigation", name="Case destinations")
                        ).to_be_visible()
                        box = page.get_by_role(
                            "region", name="Latest records"
                        ).bounding_box()
                        self.assertGreaterEqual(box["x"] + box["width"], 2560 - 40)
                        self.capture(page, engine, "case-tools-2560x900")

                page.set_viewport_size({"width": 390, "height": 844})
                page.goto(self.evidence_url(record))
                for name in ("Info", "More"):
                    control = page.locator(f".evidence-{name.lower()} > summary")
                    control.focus()
                    expect(page.get_by_role("tooltip")).to_have_text(name)
                    self.capture(
                        page, engine, f"shared-evidence-tooltip-{name.lower()}"
                    )
                    control.press("Escape")
                    if name == "Info":
                        control.press("Enter")
                        expect(control).to_have_accessible_name("Close info")
                        control.blur()
                        control.focus()
                        expect(page.get_by_role("tooltip")).to_have_text("Close info")
                        control.press("Enter")
                        expect(control).to_have_accessible_name("Info")
                page.goto(self.url("core:evidence:list", case_id=self.case.pk))
                page.locator(".evidence-filters > summary").focus()
                expect(page.get_by_role("tooltip")).to_have_text("Filters")

    def test_page_layouts_and_evidence_type_selection_without_javascript(self):
        person = Person.objects.create(case=self.case, first_name="Synthetic contact")
        vehicle = Vehicle.objects.create(case=self.case, make="Synthetic vehicle")
        screens = (
            ("cases:case_list", {}, "cases"),
            ("core:evidence:list", {"case_id": self.case.pk}, "evidence-landing"),
            ("cases:case_settings", {"case_id": self.case.pk}, "settings"),
            ("people:list", {"case_id": self.case.pk}, "people"),
            (
                "people:detail",
                {"case_id": self.case.pk, "person_id": person.pk},
                "person",
            ),
            ("vehicle:list", {"case_id": self.case.pk}, "vehicles"),
            (
                "vehicle:detail",
                {"case_id": self.case.pk, "vehicle_id": vehicle.pk},
                "vehicle",
            ),
            ("account_email", {}, "account"),
        )
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                for route, kwargs, name in screens:
                    page.goto(self.url(route, **kwargs))
                    for control in page.locator("[data-tooltip]").all():
                        self.assertTrue(control.get_attribute("title"))
                    for width, height in (
                        (1440, 900),
                        (1440, 1024),
                        (768, 1024),
                        (390, 844),
                        (320, 844),
                    ):
                        page.set_viewport_size({"width": width, "height": height})
                        self.assertLessEqual(
                            page.evaluate("document.documentElement.scrollWidth"),
                            width + 1,
                            f"{engine}: {name} overflow at {width}px",
                        )
                        self.capture(page, engine, f"refined-{name}-{width}x{height}")

                page.goto(self.url("core:evidence:create", case_id=self.case.pk))
                expect(
                    page.get_by_role("heading", name="Add evidence", exact=True)
                ).to_be_visible()
                for heading in ("Upload files", "Add a record", "Import records"):
                    expect(
                        page.get_by_role("heading", name=heading, exact=True)
                    ).to_be_visible()
                methods = (
                    "Add text",
                    "Add location",
                    "Add person location",
                    "Add vehicle location",
                    "Add text message",
                    "Add phone call",
                    "Add FaceTime call",
                    "Public profile or post",
                    "Import message CSV",
                    "Import message screenshots",
                    "Import vehicle locations",
                )
                for label in methods:
                    link = page.get_by_role("link", name=label, exact=True)
                    expect(
                        link.locator("xpath=ancestor::details[not(@open)]")
                    ).to_have_count(0)
                for width, height in (
                    (1440, 900),
                    (1440, 1024),
                    (768, 1024),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    for label in methods:
                        expect(
                            page.get_by_role("link", name=label, exact=True)
                        ).to_be_visible()
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"),
                        width + 1,
                        f"{engine}: add evidence overflow at {width}px",
                    )
                    self.capture(page, engine, f"refined-add-evidence-{width}x{height}")
                paths = page.get_by_role("navigation", name="Ways to add evidence")
                import_link = paths.get_by_role("link", name="Import records")
                import_link.press("Enter")
                expect(page).to_have_url(re.compile(r"#import-records-heading$"))
                expect(
                    page.get_by_role("heading", name="Import records", exact=True)
                ).to_be_focused()
                text_link = page.get_by_role("link", name="Add text", exact=True)
                text_link.focus()
                text_link.press(
                    "Alt+Tab"
                    if engine == "webkit" and sys.platform == "darwin"
                    else "Tab"
                )
                expect(
                    page.get_by_role("link", name="Add location", exact=True)
                ).to_be_focused()
                page.keyboard.press(
                    "Alt+Shift+Tab"
                    if engine == "webkit" and sys.platform == "darwin"
                    else "Shift+Tab"
                )
                expect(text_link).to_be_focused()
                self.assertNotEqual(
                    text_link.evaluate("node => getComputedStyle(node).outlineStyle"),
                    "none",
                )
                text_link.press("Enter")
                expect(page.get_by_label("Original text", exact=True)).to_be_visible()
                for kind, label in (
                    ("document", "Original file"),
                    ("image", "Original file"),
                    ("audio", "Original file"),
                    ("location", "Address"),
                    ("person-location", "Person"),
                    ("vehicle-location", "Vehicle"),
                    ("text-message", "Sender"),
                    ("phone-call", "Sender"),
                    ("facetime", "Sender"),
                    ("text", "Original text"),
                ):
                    options = page.get_by_role(
                        "navigation", name="Other evidence types"
                    )
                    expect(options).to_be_hidden()
                    page.get_by_text("Change type", exact=True).press("Enter")
                    expect(options.get_by_role("link")).to_have_count(9)
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), 321
                    )
                    options.locator(f'a[href$="?kind={kind}"]').press("Enter")
                    expect(page.get_by_label(label, exact=True)).to_be_visible()
                    self.assertIn(f"kind={kind}", page.url)
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), 321
                    )
                    self.capture(page, engine, f"refined-create-{kind}-320x844")

                page.goto(self.url("core:evidence:create", case_id=self.case.pk))
                page.get_by_role("link", name="Public profile or post").press("Enter")
                expect(
                    page.get_by_role(
                        "heading", name="Preserve a public profile or post"
                    )
                ).to_be_visible()
                expect(page.get_by_label("Source URL")).to_have_value("")
                page.get_by_role("link", name="Cancel", exact=True).press("Enter")
                expect(page).to_have_url(
                    self.url("core:evidence:list", case_id=self.case.pk)
                )

    def test_dense_responsive_workspace_keyboard_and_appearance(self):
        records = [self.make_text_record(f"Source {i:02d}") for i in range(1, 25)]
        records.append(self.make_text_record())
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(self.evidence_url(records[-1]))
                navigation = page.get_by_role("navigation", name="Investigation")
                expect(navigation).to_have_count(1)
                for width in (390, 1440, 768, 2616):
                    page.set_viewport_size({"width": width, "height": 900})
                    expect(
                        navigation.get_by_role("link", name="Evidence", exact=True)
                    ).to_be_visible()
                    for label in ("Case overview", "Processing"):
                        expect(
                            navigation.get_by_role("link", name=label, exact=True)
                        ).to_be_visible()
                    if width < 1024:
                        self.assertLessEqual(
                            page.locator(".app-navigation").bounding_box()["height"],
                            144,
                        )
                self.capture(page, engine, "workspace-ultrawide")
                expect(page.locator(".evidence-row")).to_have_count(25)
                for layout, destination in (
                    (
                        "collection",
                        self.url("core:evidence:list", case_id=self.case.pk),
                    ),
                    ("reader", self.evidence_url(records[-1])),
                ):
                    page.goto(destination)
                    for height, minimum in ((900, 12), (1024, 14)):
                        page.set_viewport_size({"width": 1440, "height": height})
                        visible = (
                            page.get_by_role("table", name="Evidence", exact=True)
                            .locator("tbody tr")
                            .evaluate_all(
                                """rows => {
                              const pane = document.querySelector('.evidence-records')
                                .getBoundingClientRect();
                              const top = Math.max(0, pane.top);
                              const bottom = Math.min(innerHeight, pane.bottom);
                              return rows.filter(row => {
                                const box = row.getBoundingClientRect();
                                return box.height >= 44 && box.top >= top - 0.5
                                  && box.bottom <= bottom + 0.5;
                              }).length;
                            }"""
                            )
                        )
                        self.assertGreaterEqual(
                            visible, minimum, f"{engine}: density at 1440x{height}"
                        )
                        self.assertGreaterEqual(
                            page.locator("body").evaluate(
                                "node => parseFloat(getComputedStyle(node).fontSize)"
                            ),
                            16,
                        )
                        self.capture(page, engine, f"workspace-{layout}-1440x{height}")

                first = page.locator(".evidence-row").first
                second = page.locator(".evidence-row").nth(1)
                title = second.locator(".evidence-row-title").inner_text()
                first.focus()
                expect(first).to_be_focused()
                # Safari on macOS uses Option-Tab for links unless its advanced
                # keyboard preference is changed; Linux WebKit uses ordinary Tab.
                # https://support.apple.com/guide/safari/cpsh003/mac
                first.press(
                    "Alt+Tab"
                    if engine == "webkit" and sys.platform == "darwin"
                    else "Tab"
                )
                expect(second).to_be_focused()
                self.assertNotEqual(
                    second.evaluate("node => getComputedStyle(node).outlineStyle"),
                    "none",
                )
                second.press("Enter")
                expect(
                    page.get_by_role("heading", name=title, exact=True)
                ).to_be_visible()

                light = page.locator("body").evaluate(
                    "node => getComputedStyle(node).backgroundColor"
                )
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.assertNotEqual(
                    page.locator("body").evaluate(
                        "node => getComputedStyle(node).backgroundColor"
                    ),
                    light,
                )
                self.assertTrue(
                    page.evaluate(
                        "matchMedia('(prefers-reduced-motion: reduce)').matches"
                    )
                )
                self.capture(page, engine, "workspace-dark-reduced-motion")
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "workspace-forced-colors")
                    page.emulate_media(forced_colors="none")
                page.emulate_media(color_scheme="light", reduced_motion="no-preference")

                edit = page.get_by_role("link", name="Edit details", exact=True)
                list_pane = page.get_by_role("region", name="Evidence collection")
                back = page.get_by_role("link", name="Back to evidence")
                page.set_viewport_size({"width": 1180, "height": 800})
                expect(list_pane).to_be_visible()
                expect(back).to_be_visible()
                self.capture(page, engine, "evidence-split-1180x800")
                page.set_viewport_size({"width": 1180, "height": 500})
                expect(list_pane).to_be_hidden()
                expect(back).to_be_visible()
                expect(
                    page.get_by_role("link", name="Skip to evidence list")
                ).to_be_hidden()
                self.capture(page, engine, "evidence-detail-1180x500")

                edit.focus()
                expect(edit).to_be_focused()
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
                    expect(edit).to_be_visible()
                    self.capture(page, engine, f"evidence-details-{width}x{height}")

                for width, height in ((768, 1024), (390, 844), (320, 844)):
                    page.set_viewport_size({"width": width, "height": height})
                    page.goto(self.evidence_url(records[-1]))
                    expect(
                        page.get_by_role("link", name="Back to evidence")
                    ).to_be_visible()
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"),
                        width + 1,
                        f"{engine}: detail page overflow at {width}px",
                    )
                    self.capture(page, engine, f"detail-{width}x{height}")
                    page.get_by_role("link", name="Back to evidence").click()
                    expect(page.locator(".evidence-row").first).to_be_visible()
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    if width == 390:
                        self.capture(page, engine, "list-390x844")
                    page.locator(".evidence-row").first.click()
                    expect(page.locator(".original-text")).to_be_visible()

                page.set_viewport_size({"width": 2560, "height": 900})
                page.goto(self.url("core:evidence:list", case_id=self.case.pk))
                expect(
                    page.get_by_role("region", name="Selected evidence")
                ).to_have_count(0)
                box = page.get_by_role(
                    "region", name="Evidence collection"
                ).bounding_box()
                self.assertGreaterEqual(box["x"] + box["width"], 2560 - 40)
                self.capture(page, engine, "evidence-list-2560x900")
                page.set_viewport_size({"width": 1440, "height": 900})
                self.capture(page, engine, "evidence-list-1440x900")

                # Emulate 200% text sizing independently of device pixel density.
                # Unitless row line heights must grow with the enlarged text.
                page.set_viewport_size({"width": 1440, "height": 900})
                page.goto(self.evidence_url(records[-1]))
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 1441
                )
                title_box = page.locator(".evidence-row-title").first.bounding_box()
                meta_box = page.locator(".evidence-table-type").first.bounding_box()
                self.assertGreaterEqual(
                    meta_box["y"], title_box["y"] + title_box["height"] - 1
                )
                self.capture(page, engine, "workspace-200-percent-text")
                page.goto(self.evidence_url(records[0]))
                expect(
                    page.locator('.evidence-row[aria-current="true"]')
                ).to_be_in_viewport()
