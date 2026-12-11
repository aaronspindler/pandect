"""Exercise attributed writing profiles and comparisons through the case interface."""

import random
import re
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import UUID

from playwright.sync_api import expect

from cases.models import Case
from config.tests.browser_base import BrowserTestCase
from core.analysis.worker import process_run
from core.models import AnalysisRun
from people.models import Person
from phone.models import TextMessageEvidence
from text.models import TextEvidence


class PersonWritingBrowserTests(BrowserTestCase):
    artifact_subdirectory = "writing-style-browser"

    def setUp(self):
        super().setUp()
        self.owner = self.make_user("writing-investigator")
        self.case = Case.objects.create(
            owner=self.owner, name="Synthetic writing review"
        )
        self.person = Person.objects.create(case=self.case, first_name="Sam Example")
        recipient = Person.objects.create(case=self.case, first_name="Jo Example")
        self.samples = [
            TextMessageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                sender=self.person,
                recipient=recipient,
                title=title,
                occurred_at=datetime(2026, month, 12, 15, tzinfo=UTC),
                body=body,
            )
            for month, title, body in (
                (
                    1,
                    "January field notes",
                    "Hello Jo. I checked the north gate this morning and left the "
                    "green folder under the counter beside a spare key. We can ask "
                    "the caretaker about the closed trail after lunch and walk "
                    "back together before the next rain arrives. Thanks.",
                ),
                (
                    3,
                    "March field notes",
                    "HEY! Found the north entrance. No signs? Checked the west "
                    "path, asked the caretaker, and called dispatch. Bring two "
                    "flashlights, a backup map, the small ladder, and your winter "
                    "gloves! We should hurry before it starts snowing. Meet at noon!",
                ),
            )
        ]

    def check_layout(self, page, engine, name):
        for width, height, label in (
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
            self.capture(page, engine, f"{name}-{label}")
        page.evaluate("document.documentElement.style.fontSize = '200%'")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 321)
        page.evaluate("document.documentElement.style.fontSize = ''")
        page.emulate_media(color_scheme="dark", reduced_motion="reduce")
        page.set_viewport_size({"width": 1440, "height": 900})
        self.capture(page, engine, f"{name}-dark")
        page.emulate_media(color_scheme="light", forced_colors="active")
        self.capture(page, engine, f"{name}-forced-colors")
        page.emulate_media(forced_colors="none", reduced_motion="no-preference")

    def finish_comparison(self, run_id):
        process_run(run_id)
        run = AnalysisRun.objects.get(pk=run_id)
        self.assertEqual(run.status, AnalysisRun.Status.COMPLETE, run.error_code)
        self.assertEqual(
            {source["evidence_id"] for source in run.inputs},
            {str(sample.pk) for sample in self.samples},
        )

    def test_search_unknown_contacts_outgoing_messages_against_case_writers(self):
        contact = Person.objects.create(case=self.case, first_name="Unknown contact")
        peer = self.samples[0].recipient
        writer = Person.objects.create(case=self.case, first_name="River")
        ruled_out = Person.objects.create(case=self.case, first_name="Robin Example")
        for sender, recipient, title, body in (
            (
                contact,
                peer,
                "Locker note",
                "the last courier left after sunset without collecting the sealed "
                "parcel. someone crossed out the locker number beside the loading bay.",
            ),
            (
                contact,
                peer,
                "Middle note",
                "Can someone check the schedule at the front desk?",
            ),
            (
                contact,
                peer,
                "Dispatch note",
                "dispatch asked for another copy of the receipt before releasing "
                "the parcel. only the evening clerk still had access to the register.",
            ),
            (peer, contact, "Reply from Jo", "I will look for it."),
            (
                ruled_out,
                self.person,
                "Earlier report",
                "We found the front desk unattended at six. The arrival sheet "
                "was still open by the office phone. I copied the two entries "
                "and left the original in the blue folder with the receipts.",
            ),
            (
                writer,
                self.person,
                "Retained gate message",
                "the morning inspector found muddy tracks beyond the northern gate. "
                "another foreman reported seeing the padlock lying behind some timber. "
                "we kept the original report inside a cabinet while the yard staff "
                "checked which entrance the driver had used.",
            ),
        ):
            TextMessageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                sender=sender,
                recipient=recipient,
                title=title,
                body=body,
                occurred_at=(
                    datetime(
                        2026,
                        4,
                        {"Locker note": 1, "Middle note": 2, "Dispatch note": 3}[title],
                        15,
                        tzinfo=UTC,
                    )
                    if sender == contact
                    else None
                ),
            )
        first_id, second_id = sorted((contact.pk, peer.pk))
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(
                    self.url(
                        "phone:conversation_detail",
                        case_id=self.case.pk,
                        first_person_id=first_id,
                        second_person_id=second_id,
                    )
                )
                page.get_by_role("link", name="Find similar writers").press("Enter")
                page.get_by_role("link", name=re.compile("^Unknown contact")).press(
                    "Enter"
                )
                expect(
                    page.get_by_role("heading", name="Writing from Unknown contact")
                ).to_be_visible()
                expect(page.get_by_label("All outgoing messages")).to_be_checked()
                page.get_by_label("Number of messages to preview").fill("2")
                page.get_by_role("button", name="Preview by count").press("Enter")
                expect(page.get_by_label("Selected messages only")).to_be_checked()
                for title in ("Locker note", "Dispatch note"):
                    expect(page.get_by_role("checkbox", name=title)).to_be_checked()
                expect(
                    page.get_by_role(
                        "checkbox", name=re.compile("Reply from Jo|Middle note")
                    )
                ).to_have_count(0)
                self.check_layout(page, engine, "unknown-contact-selection")
                page.get_by_text("Rule out people", exact=True).press("Enter")
                page.get_by_label("People to leave out").select_option(
                    str(ruled_out.pk)
                )
                page.get_by_role(
                    "button", name="Find similar writers and save report"
                ).press("Enter")
                expect(
                    page.get_by_role("status").filter(has_text=re.compile(r"^Queued$"))
                ).to_be_visible()
                run_id = UUID(urlsplit(page.url).path.rstrip("/").rsplit("/", 1)[-1])
                self.db(process_run, run_id)
                page.get_by_role("link", name="Refresh status", exact=True).press(
                    "Enter"
                )
                expect(
                    page.get_by_role("heading", name="Writers by style similarity")
                ).to_be_visible()
                expect(
                    page.get_by_role("link", name="Open conversation", exact=True)
                ).to_be_visible()
                sample = page.get_by_role("region", name="Sample messages and passages")
                expect(
                    page.get_by_role(
                        "link", name=re.compile(r"Robin Example ruled out", re.I)
                    )
                ).to_be_visible()
                exclusions = page.get_by_role("region", name="Reference exclusions")
                expect(
                    exclusions.get_by_role("link", name="Robin Example")
                ).to_be_visible()
                expect(
                    exclusions.get_by_text(re.compile("Both sides of the conversation"))
                ).to_be_visible()
                expect(
                    page.get_by_role("heading", name=re.compile("Robin Example"))
                ).to_have_count(0)
                expect(
                    sample.get_by_text(re.compile("the last courier left"))
                ).to_be_visible()
                expect(
                    sample.get_by_text(re.compile("dispatch asked for another copy"))
                ).to_be_visible()
                expect(sample.get_by_text("I will look for it.")).to_have_count(0)
                table = page.get_by_role("table", name="Writers by style similarity")
                for header in (
                    "Combined rank",
                    "Writing habits",
                    "Character patterns",
                    "Topic-masked patterns",
                ):
                    expect(
                        table.get_by_role("columnheader", name=header)
                    ).to_be_visible()
                card = table.get_by_role("row").filter(
                    has=page.get_by_role("link", name="River", exact=True)
                )
                expect(
                    card.get_by_text(re.compile(r"^Rank \d+(?:\.\d+)?$"))
                ).to_have_count(3)
                expect(
                    card.get_by_text(re.compile(r"^Average \d+\.\d{2}$"))
                ).to_be_visible()
                expect(
                    page.get_by_text("Authorship · Inconclusive", exact=True)
                ).to_be_visible()
                page.get_by_role("heading", level=1).evaluate(
                    "el => el.scrollIntoView({block: 'start'})"
                )
                self.check_layout(page, engine, "unknown-contact-search")
                method = page.get_by_text("How the comparison was made", exact=True)
                method.press("Enter")
                expect(
                    page.get_by_text(
                        re.compile(
                            r"The comparison uses all eligible reference writing"
                        )
                    )
                ).to_be_visible()
                method.press("Enter")
                card.get_by_text("Inspect comparison", exact=False).press("Enter")
                expect(card.get_by_text("Score gaps", exact=True)).to_be_visible()
                overview = page.locator(".contact-assessment")
                if overview.get_by_role("heading", name="Too close to call").count():
                    expect(overview).not_to_contain_text("River")
                    expect(overview).not_to_contain_text("Sam Example")
                expect(
                    card.get_by_role("link", name="Retained gate message")
                ).to_be_visible()
                expect(
                    card.get_by_role("link", name="Compare without River")
                ).to_have_attribute(
                    "href", re.compile(rf"from_run={run_id}.*rule_out={writer.pk}")
                )
                card.get_by_role(
                    "button", name="Compare original passages for River"
                ).press("Enter")
                pair_id = UUID(urlsplit(page.url).path.rstrip("/").rsplit("/", 1)[-1])
                self.db(process_run, pair_id)
                page.get_by_role("link", name="Refresh status", exact=True).press(
                    "Enter"
                )
                expect(
                    page.get_by_role("heading", name="Pairwise authorship comparison")
                ).to_be_visible()
                expect(
                    page.get_by_text("Same-author probability unavailable.", exact=True)
                ).to_be_visible()
                self.check_layout(page, engine, "ranked-passage-comparison")
                citation = page.locator("figure figcaption a").first
                excerpt = (
                    citation.locator("xpath=ancestor::figure")
                    .locator("mark")
                    .inner_text()
                )
                citation.press("Enter")
                expect(page.locator("#cited-passage")).to_have_text(excerpt)
                page.get_by_role("link", name="Back to writing comparison").first.press(
                    "Enter"
                )
                page.get_by_role("link", name="Back to writer ranking").first.press(
                    "Enter"
                )
                card.get_by_text("Inspect comparison", exact=False).press("Enter")
                expect(
                    card.get_by_role("link", name="Open passage comparison for River")
                ).to_be_visible()
                card.get_by_role("link", name="Retained gate message").press("Enter")
                evidence_url = page.url
                expect(
                    page.locator(".original-text").filter(
                        has_text="the morning inspector found muddy tracks"
                    )
                ).to_be_visible()
                page.get_by_text("Analyze evidence", exact=True).press("Enter")
                page.get_by_role("link", name="Find similar writers", exact=True).press(
                    "Enter"
                )
                expect(page.get_by_label("Selected messages only")).to_be_checked()
                expect(
                    page.get_by_role("checkbox", name="Retained gate message")
                ).to_be_checked()
                page.get_by_role("link", name="Back to message").press("Enter")
                expect(page).to_have_url(re.compile("^" + re.escape(evidence_url)))

                page.goto(
                    self.url(
                        "people:writing_style",
                        case_id=self.case.pk,
                        person_id=contact.pk,
                    )
                )
                history = page.get_by_role("region", name="Saved analyses")
                expect(
                    history.get_by_text("2 outgoing messages selected").first
                ).to_be_visible()
                expect(
                    history.get_by_role("link", name="Find similar writers").first
                ).to_have_attribute("href", re.compile(str(run_id)))

    def test_attribute_letter_and_reopen_pasted_sample_without_javascript(self):
        letter = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Letter from the yard",
            body=(
                "Robin checked the lower storage room when the gate opened. The "
                "weather had changed while the driver was waiting near the road. "
                "We will speak with the night crew before the next shift starts."
            ),
        )
        sample = (
            "  Please take the canvas bag to the south door before dark. "
            "The side window was open, and the spare key still hung beside it. "
            "We can check the delivery list again in the morning.  "
        )
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(
                    self.url(
                        "core:evidence:detail",
                        case_id=self.case.pk,
                        kind="text",
                        evidence_id=letter.pk,
                    )
                )
                page.get_by_text("Analyze evidence", exact=True).press("Enter")
                page.get_by_role("link", name="Attribute writing").press("Enter")
                if engine == self.engines[0]:
                    page.get_by_label("Entire source", exact=True).check()
                    save = "Add attribution"
                else:
                    page.get_by_role("link", name="Change attribution").press("Enter")
                    save = "Replace attribution"
                page.get_by_label("Writer", exact=True).select_option(
                    str(self.person.pk)
                )
                page.get_by_label("I have confirmed who wrote this passage").check()
                page.get_by_role("button", name=save).press("Enter")
                expect(
                    page.get_by_role("heading", name="Attributed writing")
                ).to_be_visible()
                page.goto(self.url("people:list", case_id=self.case.pk))
                page.get_by_role("link", name="Find similar writers").press("Enter")
                expect(
                    page.get_by_text(re.compile("reopen this exact text"))
                ).to_be_visible()
                page.get_by_label("Paste writing").fill(sample)
                self.check_layout(page, engine, "case-wide-writing-paste")
                page.get_by_role(
                    "button", name="Find similar writers and save report"
                ).press("Enter")
                run = UUID(urlsplit(page.url).path.rstrip("/").rsplit("/", 1)[-1])
                self.db(process_run, run)
                self.assertEqual(
                    self.db(AnalysisRun.objects.get, pk=run).status,
                    AnalysisRun.Status.COMPLETE,
                )
                page.get_by_role("link", name="Refresh status", exact=True).press(
                    "Enter"
                )
                expect(page.get_by_role("heading", name="Sample text")).to_be_visible()
                expect(
                    page.get_by_role("heading", name="Combined ranking unavailable")
                ).to_be_visible()
                table = page.get_by_role("table", name="Writers by style similarity")
                expect(table.get_by_role("cell", name="Unavailable")).to_be_visible()
                self.assertEqual(
                    page.locator(".contact-pasted-sample").text_content(), sample
                )
                details = page.get_by_text("Inspect comparison", exact=False).first
                details.press("Enter")
                expect(
                    page.get_by_role(
                        "link", name="Letter from the yard", exact=True
                    ).first
                ).to_be_visible()
                self.check_layout(page, engine, "case-wide-writing-result")

    def test_choose_periods_and_read_saved_comparison_without_javascript(self):
        case_id, person_id = self.case.pk, self.person.pk
        person_url = self.url("people:detail", case_id=case_id, person_id=person_id)
        writing_url = self.url(
            "people:writing_style", case_id=case_id, person_id=person_id
        )
        compare_url = f"{writing_url}?mode=compare"
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(person_url)
                page.get_by_role("link", name="Writing style", exact=True).press(
                    "Enter"
                )
                expect(page).to_have_url(writing_url)
                expect(
                    page.get_by_role("heading", name="Writing style", exact=True)
                ).to_be_visible()
                page.get_by_role(
                    "navigation", name="Writing analysis methods"
                ).get_by_role(
                    "link", name="Compare writing over time", exact=True
                ).press("Enter")
                expect(page).to_have_url(compare_url)
                self.check_layout(page, engine, "compare")

                fields = {
                    name: page.locator(f"input[name='{name}']")
                    for name in (
                        "first_start",
                        "first_end",
                        "second_start",
                        "second_end",
                    )
                }
                fields["first_start"].fill("2026-01-01")
                fields["first_end"].fill("2026-03-01")
                fields["second_start"].fill("2026-03-01")
                fields["second_end"].fill("2026-03-31")
                start = page.get_by_role("button", name="Start analysis", exact=True)
                start.press("Enter")
                expect(page.get_by_role("alert")).to_be_visible()
                expect(fields["first_end"]).to_have_value("2026-03-01")
                fields["first_end"].fill("2026-01-31")
                start.press("Enter")
                expect(
                    page.get_by_role("status").filter(has_text=re.compile(r"^Queued$"))
                ).to_be_visible()
                result_url = page.url
                run_id = UUID(urlsplit(result_url).path.rstrip("/").rsplit("/", 1)[-1])
                self.db(self.finish_comparison, run_id)
                page.get_by_role("link", name="Refresh status", exact=True).press(
                    "Enter"
                )
                expect(
                    page.get_by_role(
                        "heading", name="Compared descriptive writing features."
                    )
                ).to_be_visible()

                expect(
                    page.get_by_text(
                        "Differences do not prove a change of author.", exact=False
                    )
                ).to_be_visible()
                page.set_viewport_size({"width": 390, "height": 844})
                self.capture(page, engine, "comparison-result-mobile")
                page.set_viewport_size({"width": 1440, "height": 900})
                self.capture(page, engine, "comparison-result-desktop")

                page.goto(writing_url)
                saved_run = page.locator(f'a[href="{urlsplit(result_url).path}"]')
                expect(saved_run).to_be_visible()
                saved_run.press("Enter")
                expect(
                    page.get_by_role(
                        "heading", name="Compared descriptive writing features."
                    )
                ).to_be_visible()

    def test_saved_profile_links_wording_to_its_original_without_javascript(self):
        receipts = [
            TextMessageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                sender=self.person,
                recipient=self.samples[0].recipient,
                occurred_at=datetime(2026, 1, day, 9, 30, tzinfo=UTC),
                title=title,
                body=body,
            )
            for day, title, body in (
                (
                    8,
                    "Handoff at the pier",
                    "Meet, at noon by the old pier entrance. Bring the north gate "
                    "key. BTW, please check the tide before you leave.",
                ),
                (
                    9,
                    "Warehouse handoff",
                    "Meet at noon near the warehouse. The north gate key is with "
                    "the gardener. BTW, my field notes are in the blue folder.",
                ),
            )
        ]
        writing_url = self.url(
            "people:writing_style", case_id=self.case.pk, person_id=self.person.pk
        )
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(writing_url)
                page.get_by_role("button", name="Start analysis").press("Enter")
                expect(page.get_by_role("link", name="Refresh status")).to_be_visible()
                result_url = page.url
                run_id = UUID(urlsplit(result_url).path.rstrip("/").rsplit("/", 1)[-1])
                self.db(process_run, run_id)
                page.get_by_role("link", name="Refresh status").press("Enter")

                wording = page.get_by_role("region", name="Wording in context")
                expect(
                    wording.locator("mark").filter(has_text="Meet, at noon").first
                ).to_be_visible()
                expect(
                    page.get_by_role("heading", name="Writing patterns")
                ).to_be_visible()
                expect(
                    page.get_by_role("heading", name="How the sample reads")
                ).to_be_visible()
                self.check_layout(page, engine, "profile")

                wording.get_by_role(
                    "link",
                    name="Search this conversation for “Meet, at noon”",
                    exact=False,
                ).first.press("Enter")
                expect(
                    page.get_by_role("navigation", name="Message search results")
                ).to_contain_text("Match 1 of 1")
                expect(
                    page.get_by_text(receipts[0].body, exact=True).first
                ).to_be_visible()
                page.go_back()

                source = wording.locator(f'a[href*="{receipts[0].pk}"]').first
                source.focus()
                expect(source).to_be_focused()
                source.press("Enter")
                expect(
                    page.get_by_text(receipts[0].body, exact=True).first
                ).to_be_visible()
                page.go_back()

                counts = page.locator("summary").filter(has_text="All phrase counts")
                counts.press("Enter")
                expect(counts.locator("..")).to_contain_text("meet at noon")
                entries = page.locator("summary").filter(has_text="All result entries")
                entries.press("Enter")
                punctuation = page.get_by_role("link", name="Punctuation", exact=True)
                punctuation.press("Enter")
                expect(
                    page.get_by_role("heading", name="Punctuation", exact=True)
                ).to_be_visible()
                page.get_by_role("link", name="All entries in this result").press(
                    "Enter"
                )
                expect(punctuation).to_be_visible()

                page.get_by_role(
                    "link", name="Compare writing over time", exact=True
                ).press("Enter")
                self.assertEqual(urlsplit(page.url).path, urlsplit(writing_url).path)
                expect(page.get_by_role("group", name="Later period")).to_be_visible()

    def test_paste_sample_and_inspect_a_supported_match_without_javascript(self):
        def passage(seed, emphatic):
            chooser = random.Random(seed)
            parts = [
                chooser.sample(values.split(), 5)
                for values in (
                    "today later earlier yesterday finally outside recently "
                    "eventually afterward usually sometimes quietly promptly "
                    "normally slowly",
                    "found marked checked measured inspected counted sorted "
                    "stored packed listed opened sealed closed labeled moved",
                    "boxes crates books maps lamps signs tools ropes coins keys "
                    "cards charts stones trays bowls",
                    "shelf window table stairs closet counter walkway bedroom "
                    "entrance fence garden locker bench corner office",
                )
            ]
            sentences = [
                f"{when} i {verb} the {noun} near the {place}."
                for when, verb, noun, place in zip(*parts, strict=True)
            ]
            body = " ".join(sentences)
            return body.upper().replace(".", "!") if emphatic else body

        author = Person.objects.create(case=self.case, first_name="Robin")
        other = Person.objects.create(case=self.case, first_name="Taylor")
        for index in range(6):
            reader = Person.objects.create(case=self.case, first_name=f"Reader {index}")
            for sender, emphatic in ((author, False), (other, True)):
                TextMessageEvidence.objects.create(
                    case=self.case,
                    uploaded_by=self.owner,
                    sender=sender,
                    recipient=reader,
                    title=f"Inventory note {index + 1}",
                    body=passage(index + 20 * emphatic, emphatic),
                )

        url = self.url(
            "people:writing_style", case_id=self.case.pk, person_id=author.pk
        )
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(url)
                page.get_by_role("link", name="Quick comparison").press("Enter")
                subset = page.get_by_text("Choose specific senders", exact=True)
                subset.press("Enter")
                page.get_by_label("People to compare").select_option(
                    [str(author.pk), str(other.pk)]
                )
                page.get_by_label("Writing sample", exact=True).fill(
                    passage(153, False)
                )
                page.get_by_role("button", name="Compare sample").press("Enter")
                expect(
                    page.get_by_role("heading", name="Closest supported match · Robin")
                ).to_be_visible()
                expect(
                    page.get_by_text("Held-out sender agreement", exact=True)
                ).to_be_visible()
                expect(
                    page.get_by_role("columnheader", name="Your sample").first
                ).to_be_visible()
                self.assertNotIn("today", page.url)
                self.check_layout(page, engine, "writing-match")
                page.get_by_role("link", name="Edit your sample").press("Enter")
                expect(page.get_by_label("Writing sample", exact=True)).to_have_value(
                    passage(153, False)
                )

    def test_compare_two_writers_for_a_sequence_without_javascript(self):
        other = Person.objects.create(case=self.case, first_name="Morgan")
        recipient = self.samples[0].recipient

        for title, body in (
            (
                "First confirmed note",
                "the clerk filed the revised invoice inside the records office while "
                "the relief officer reviewed the schedule\n"
                "the signed statement gives a later closing time and the porter "
                "recalls standing near the freight lift",
            ),
            (
                "Second confirmed note",
                "PLEASE KEEP THE ORIGINAL DELIVERY SLIPS TOGETHER UNTIL THE REVIEW "
                "IS COMPLETE. MARK THE CHECKED ENTRIES ON YOUR COPY. OUR NEXT SHIFT "
                "WILL COMPARE THE SIGNATURES WITH THE LOG FROM THE NORTH ENTRANCE.",
            ),
            (
                "Disputed note one",
                "the courier left the sealed envelope beside the service entrance "
                "while the night guard checked the ledger",
            ),
            (
                "Disputed note two",
                "the copied receipt lists a different arrival time and the driver "
                "remembers waiting near the loading dock",
            ),
        ):
            TextMessageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                sender=self.person,
                recipient=recipient,
                title=title,
                body=body,
            )

        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(
                    self.url(
                        "people:writing_style",
                        case_id=self.case.pk,
                        person_id=self.person.pk,
                    )
                )
                page.get_by_role("link", name="Compare two writers").press("Enter")
                expect(page.get_by_label("First writer", exact=True)).to_have_value(
                    str(self.person.pk)
                )
                page.get_by_label("Second writer", exact=True).select_option(
                    str(other.pk)
                )
                first = page.get_by_label("Use as for First confirmed note")
                second = page.get_by_label("Use as for Second confirmed note")
                first.select_option("first")
                second.select_option("second")
                page.get_by_label("Search messages").fill("Disputed note")
                page.get_by_role("button", name="Find messages").press("Enter")
                expect(first).to_have_value("first")
                expect(second).to_have_value("second")
                disputed_inputs = [
                    page.get_by_label(f"Use as for Disputed note {number}")
                    for number in ("one", "two")
                ]
                for field in disputed_inputs:
                    field.select_option("disputed")
                compare = page.get_by_role("button", name="Compare sequence")
                compare.press("Enter")
                expect(page.get_by_role("alert")).to_be_visible()
                page.get_by_label("I confirm who wrote").check()
                compare.press("Enter")
                outcome = page.get_by_role(
                    "region", name="Closer to Sam Example · confidence undetermined"
                )
                expect(outcome).to_be_visible()
                expect(outcome).to_contain_text("Whole sequence · 2 messages")
                expect(
                    outcome.get_by_role("link", name="Disputed note one")
                ).to_be_visible()
                page.get_by_role("heading", name="Compare two writers").evaluate(
                    "el => el.scrollIntoView({block: 'start'})"
                )
                self.check_layout(page, engine, "two-writers")
                outcome.get_by_text("Comparison details", exact=True).press("Enter")
                outcome.get_by_text("Reference messages for Morgan", exact=False).press(
                    "Enter"
                )
                expect(
                    outcome.get_by_role("link", name="Second confirmed note")
                ).to_be_visible()
                for field in disputed_inputs:
                    field.select_option("")
                page.get_by_label("Paste the disputed sequence").fill(
                    "On my way\nSee you soon"
                )
                compare.press("Enter")
                expect(page.get_by_role("heading", name="Inconclusive")).to_be_visible()
                self.assertNotIn("On+my+way", page.url)

    def test_date_filter_updates_preview_without_reloading_the_form(self):
        writing_url = self.url(
            "people:writing_style", case_id=self.case.pk, person_id=self.person.pk
        )
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page)
                page.goto(writing_url)
                count = page.locator("#writing-message-count")
                expect(count).to_have_text("2 messages selected")
                page.locator("input[name='first_start']").fill("2026-03-01")
                expect(count).to_have_text("1 message selected")
                expect(page).to_have_url(writing_url)
                expect(
                    page.get_by_role("button", name="Start analysis")
                ).to_be_enabled()
                count_url = "**/*writing_counts=1*"
                held = []

                def hold_request(route, _request, held=held):
                    held.append(route)

                page.route(count_url, hold_request)
                with page.expect_request(count_url):
                    page.locator("input[name='first_start']").fill("2026-01-01")
                expect(count).to_have_text("Updating message count…")
                held.pop().abort()
                expect(count).to_have_text(
                    "Message count unavailable. You can still start analysis."
                )
                page.unroute(count_url)
                page.locator("input[name='first_start']").fill("")
                expect(count).to_have_text("2 messages selected")
                page.route(
                    count_url,
                    lambda route: route.fulfill(
                        status=401, json={"code": "authentication_required"}
                    ),
                )
                page.locator("input[name='first_start']").fill("2026-01-01")
                expect(
                    page.get_by_role("heading", name="Your session or access changed")
                ).to_be_visible()
                expect(count).to_have_count(0)

    def test_pair_authorship_from_case_methods_to_cited_original(self):
        chooser = self.url("core:analysis:create", case_id=self.case.pk)
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(chooser)
                page.locator('a[href="?operation=pair_authorship"]').press("Enter")
                for label, record in zip(
                    ("First writing sample", "Second writing sample"),
                    self.samples,
                    strict=True,
                ):
                    page.get_by_label(
                        f"Text message · {record.title}", exact=True
                    ).select_option(label=label)
                self.check_layout(page, engine, "pair-authorship-selection")
                page.get_by_role("button", name="Start analysis", exact=True).press(
                    "Enter"
                )
                expect(
                    page.get_by_role("status").filter(has_text=re.compile(r"^Queued$"))
                ).to_be_visible()
                run_id = UUID(urlsplit(page.url).path.rstrip("/").rsplit("/", 1)[-1])
                self.db(self.finish_comparison, run_id)
                page.get_by_role("link", name="Refresh status", exact=True).press(
                    "Enter"
                )
                expect(
                    page.get_by_role(
                        "heading", name="Pairwise authorship comparison", exact=True
                    ).first
                ).to_be_visible()
                for heading in ("Similar usage", "Different usage", "Measurements"):
                    expect(page.get_by_text(heading, exact=True).first).to_be_visible()
                self.check_layout(page, engine, "pair-authorship-result")
                page.locator("summary#run-details").press("Enter")
                download = page.get_by_role("link", name="Download results", exact=True)
                expect(download).to_have_attribute(
                    "href", re.compile(f"{run_id}/download/")
                )
                with page.expect_download() as saved:
                    download.press("Enter")
                self.assertEqual(
                    saved.value.suggested_filename, f"analysis-{run_id}.json"
                )
                page.get_by_text(
                    "Individual document comparisons (1)", exact=True
                ).press("Enter")
                comparison = page.locator("summary").filter(
                    has_text="January field notes × March field notes"
                )
                comparison.press("Enter")
                expect(
                    comparison.locator("..").get_by_text(
                        re.compile("Character 4-gram cosine")
                    )
                ).to_be_visible()
                source = page.get_by_role(
                    "link", name=self.samples[0].title, exact=True
                ).first
                excerpt = (
                    source.locator("xpath=ancestor::figure")
                    .locator("mark")
                    .text_content()
                )
                source.press("Enter")
                expect(page.locator("mark#cited-passage")).to_have_text(excerpt)
                page.get_by_role("link", name="Back to writing comparison").first.press(
                    "Enter"
                )
                expect(
                    page.get_by_role("heading", name="Similar usage")
                ).to_be_visible()
