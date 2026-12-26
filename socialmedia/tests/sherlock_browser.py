"""Exercise the Sherlock review journey with synthetic site outcomes."""

from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlsplit

from django.utils import timezone
from playwright.sync_api import expect

from cases.models import Case
from config.tests.browser_base import BrowserTestCase
from people.models import Person
from socialmedia.models import SherlockScan
from socialmedia.sherlock_jobs import process_scan
from text.models import TextEvidence


class SherlockBrowserTests(BrowserTestCase):
    artifact_subdirectory = "sherlock-browser"

    def setUp(self):
        super().setUp()
        self.owner = self.make_user("sherlock-investigator")
        self.case = Case.objects.create(owner=self.owner, name="Harbour records")
        TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Account reference",
            body="Synthetic support for reviewing a public profile association.",
        )

    def complete_scan(self, scan_id, username):
        outcomes = [
            {
                "site": "GitHub",
                "profile_url": f"https://github.com/{username}",
                "status": "found",
            },
            {
                "site": "Flickr",
                "profile_url": f"https://flickr.com/people/{username}",
                "status": "found",
            },
            {"site": "Reddit", "profile_url": "", "status": "blocked"},
            {"site": "Vimeo", "profile_url": "", "status": "not_found"},
        ]
        with patch(
            "socialmedia.sherlock_runner.run_sherlock",
            return_value=("0.16.2", "a" * 64, outcomes),
        ):
            self.assertEqual(
                process_scan(scan_id, str(self.case.external_ai_revision)), "complete"
            )

    def test_expiry_refreshes_detail_and_processing_without_a_work_event(self):
        person = Person.objects.create(case=self.case, first_name="Avery Example")
        for engine in self.engines:
            for screen in ("detail", "processing"):
                with (
                    self.subTest(engine=engine, screen=screen),
                    self.browser_page(engine, use_event_source=True) as (_, page),
                ):
                    self.sign_in(page)
                    page.add_init_script(
                        """window.EventSource = class extends EventTarget {
                            static OPEN = 1;
                            static CLOSED = 2;
                            constructor(url) {
                                super();
                                this.url = new URL(url, location.href).href;
                                this.readyState = EventSource.OPEN;
                                queueMicrotask(() => this.onopen?.());
                            }
                            close() { this.readyState = EventSource.CLOSED; }
                        };"""
                    )
                    page.clock.install()
                    scan = self.db(
                        SherlockScan.objects.create,
                        person=person,
                        requested_by=self.owner,
                        username=f"riverfox-{engine}-{screen}",
                        status="running",
                        expires_at=timezone.now() + timedelta(minutes=5),
                    )
                    versions = None

                    def snapshot_without_work_events(route):
                        nonlocal versions
                        real = route.fetch()
                        snapshot = real.json()
                        if versions is None:
                            versions = snapshot["versions"]
                        snapshot["versions"] = versions
                        route.fulfill(response=real, json=snapshot)

                    page.route(
                        self.url("cases:activity", case_id=self.case.pk),
                        snapshot_without_work_events,
                    )
                    if screen == "detail":
                        url = self.url(
                            "socialmedia:sherlock_scan",
                            case_id=self.case.pk,
                            person_id=person.pk,
                            scan_id=scan.pk,
                        )
                        active = page.get_by_text(
                            "Sherlock is checking the username", exact=False
                        )
                        expired = page.get_by_role("button", name="Retry scan")
                    else:
                        url = self.url("core:analysis:processing", case_id=self.case.pk)
                        active = page.get_by_role(
                            "link",
                            name=f"{scan.username} {person} Running View progress",
                        )
                        expired = page.get_by_role(
                            "link",
                            name=f"{scan.username} {person} Failed Review failure",
                        )
                    page.goto(url)
                    expect(active).to_be_visible()
                    page.wait_for_load_state("networkidle")
                    self.assertIsNotNone(versions)
                    self.db(
                        SherlockScan.objects.filter(pk=scan.pk).update,
                        expires_at=timezone.now() - timedelta(seconds=1),
                    )
                    page.clock.fast_forward(5 * 60 * 1000 + 200)
                    expect(expired).to_be_visible()
                    expect(active).to_have_count(0)

    def test_review_and_repeat_without_javascript(self):
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                person = self.db(
                    Person.objects.create, case=self.case, first_name="Avery Example"
                )
                args = {"case_id": self.case.pk, "person_id": person.pk}
                username = "riverfox"
                self.sign_in(page)
                page.goto(self.url("people:detail", **args))
                self.capture(page, engine, "person-source-desktop")
                page.get_by_role("region", name="Social accounts").locator(
                    "summary"
                ).press("Enter")
                page.get_by_role("link", name="Sherlock scans").press("Enter")
                self.capture(page, engine, "scan-start-desktop")
                page.get_by_label("Username", exact=True).fill(username)
                queued = page.get_by_text("This scan is waiting to start.", exact=False)
                page.get_by_role("button", name="Run scan").press("Enter")
                expect(queued).to_be_visible()
                self.capture(page, engine, "scan-queued-desktop")
                scan_id = urlsplit(page.url).path.rstrip("/").rsplit("/", 1)[-1]
                self.db(self.complete_scan, scan_id, username)
                page.get_by_role("link", name="Refresh status").press("Enter")
                expect(
                    page.get_by_role("heading", name="Site coverage")
                ).to_be_visible()
                for width, height, name in (
                    (1440, 900, "desktop"),
                    (1440, 1024, "tall-desktop"),
                    (768, 1024, "tablet"),
                    (390, 844, "mobile"),
                    (320, 844, "reflow"),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"), width + 1
                    )
                    self.capture(page, engine, f"scan-review-{name}")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                page.evaluate("document.documentElement.style.fontSize = ''")
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "scan-review-dark")
                page.emulate_media(color_scheme="light", forced_colors="active")
                self.capture(page, engine, "scan-review-forced-colors")
                page.emulate_media(forced_colors="none", reduced_motion="no-preference")

                link = page.get_by_role(
                    "link", name=f"https://github.com/{username}", exact=False
                )
                expect(link).to_have_attribute("target", "_blank")
                expect(link).to_have_attribute("rel", "noopener noreferrer")
                page.get_by_role(
                    "button", name=f"Attach GitHub {username} to person"
                ).press("Enter")
                expect(
                    page.get_by_role("status").filter(
                        has_text="Social account attached"
                    )
                ).to_be_visible()
                page.get_by_role("link", name="All results (2)").press("Enter")
                expect(page.get_by_text("Attached", exact=True)).to_be_visible()
                page.get_by_role("link", name="Back to Sherlock scans").press("Enter")
                page.get_by_label("Saved username").select_option(username)
                page.get_by_role("button", name="Run scan").press("Enter")
                expect(queued).to_be_visible()
                repeat_id = urlsplit(page.url).path.rstrip("/").rsplit("/", 1)[-1]
                self.assertNotEqual(repeat_id, scan_id)
                self.db(self.complete_scan, repeat_id, username)
                page.get_by_role("link", name="Refresh status").press("Enter")
                expect(
                    page.get_by_role("link", name="Needs review (1)")
                ).to_have_attribute("aria-current", "page")
                expect(
                    page.get_by_text(f"Flickr · {username}", exact=True)
                ).to_be_visible()
                expect(
                    page.get_by_text(f"GitHub · {username}", exact=True)
                ).to_have_count(0)
                self.assertEqual(
                    self.db(SherlockScan.objects.filter(person=person).count), 2
                )
                page.get_by_role(
                    "link", name=f"Attach Flickr {username} with evidence"
                ).press("Enter")
                expect(
                    page.get_by_role("heading", name="Attach with evidence")
                ).to_be_visible()
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                self.capture(page, engine, "scan-evidence-reflow")
                page.set_viewport_size({"width": 1440, "height": 900})
                self.capture(page, engine, "scan-evidence-desktop")
                page.get_by_role("radio", name="Account reference", exact=False).check()
                page.get_by_role("button", name="Attach to person").press("Enter")
                page.get_by_role("link", name="All results (2)").press("Enter")
                expect(
                    page.get_by_role("link", name="Account reference")
                ).to_be_visible()
                page.get_by_role(
                    "link", name=f"Review history for Flickr {username}"
                ).press("Enter")
                expect(
                    page.get_by_role("heading", name="Review history")
                ).to_be_visible()
                self.capture(page, engine, "scan-history-desktop")

    def test_preserve_excerpt_return_and_reopen_without_contact(self):
        from socialmedia.models import SherlockCandidate, SherlockSiteResult

        person = Person.objects.create(case=self.case, first_name="Cedar")
        self.case.external_ai_enabled = False
        self.case.save(update_fields=["external_ai_enabled"])
        for engine in self.engines:
            scan = SherlockScan.objects.create(
                person=person,
                username=engine,
                requested_by=self.owner,
                status="complete",
            )
            profile = f"https://example.test/cedar/{engine}"
            candidate = SherlockCandidate.objects.create(
                person=person, site="Example", username=engine, profile_url=profile
            )
            SherlockSiteResult.objects.create(
                scan=scan, site="Example", status="found", candidate=candidate
            )
            url = (
                self.url(
                    "socialmedia:sherlock_scan",
                    case_id=self.case.pk,
                    person_id=person.pk,
                    scan_id=scan.pk,
                )
                + "?results=all"
            )
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.authenticate(page)
                contacted = []

                def block(route, contacted=contacted):
                    contacted.append(route.request.url)
                    route.abort()

                page.route("https://example.test/**", block)
                page.goto(url)
                preserve = page.get_by_role(
                    "link", name=f"Preserve public material from Example {engine}"
                )
                preserve.press("Enter")
                page.get_by_role("link", name="Screenshot", exact=True).press("Enter")
                expect(page.get_by_label("Original file")).to_be_visible()
                expect(page.get_by_label("Source URL")).to_have_value(profile)
                page.get_by_role("link", name="Cancel", exact=True).press("Enter")
                expect(page).to_have_url(url + f"#profile-{candidate.pk}")
                expect(page.locator(f"#profile-{candidate.pk}")).to_be_focused()
                expect(page.get_by_text("Undecided", exact=True)).to_be_visible()
                preserve.press("Enter")
                expect(page.get_by_label("Source URL")).to_have_value(profile)
                page.get_by_label("Original text").fill(
                    f"The {engine} entrance is closed for repairs."
                )
                page.get_by_label("Author as shown").fill("Cedar Park")
                page.locator("#id_collected_at").fill("2026-10-21T12:45")
                page.locator("#id_published_at").fill("2026-10-19T09:15")
                page.get_by_role("checkbox", name="I supplied").check()
                for theme in ("light", "dark"):
                    page.emulate_media(color_scheme=theme, reduced_motion="reduce")
                    self.assert_viewport_reflow(
                        page, engine, f"public-material-{theme}"
                    )
                if engine == "chromium":
                    page.emulate_media(forced_colors="active")
                    self.capture(page, engine, "public-material-contrast")
                page.get_by_role("button", name="Save text").press("Enter")
                expect(page).to_have_url(url + f"#profile-{candidate.pk}")
                expect(page.locator(f"#profile-{candidate.pk}")).to_be_focused()
                expect(page.get_by_text("Undecided", exact=True)).to_be_visible()
                page.get_by_role(
                    "link", name=f"View supplied material for Example {engine}"
                ).press("Enter")
                expect(page.locator("#public-material")).to_be_focused()
                page.get_by_role("link", name=f"Example · {engine}", exact=True).press(
                    "Enter"
                )
                expect(page.get_by_text("Cedar Park", exact=True)).to_be_visible()
                expect(
                    page.get_by_text("19 Oct 2026, 09:15 UTC", exact=True)
                ).to_be_visible()
                page.get_by_role("link", name="Sherlock lead and review history").press(
                    "Enter"
                )
                expect(
                    page.get_by_role("heading", name="Supplied material")
                ).to_be_visible()
                self.assertEqual(contacted, [])
