"""Exercise saved Evidence Chat reading and question submission."""

import re
from unittest.mock import patch
from uuid import uuid4

from django.utils import timezone
from playwright.sync_api import expect

from cases.models import Case
from config.tests.browser_base import BrowserTestCase
from core.evidence_chat import ai, investigation, jobs, services
from core.evidence_chat.checkpoints import evidence_versions, source_row
from core.evidence_chat.corpus import discover
from core.evidence_chat.tests.selected_fixtures import mixed_choices
from core.models import ChatTurn, EvidenceChat
from phone.models import TextMessageEvidence
from text.models import TextEvidence


class ChatBrowserTests(BrowserTestCase):
    artifact_subdirectory = "evidence-chat"

    def setUp(self):
        super().setUp()
        self.owner = self.make_user("chat-owner")
        self.case = Case.objects.create(owner=self.owner, name="Harbour receipts")
        quote = "The driver field was blank."
        source = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Dispatch receipt",
            body=quote,
        )
        loc = next(r for r in discover(self.case, False) if r["pk"] == str(source.pk))
        chat = EvidenceChat.objects.create(
            case=self.case, created_by=self.owner, title="Driver at North Quay"
        )
        self.turn = ChatTurn.objects.create(
            case=self.case,
            chat=chat,
            ordinal=1,
            asked_by=self.owner,
            question="Who drove the van?",
            submission_id=uuid4(),
            started_at=timezone.now(),
            status="complete",
            mode="ordinary",
            plan={
                "agent_version": 1,
                "cutoff_versions": evidence_versions(self.case),
                "coverage": {"running": 1},
            },
            answer={
                "claims": [
                    {
                        "text": "The dispatch receipt leaves the driver unknown.",
                        "citations": [
                            {
                                "key": loc["key"],
                                "start": 0,
                                "end": len(quote),
                                "quote": quote,
                            }
                        ],
                    }
                ]
            },
        )
        source_row(self.turn, loc, "context").save()

    def mock_question_route(self):
        self.enterContext(
            patch.object(
                ai,
                "turn_execution",
                return_value=(
                    {
                        "location": "external",
                        "backend": "gateway",
                        "provider": "workers-ai",
                        "model": "@cf/mock/synthetic",
                    },
                    "revision",
                ),
            )
        )

    def test_choose_evidence_review_and_send(self):
        self.mock_question_route()
        tokens = mixed_choices(self.case, self.owner)
        for browser in self.engines:
            for javascript in (True, False):
                with (
                    self.subTest(browser=browser, javascript=javascript),
                    self.browser_page(browser, java_script_enabled=javascript) as (
                        _,
                        page,
                    ),
                ):
                    self.authenticate(page)
                    page.goto(self.url("core:chat:list", case_id=self.case.pk))
                    page.get_by_role("button", name="Choose evidence").press("Enter")
                    expect(
                        page.get_by_role("heading", name="Choose evidence")
                    ).to_be_visible()
                    page.get_by_role("button", name="Review selection").press("Enter")
                    error = page.get_by_role("alert")
                    expect(error).to_contain_text("Choose at least one")
                    if javascript:
                        expect(error).to_be_focused()
                    page.goto(self.url("core:chat:choose", case_id=self.case.pk))
                    for group, label in (
                        ("Document extractions", "Harbour booking"),
                        ("Saved sessions", "Harper"),
                        (
                            "Findings",
                            "Derived finding · Booking reference From Harbour booking",
                        ),
                    ):
                        page.get_by_role("group", name=group).get_by_role(
                            "checkbox", name=label
                        ).press("Space")
                    page.get_by_role("spinbutton", name="First message").fill("2")
                    page.get_by_role("spinbutton", name="Last message").fill("2")
                    if javascript:
                        for width, height in (
                            (1440, 900),
                            (1440, 1024),
                            (768, 1024),
                            (390, 844),
                            (320, 844),
                        ):
                            page.set_viewport_size({"width": width, "height": height})
                            page.emulate_media(
                                color_scheme="dark" if width == 390 else "light",
                                reduced_motion="reduce",
                            )
                            self.assertTrue(
                                page.evaluate(
                                    "document.documentElement.scrollWidth <= innerWidth"
                                )
                            )
                            self.assertTrue(
                                page.locator(".chat-range label").evaluate_all(
                                    """labels => labels.every(label => {
                                       const text = document.createRange();
                                       text.selectNodeContents(label.firstChild);
                                       return text.getClientRects().length === 1;
                                    })"""
                                )
                            )
                            self.capture(page, browser, f"choose-{width}-{height}")
                        page.emulate_media(forced_colors="active")
                        page.evaluate(
                            "document.documentElement.style.fontSize = '200%'"
                        )
                        self.assertTrue(
                            page.evaluate(
                                "document.documentElement.scrollWidth <= innerWidth"
                            )
                        )
                        self.capture(page, browser, "choose-resized")
                        page.emulate_media(forced_colors="none")
                        page.set_viewport_size({"width": 390, "height": 844})
                    page.get_by_role("button", name="Prepare a summary").press("Enter")
                    expect(
                        page.get_by_role("heading", name="Review selected evidence")
                    ).to_be_visible()
                    expect(
                        page.get_by_text("Message 2 of 3", exact=False)
                    ).to_be_visible()
                    expect(page.get_by_role("textbox", name="Question")).to_have_value(
                        re.compile("Summarize the selected evidence")
                    )
                    if javascript:
                        self.capture(page, browser, "review-mobile")
                    else:
                        self.capture(page, browser, "review-desktop")
                    page.get_by_role("button", name="Send", exact=True).press("Enter")
                    expect(page).to_have_url(re.compile(r"#turn-[a-f0-9-]+$"))
                    scope = page.locator(".chat-sources").filter(
                        has_text="Selected evidence"
                    )
                    scope.locator("summary").press("Enter")
                    expect(
                        scope.get_by_text("Message 2 of 3", exact=False)
                    ).to_be_visible()
                    self.assertEqual(
                        self.db(ChatTurn.objects.order_by("-created_at").first).plan[
                            "selected_evidence"
                        ]["choices"],
                        tokens,
                    )

    def test_question_idea_is_editable_before_sending_with_or_without_javascript(self):
        self.mock_question_route()
        tools_url = self.url("core:analysis:index", case_id=self.case.pk)
        for browser in self.engines:
            for javascript in (True, False):
                with (
                    self.subTest(browser=browser, javascript=javascript),
                    self.browser_page(browser, java_script_enabled=javascript) as (
                        _,
                        page,
                    ),
                ):
                    self.sign_in(page)
                    page.goto(tools_url)
                    if not javascript:
                        page.set_viewport_size({"width": 390, "height": 844})
                        page.locator(".rail-menu > summary").press("Enter")
                    page.get_by_role("link", name="Evidence chat", exact=True).press(
                        "Enter"
                    )
                    expect(
                        page.get_by_role("heading", name="Evidence chat", exact=True)
                    ).to_be_visible()
                    expect(
                        page.get_by_role("combobox", name="Review scope")
                    ).to_be_visible()
                    if javascript:
                        self.assert_viewport_reflow(page, browser, "chat-draft")
                        expect(
                            page.get_by_role("link", name="Saved chats", exact=True)
                        ).to_be_visible()
                        page.set_viewport_size({"width": 1440, "height": 900})
                    else:
                        page.emulate_media(color_scheme="dark")
                        self.capture(page, browser, "chat-draft-mobile-dark")
                    initial_questions = self.db(ChatTurn.objects.count)
                    page.get_by_role("link", name="Find a passage").press("Enter")
                    question = page.get_by_role("textbox", name="Question")
                    expect(question).to_have_value(
                        re.compile(
                            r"Which messages or passages mention a change of plans\?"
                        )
                    )
                    expect(question).to_be_focused()
                    self.assertEqual(self.db(ChatTurn.objects.count), initial_questions)
                    text = f"Which record names the driver? {browser} {javascript}"
                    question.fill(text)
                    page.get_by_role("button", name="Send", exact=True).press("Enter")
                    expect(page).to_have_url(re.compile(r"#turn-[a-f0-9-]+$"))
                    expect(
                        page.get_by_role("region", name="Conversation").get_by_role(
                            "heading", name=text, exact=True
                        )
                    ).to_be_in_viewport()
                    self.assertEqual(
                        self.db(ChatTurn.objects.count), initial_questions + 1
                    )
                    self.assertTrue(
                        self.db(ChatTurn.objects.filter(question=text).exists)
                    )

                    if javascript:
                        page.goto(self.url("core:chat:list", case_id=self.case.pk))
                        page.get_by_role("link", name="Driver at North Quay").press(
                            "Enter"
                        )
                        expect(page).to_have_url(re.compile(r"#latest-turn$"))
                        page.evaluate(
                            "document.documentElement.style.fontSize = '200%'"
                        )
                        transcript = page.get_by_role("region", name="Conversation")
                        expect(
                            transcript.get_by_role("heading", name=self.turn.question)
                        ).to_be_in_viewport()
                        self.assertGreater(
                            transcript.evaluate("(element) => element.clientHeight"),
                            240,
                        )

    def test_rejected_follow_up_keeps_draft_and_error_when_live_reply_finishes(self):
        self.mock_question_route()
        quotes = ("The gate was closed.", "The truck waited.")
        source = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Dispatch message",
            body=" ".join(quotes),
            sender=self.case.people.create(first_name="Dispatcher"),
            recipient=self.case.people.create(first_name="Driver"),
        )
        locator = next(
            r for r in discover(self.case, False) if r["pk"] == str(source.pk)
        )
        source_row(self.turn, locator, "context").save()
        self.turn.answer = {
            "claims": [
                {
                    "text": source.body,
                    "citations": [
                        {
                            "key": locator["key"],
                            "start": source.body.index(quote),
                            "end": source.body.index(quote) + len(quote),
                            "quote": quote,
                        }
                        for quote in quotes
                    ],
                }
            ],
        }
        self.turn.save(update_fields=["answer"])
        conversation = self.url(
            "core:chat:detail", case_id=self.case.pk, chat_id=self.turn.chat_id
        )
        for browser in self.engines:
            with (
                self.subTest(browser=browser),
                self.browser_page(browser) as (
                    context,
                    page,
                ),
            ):
                self.sign_in(page)
                page.goto(conversation)
                draft = "Which other receipts record the driver?"
                question = page.get_by_role("textbox", name="Follow-up question")
                question.fill(draft)
                competing = f"Which receipt lists a plate? {browser}"
                other = context.new_page()
                try:
                    other.goto(conversation)
                    other.get_by_role("textbox", name="Follow-up question").fill(
                        competing
                    )
                    other.get_by_role("button", name="Send", exact=True).click()
                    expect(other).to_have_url(re.compile(r"#turn-[a-f0-9-]+$"))
                finally:
                    other.close()
                page.bring_to_front()
                page.get_by_role("button", name="Send", exact=True).click()
                error = page.get_by_role("alert").get_by_text(
                    "Wait for the current reply before asking a follow-up."
                )
                expect(error).to_be_visible()
                expect(question).to_have_value(draft)
                turn = page.get_by_role("article", name=competing)
                expect(turn.get_by_text("Queued", exact=True)).to_be_visible()
                sources = page.locator(f"#sources-{self.turn.pk}")
                sources.locator("summary").press("Enter")
                quoted_message = (
                    sources.locator("li")
                    .filter(has_text=quotes[1])
                    .get_by_role("link")
                    .first
                )
                quoted_message.focus()
                expect(quoted_message).to_be_focused()
                self.db(
                    ChatTurn.objects.filter(
                        chat_id=self.turn.chat_id, question=competing
                    ).update,
                    status=ChatTurn.Status.FAILED,
                    error_code="chat_interrupted",
                )
                expect(turn.get_by_text("Needs attention", exact=True)).to_be_visible(
                    timeout=25000
                )
                expect(quoted_message).to_be_focused()
                expect(question).to_have_value(draft)
                expect(error).to_be_visible()
                self.assertFalse(
                    self.db(ChatTurn.objects.filter(question=draft).exists)
                )
                self.assertEqual(self.db(EvidenceChat.objects.count), 1)

    def test_count_terms_can_be_edited_and_searched_locally(self):
        self.mock_question_route()
        with (
            patch("core.evidence_chat.checkpoints.enqueue_turn"),
            patch("core.case_search.hosted.search", return_value=[]),
        ):
            turn = services.submit_turn(
                self.owner,
                self.case.pk,
                'How many records mention "driver"?',
                submission_id=uuid4(),
            )
            turn = jobs._claim(turn.pk, turn.delivery_token)
            investigation.step(turn, {"operation": "start"})
        url = self.url(
            "core:chat:reply",
            case_id=self.case.pk,
            chat_id=turn.chat_id,
            turn_id=turn.pk,
        )
        for browser in self.engines:
            with (
                self.subTest(browser=browser),
                self.browser_page(browser, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.set_viewport_size({"width": 390, "height": 844})
                page.goto(url)
                expect(
                    page.get_by_text("1 matching record · 1 occurrence")
                ).to_be_visible()
                term = page.get_by_role("textbox", name="Search term", exact=True)
                expect(term).to_have_value("driver")
                self.capture(page, browser, "local-count")
                page.get_by_role("link", name="View all exact matches").press("Enter")
                expect(page).to_have_url(re.compile("local_only=1"))
                expect(page.get_by_text("1 occurrence in 1 record.")).to_be_visible()
                page.goto(url)
                term.fill("blank")
                page.get_by_role("button", name="Search locally").press("Enter")
                expect(page).to_have_url(re.compile("q=blank"))
                self.assertIn("local_only=1", page.url)
                self.assertNotIn("revision=", page.url)
                expect(page.get_by_text("1 occurrence in 1 record.")).to_be_visible()
                page.goto(
                    self.url(
                        "core:chat:detail", case_id=self.case.pk, chat_id=turn.chat_id
                    )
                )
                page.set_viewport_size({"width": 320, "height": 844})
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                follow_up = page.get_by_role("textbox", name="Follow-up question")
                for field in (term, follow_up):
                    expect(field).to_be_visible()
                    self.assertGreater(field.bounding_box()["width"], 160)
                follow_up.focus()
                self.capture(page, browser, "follow-up-large-text")

    def test_offline_reader_opens_exact_source_with_javascript_disabled(self):
        ChatTurn.objects.bulk_create(
            ChatTurn(
                case=self.case,
                chat_id=self.turn.chat_id,
                ordinal=ordinal,
                asked_by=self.owner,
                question=f"Follow-up {ordinal}",
                submission_id=uuid4(),
                status=ChatTurn.Status.COMPLETE,
                answer={"clarification": "Which receipt should I inspect?"},
            )
            for ordinal in range(2, 12)
        )
        for browser in self.engines:
            with (
                self.subTest(browser=browser),
                self.browser_page(browser, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page)
                page.goto(
                    self.url(
                        "core:chat:reply",
                        case_id=self.case.pk,
                        chat_id=self.turn.chat_id,
                        turn_id=self.turn.pk,
                    )
                )
                expect(page.get_by_text("Evidence cutoff", exact=False)).to_be_visible()
                expect(page.get_by_text("AI suggestion", exact=True)).to_be_visible()
                expect(
                    page.get_by_text(
                        "Evidence still processing or indexing at cutoff.", exact=True
                    )
                ).to_be_visible()
                expect(
                    page.get_by_role("button", name="Update with current evidence")
                ).to_have_count(0)
                expect(page.locator("blockquote")).to_have_text(
                    "The driver field was blank."
                )
                self.capture(page, browser, "saved-answer")
                page.get_by_role("link", name="Reference 1", exact=False).click()
                expect(
                    page.get_by_role("heading", name="Dispatch receipt", exact=True)
                ).to_be_visible()
                page.go_back()
                page.get_by_role("link", name="Back to conversation").press("Enter")
                expect(page).to_have_url(re.compile(rf"\?page=1#turn-{self.turn.pk}$"))
                sources = page.locator(f"#sources-{self.turn.pk}")
                summary = sources.locator("summary")
                expect(summary).to_contain_text("Dispatch receipt")
                summary.press("Enter")
                expect(sources.locator("blockquote")).to_have_text(
                    "The driver field was blank."
                )
                expect(
                    page.get_by_role("heading", name=self.turn.question)
                ).to_be_in_viewport()
