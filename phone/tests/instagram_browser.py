"""Folder selection, interrupted uploads, and native Instagram review."""

import json
import re
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID

from PIL import Image
from playwright.sync_api import expect

from cases.models import Case
from config.tests.browser_base import BrowserTestCase
from core.task_delivery import execute_delivery
from document.models import DocumentEvidence
from people.models import Person
from phone.models import InstagramReview

PHOTO_PATH = "photos/image"
VIDEO_PATH = "videos/clip.mp4"
VIDEO = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
CHATS = Path("your_instagram_activity/messages/inbox")
SOURCE_UPLOAD = re.compile(r"/instagram/reviews/[0-9a-f-]+/source/$")
MEDIA_UPLOAD = re.compile(r"/instagram/reviews/[0-9a-f-]+/media/(?:\?.*)?$")


def _jpeg():
    original = BytesIO()
    Image.new("RGB", (8, 8), "white").save(original, format="JPEG")
    return original.getvalue()


def _page(thread, title, *rows):
    return json.dumps(
        {
            "participants": [{"name": "Account"}, {"name": "Contact"}],
            "messages": list(rows),
            "title": title,
            "thread_path": str(CHATS / thread),
        }
    ).encode()


def _asset(thread, path, *, sender, kind, time):
    return {
        "sender_name": sender,
        "timestamp_ms": time,
        kind: [{"uri": str(CHATS / thread / path)}],
    }


def _interrupted_media_handler(seen):
    def intercept_media(route):
        payload = route.request.post_data_buffer or b""
        seen.append(payload)
        if b"clip.mp4" in payload and len(seen) == 2:
            route.abort()
        else:
            route.continue_()

    return intercept_media


