"""Browser journeys for authorized recording playback and transcription review."""

import re
from time import monotonic
from unittest.mock import patch
from urllib.parse import urljoin

from django.core.files.base import ContentFile
from django.test import override_settings
from playwright.sync_api import expect

from audio.models import AudioEvidence
from audio.tests.testing import m4a_bytes
from cases.models import Case, CaseMembership
from config.tests.browser_base import BrowserTestCase
from core.analysis.services import start_run
from core.analysis.tests.test_gateway import TRANSCRIPTION_CONFIG, response
from core.analysis.tests.testing import external_grant_kwargs, wav_bytes
from core.analysis.worker import process_run
from core.models import AnalysisRun


class M4ARecordingBrowserTests(BrowserTestCase):
    artifact_subdirectory = "m4a-recording-browser"

    def setUp(self):
        super().setUp()
        self.owner = self.make_user("m4a-recording-owner")
        self.viewer = self.make_user("m4a-recording-viewer")
        self.case = Case.objects.create(owner=self.owner, name="Synthetic recordings")
        CaseMembership.objects.create(case=self.case, user=self.viewer)
        self.recording = AudioEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic M4A recording",
            file=ContentFile(
                m4a_bytes(seconds=2, channels=2, rate=44100), name="recording.m4a"
            ),
        )

    def test_viewer_plays_and_seeks_m4a_without_javascript(self):
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page, user=self.viewer)
                page.goto(
                    self.url(
                        "core:evidence:detail",
                        case_id=self.case.pk,
                        kind="audio",
                        evidence_id=self.recording.pk,
                    )
                )
                expect(
                    page.get_by_text("Original M4A recording", exact=False)
                ).to_be_visible()
                audio = page.get_by_label("Play Synthetic M4A recording", exact=True)
                expect(audio).to_be_visible()
                expect(page.locator("audio source")).to_have_attribute(
                    "type", "audio/mp4"
                )
                audio.evaluate("node => { node.preload = 'metadata'; node.load(); }")
                # Browser timers are disabled with page JavaScript. Poll from
                # Python so the no-JavaScript journey still waits for media I/O.
                deadline = monotonic() + 15
                while monotonic() < deadline:
                    state = audio.evaluate(
                        """node => ({
                            ready: node.readyState,
                            error: node.error && node.error.message,
                            network: node.networkState
                        })"""
                    )
                    if state["ready"] >= 1 or state["error"] is not None:
                        break
                    page.wait_for_timeout(100)
                self.assertGreaterEqual(state["ready"], 1, f"{engine}: {state}")
                self.assertIsNone(
                    audio.evaluate("node => node.error && node.error.message"),
                    f"{engine} could not decode the synthetic AAC M4A recording",
                )
                self.assertAlmostEqual(
                    audio.evaluate("node => node.duration"), 2, delta=0.1
                )
                audio.evaluate("node => { node.currentTime = 0.5; }")
                expect(audio).to_have_js_property("currentTime", 0.5)
                audio.evaluate("node => node.play()")
                expect(audio).to_have_js_property("paused", False)
                audio.evaluate("node => node.pause()")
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
                    self.capture(page, engine, f"m4a-{width}x{height}")
                audio.focus()
                expect(audio).to_be_focused()
                self.capture(page, engine, "m4a-focus-320")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                self.capture(page, engine, "m4a-200-percent-text-320")
                page.evaluate("document.documentElement.style.fontSize = ''")
                page.set_viewport_size({"width": 390, "height": 844})
                page.emulate_media(color_scheme="dark")
                self.capture(page, engine, "m4a-dark-390")
                page.emulate_media(forced_colors="active", reduced_motion="reduce")
                self.capture(page, engine, "m4a-forced-colors-390")