class InstagramImportBrowserTests(BrowserTestCase):
    artifact_subdirectory = "instagram-browser"

    def setUp(self):
        super().setUp()
        self.owner = self.make_user("instagram-browser-owner")
        self.case = Case.objects.create(owner=self.owner, name="Synthetic Instagram")

    def _check_reflow(self, page, engine, screen):
        for width, height in (
            (320, 844),
            (390, 844),
            (768, 1024),
            (1440, 1024),
            (1440, 900),
        ):
            page.set_viewport_size({"width": width, "height": height})
            self.assertLessEqual(
                page.evaluate("document.documentElement.scrollWidth"), width + 1
            )
            if (width, height) in {(390, 844), (1440, 900)}:
                self.capture(page, engine, f"{screen}-{width}-{height}")

    def test_select_one_extracted_conversation_and_retry_only_missing_media(self):
        account, contact = [
            Person.objects.create(case=self.case, first_name=name)
            for name in ("Account", "Contact")
        ]
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                TemporaryDirectory() as directory,
                self.browser_page(engine) as (_, page),
            ):
                title = f"Synthetic weekend chat {engine}"
                root = Path(directory) / "export"
                chosen = root / CHATS / "chosen"
                other = root / CHATS / "other"
                (chosen / PHOTO_PATH).parent.mkdir(parents=True)
                (chosen / VIDEO_PATH).parent.mkdir()
                (other / PHOTO_PATH).parent.mkdir(parents=True)
                (chosen / PHOTO_PATH).write_bytes(_jpeg())
                (chosen / VIDEO_PATH).write_bytes(VIDEO)
                unrelated = b"synthetic contents of unselected photo"
                unselected_title = "Synthetic unselected conversation"
                (other / PHOTO_PATH).write_bytes(unrelated)
                (other / "message_1.json").write_bytes(
                    _page(
                        "other",
                        unselected_title,
                        _asset(
                            "other",
                            PHOTO_PATH,
                            sender="Account",
                            kind="photos",
                            time=1000,
                        ),
                    )
                )
                (chosen / "message_1.json").write_bytes(
                    _page(
                        "chosen",
                        title,
                        _asset(
                            "chosen",
                            PHOTO_PATH,
                            sender="Contact",
                            kind="photos",
                            time=2000,
                        ),
                    )
                )
                (chosen / "message_2.json").write_bytes(
                    _page(
                        "chosen",
                        title,
                        _asset(
                            "chosen",
                            VIDEO_PATH,
                            sender="Account",
                            kind="videos",
                            time=1000,
                        ),
                    )
                )
                posted_source = []
                posted_media = []

                def capture_source(request, seen=posted_source):
                    if request.method == "POST" and SOURCE_UPLOAD.search(
                        urlsplit(request.url).path
                    ):
                        seen.append(request.post_data_buffer or b"")

                self.sign_in(page)
                page.clock.install()
                page.goto(self.url("phone:conversation_list", case_id=self.case.pk))
                page.get_by_text("Import messages", exact=True).click()
                page.get_by_role("link", name="Import Instagram messages").click()
                export_folder = page.get_by_label(
                    "Extracted export or conversation folder"
                )
                # The deferred intake script reveals the picker as it binds change.
                expect(export_folder).to_be_visible()
                export_folder.set_input_files(str(root))
                page.get_by_label("chosen", exact=True).check()
                page.get_by_text("Full path for chosen", exact=True).click()
                expect(
                    page.get_by_text(str(CHATS / "chosen"), exact=True)
                ).to_be_visible()
                expect(page.get_by_label("other", exact=True)).not_to_be_checked()
                self._check_reflow(page, engine, "folder-selection")
                page.on("request", capture_source)
                page.route(MEDIA_UPLOAD, _interrupted_media_handler(posted_media))
                prepare = page.get_by_role(
                    "button", name="Prepare selected conversations"
                )
                manifest = re.compile(
                    r"/instagram/reviews/[0-9a-f-]+/manifest/(?:\?.*)?$"
                )
                page.route(manifest, lambda route: None, times=1)
                with page.expect_request(manifest):
                    prepare.click()
                expect(prepare).to_be_disabled()
                page.clock.fast_forward(11000)
                expect(page.locator("[data-instagram-errors]")).to_contain_text(
                    "timed out"
                )
                expect(export_folder).to_be_enabled()
                expect(prepare).to_be_enabled()
                self.assertFalse(posted_source)
                # A transport that still returns a response on cancellation
                # must not advance from the manifest to the source uploads.
                page.evaluate(
                    """() => {
                        const send = window.fetch;
                        window.fetch = async (url, options) => {
                            if (!String(url).includes("/manifest/")) {
                                return send(url, options);
                            }
                            window.fetch = send;
                            const response = await send(url, {
                                ...options, signal: undefined
                            });
                            document.body.dataset.manifestPending = "1";
                            return new Promise(resolve => {
                                options.signal.addEventListener(
                                    "abort", () => resolve(response)
                                );
                            });
                        };
                    }"""
                )
                prepare.click()
                expect(page.locator("body")).to_have_attribute(
                    "data-manifest-pending", "1"
                )
                page.clock.fast_forward(11000)
                expect(prepare).to_be_enabled()
                expect(page.locator("[data-instagram-errors]")).to_contain_text(
                    "timed out"
                )
                self.assertFalse(posted_source)
                prepare.click()
                expect(
                    page.get_by_text(
                        "0 of 1 conversation prepared. Open a review to continue."
                    )
                ).to_be_visible()
                self.assertEqual(len(posted_source), 2)
                self.assertEqual(len(posted_media), 2)
                self.assertTrue(
                    all(
                        unselected_title.encode() not in payload
                        for payload in posted_source
                    )
                )
                self.assertTrue(
                    all(unrelated not in payload for payload in posted_media)
                )
                prepare.click()
                expect(
                    page.get_by_text(
                        "1 of 1 conversation prepared. Open a review to continue."
                    )
                ).to_be_visible()
                self.assertEqual(len(posted_source), 2)
                self.assertEqual(len(posted_media), 3)
                self.assertIn(b"clip.mp4", posted_media[-1])
                page.get_by_role(
                    "link", name=re.compile("Open review for .*chosen")
                ).click()
                expect(
                    page.get_by_text("2 referenced files · 0 missing.", exact=False)
                ).to_be_visible()
                self._check_reflow(page, engine, "review")
                review_id = UUID(urlsplit(page.url).path.rstrip("/").split("/")[-1])
                for person in (account, contact):
                    page.get_by_role("group", name=str(person)).get_by_label(
                        "Case person"
                    ).select_option(str(person.pk))
                page.get_by_role("button", name="Import reviewed messages").click()
                importing = page.get_by_text(
                    "Importing the reviewed conversation and its original files."
                )
                expect(importing).to_be_visible()
                review = self.db(InstagramReview.objects.get, pk=review_id)
                with patch(
                    "phone.instagram_publication._select_sources", side_effect=OSError
                ):
                    self.db(execute_delivery, review.delivery_id)
                retry = page.get_by_role("button", name="Retry import")
                expect(retry).to_be_visible(timeout=15000)
                retry.click()
                expect(importing).to_be_visible()
                review = self.db(InstagramReview.objects.get, pk=review_id)
                self.db(execute_delivery, review.delivery_id)
                expect(
                    page.get_by_role("link", name="Open conversation")
                ).to_be_visible(timeout=15000)
                page.get_by_role("link", name="Open conversation").click()
                expect(page.get_by_role("heading", name=title)).to_be_visible()
                page.get_by_role("link", name="JSON source · Page 2, message 1").click()
                expect(page.get_by_text("/messages/0", exact=True)).to_be_visible()
                page.go_back()
                page.get_by_role("link", name=re.compile(r"Video.*clip\.mp4")).click()
                with page.expect_download() as download:
                    page.get_by_role("link", name="Download original").click()
                self.assertEqual(Path(download.value.path()).read_bytes(), VIDEO)

                page.unroute(MEDIA_UPLOAD)
                direct_uploads = []
                page.route(MEDIA_UPLOAD, _interrupted_media_handler(direct_uploads))
                page.goto(self.url("phone:instagram_start", case_id=self.case.pk))
                expect(export_folder).to_be_visible()
                export_folder.set_input_files(str(chosen))
                expect(page.get_by_label("chosen", exact=True)).to_be_checked()
                page.get_by_role(
                    "button", name="Prepare selected conversations"
                ).click()
                expect(
                    page.get_by_text(
                        "0 of 1 conversation prepared. Open a review to continue."
                    )
                ).to_be_visible()
                page.get_by_role("link", name="Open review for chosen").click()
                folder = page.get_by_label("Conversation folder", exact=True)
                attach = page.get_by_role("button", name="Upload matching attachments")
                expect(folder).to_be_visible()
                folder.set_input_files(str(other))
                attach.click()
                expect(
                    page.get_by_text(
                        "Choose the conversation folder with the same original JSON "
                        "pages as this review."
                    )
                ).to_be_visible()
                self.assertEqual(len(direct_uploads), 2)
                folder.set_input_files(str(chosen))
                attach.click()
                expect(
                    page.get_by_text("2 referenced files · 0 missing.", exact=False)
                ).to_be_visible()
                self.assertEqual(len(direct_uploads), 3)
                page.get_by_role("button", name="Cancel and clear staged files").click()

    def test_native_forms_stage_and_cancel_one_conversation(self):
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                thread = "manual"
                original = _page(
                    thread,
                    "Synthetic native forms",
                    _asset(
                        thread, PHOTO_PATH, sender="Account", kind="photos", time=1000
                    ),
                )
                self.sign_in(page)
                page.goto(self.url("phone:instagram_start", case_id=self.case.pk))
                page.get_by_role("button", name="Review files individually").click()
                page.get_by_label("Message JSON page").set_input_files(
                    {
                        "name": "message_1.json",
                        "mimeType": "application/json",
                        "buffer": original,
                    }
                )
                page.get_by_role("button", name="Stage JSON page").click()
                expect(
                    page.get_by_text("1 referenced file · 1 missing.", exact=False)
                ).to_be_visible()
                page.get_by_text("Review files individually", exact=True).click()
                page.get_by_label(f"File for {PHOTO_PATH}", exact=True).set_input_files(
                    {
                        "name": "image",
                        "mimeType": "application/octet-stream",
                        "buffer": _jpeg(),
                    }
                )
                page.get_by_role("button", name="Stage this attachment").click()
                expect(
                    page.get_by_text("1 referenced file · 0 missing.", exact=False)
                ).to_be_visible()
                review_id = UUID(urlsplit(page.url).path.rstrip("/").split("/")[-1])
                self.assertFalse(
                    self.db(DocumentEvidence.objects.filter(case=self.case).exists)
                )
                page.get_by_role("button", name="Cancel and clear staged files").click()
                expect(page.get_by_text("Instagram review canceled.")).to_be_visible()
                review = self.db(InstagramReview.objects.get, pk=review_id)
                self.assertEqual(review.state, "cancelled")
                self.assertFalse(self.db(review.files.exists))