@override_settings(
    PANDECT_AI_GATEWAY=TRANSCRIPTION_CONFIG | {"max_request_bytes": 1024**2}
)
class TranscriptionComparisonBrowserTests(BrowserTestCase):
    artifact_subdirectory = "transcription-comparison-browser"

    def setUp(self):
        super().setUp()
        self.owner = self.make_user("transcription-comparison-owner")
        self.case = Case.objects.create(owner=self.owner, name="Synthetic review")
        recording = AudioEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic interview",
            file=ContentFile(wav_bytes(seconds=4, rate=16000), name="interview.wav"),
        )
        self.parent, _ = start_run(
            self.owner,
            self.case.pk,
            "transcription",
            [{"kind": "audio", "id": str(recording.pk)}],
            parameters={"backend": "gateway"},
            **external_grant_kwargs(self.case, "transcription"),
        )
        self.complete(
            self.parent.pk,
            {
                "text": "Original model candidate",
                "segments": [
                    {
                        "start": 0,
                        "end": 1,
                        "text": "Original model candidate",
                        "words": [
                            {"word": "Original", "start": 0, "end": 0.3},
                            {"word": "model", "start": 0.3, "end": 0.6},
                            {"word": "candidate", "start": 0.6, "end": 1},
                        ],
                    }
                ],
            },
        )

    def complete(self, run_id, payload):
        with patch("core.analysis.gateway.build_opener") as build:
            build.return_value.open.side_effect = lambda *args, **kwargs: response(
                {"result": payload}
            )
            process_run(run_id)
        run = AnalysisRun.objects.get(pk=run_id)
        self.assertIn(run.status, ("complete", "partial"), run.error_code)
        return run

    def test_record_blind_reference_and_compare_candidates_without_javascript(self):
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page, user=self.owner)
                page.goto(
                    self.url(
                        "core:analysis:detail",
                        case_id=self.case.pk,
                        run_id=self.parent.pk,
                    )
                )
                page.get_by_text("Word timings", exact=True).press("Enter")
                expect(
                    page.get_by_role("link", name="Play Original at", exact=False)
                ).to_be_visible()
                page.get_by_role(
                    "link", name="Compare transcription", exact=True
                ).press("Enter")
                expect(
                    page.get_by_role("heading", name="Choose comparison intervals")
                ).to_be_visible()
                page.locator('input[name="target"][value="0"]').press("Space")
                page.locator('input[name="target"][value="1"]').press("Space")
                page.get_by_role("button", name="Listen to selected intervals").press(
                    "Enter"
                )
                expect(
                    page.get_by_role("heading", name="Listen and record a reference")
                ).to_be_visible()
                expect(page.get_by_text("Original model candidate")).to_have_count(0)
                player = page.get_by_label("Play interval ", exact=False).last
                expect(player).to_be_visible()
                clip = page.request.get(urljoin(page.url, player.get_attribute("src")))
                self.assertEqual(clip.status, 200)
                self.assertEqual(clip.headers["content-type"], "audio/wav")
                self.assertIn("private", clip.headers["cache-control"])
                page.locator('select[name="review-0-kind"]').select_option("no_speech")
                page.locator('select[name="review-1-kind"]').select_option("speech")
                page.locator('textarea[name="review-1-reference"]').fill(
                    "Recovered synthetic phrase"
                )
                start_comparison = page.get_by_role("button", name="Start comparison")
                expect(start_comparison).to_have_accessible_description(
                    re.compile(
                        r"Cloudflare AI Gateway .*whisper-large-v3-turbo.*"
                        r"prepared excerpts.*listening reference stays in the case"
                    )
                )
                start_comparison.press("Enter")
                expect(
                    page.get_by_role("heading", name="Queued", exact=True)
                ).to_be_visible()
                comparison = self.db(
                    lambda: (
                        AnalysisRun.objects.filter(previous_run=self.parent)
                        .order_by("-created_at")
                        .first()
                    )
                )
                self.assertIsNotNone(comparison)
                self.db(
                    self.complete,
                    comparison.pk,
                    {
                        "text": "Inserted Recovered synthetic phrase",
                        "segments": [
                            {"start": 0.1, "end": 0.4, "text": "Inserted"},
                            {
                                "start": 1.2,
                                "end": 2,
                                "text": "Recovered synthetic phrase",
                            },
                        ],
                    },
                )
                page.reload()
                expect(
                    page.get_by_role("heading", name="Comparison scores")
                ).to_be_visible()
                expect(
                    page.get_by_text("0 added · 0 missing · 0 changed")
                ).to_have_count(3)
                expect(
                    page.get_by_text(
                        "1 added word in this no-speech interval", exact=True
                    )
                ).to_have_count(3)
                expect(
                    page.get_by_text(
                        "1 added word across 1 no-speech interval", exact=True
                    )
                ).to_have_count(3)
                expect(
                    page.locator(".transcription-candidates").get_by_text(
                        "Recovered synthetic phrase", exact=True
                    )
                ).to_have_count(3)
                expect(
                    page.locator("blockquote.analysis-source-excerpt").get_by_text(
                        "Recovered synthetic phrase", exact=True
                    )
                ).to_have_count(1)
                page.get_by_text("Submitted audio", exact=True).first.press("Enter")
                expect(
                    page.get_by_text("Gateway receipt", exact=False).first
                ).to_be_visible()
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
                    self.capture(page, engine, f"comparison-{width}-{height}")
                page.set_viewport_size({"width": 390, "height": 844})
                page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                self.capture(page, engine, "comparison-dark-390")
                page.emulate_media(forced_colors="active", reduced_motion="reduce")
                self.capture(page, engine, "comparison-forced-colors-390")
                page.set_viewport_size({"width": 320, "height": 844})
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                self.capture(page, engine, "comparison-200-percent-text-320")
