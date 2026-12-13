"""Original-time recording review with synthetic retained results."""

import io
import re
import struct
import wave
from urllib.parse import urlsplit

from django.core.files.base import ContentFile
from playwright.sync_api import expect

from audio.analysis.metadata import audio_metadata
from audio.models import AudioEvidence
from cases.models import Case, CaseMembership
from config.tests.browser_base import BrowserTestCase
from core.analysis.catalogue import project_result
from core.analysis.operations import get_operation
from core.analysis.source_resolution import resolve_inputs
from core.analysis.source_selection import snapshot_sources
from core.analysis.sources import Source, source_item
from core.analysis.tests.testing import wav_bytes
from core.analysis.worker import process_run
from core.models import AnalysisResult, AnalysisRun


class AudioReviewBrowserTests(BrowserTestCase):
    artifact_subdirectory = "audio-review-browser"

    def setUp(self):
        super().setUp()
        self.owner = self.make_user("recording-review-owner")
        self.viewer = self.make_user("recording-review-viewer")
        self.case = Case.objects.create(owner=self.owner, name="Synthetic review")
        CaseMembership.objects.create(case=self.case, user=self.viewer)
        output = io.BytesIO()
        with wave.open(output, "wb") as wav:
            wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            for seconds, peak in ((3, 16000), (4, 0), (4, 16000), (6, 0), (7, 16000)):
                wav.writeframes(struct.pack("<hh", peak, -peak) * (seconds * 4000))
        self.recording = AudioEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Synthetic interview recording",
            file=ContentFile(output.getvalue(), name="interview.wav"),
        )
        selection = {"kind": "audio", "id": str(self.recording.pk)}
        original = snapshot_sources(self.case, [selection])
        source = Source(original[0]["id"], "audio", self.recording)
        self.save_result("audio_metadata", original, audio_metadata([source], {}))
        phrases = [
            (0, 1.5, "Opening phrase"),
            (0.5, 2, "Overlapping phrase"),
            (2, 3, "I will send the signed forms before noon."),
            (3, 7, ""),
            (7, 8, "I will confirm when the forms arrive."),
            *(
                (17 + index * 0.25, 17.25 + index * 0.25, f"Review passage {index + 1}")
                for index in range(28)
            ),
        ]
        candidates = [
            source_item(
                source,
                "Transcript segment candidate"
                if phrase
                else "Interval without transcribed text",
                text=phrase,
                anchors=[source.anchor(start_seconds=start, end_seconds=end)],
                values={"Audio-byte SHA-256": self.recording.sha256},
            )
            for start, end, phrase in phrases
        ]
        transcript = self.save_result("transcription", original, {"items": candidates})
        self.transcript_id = transcript.pk
        derived = snapshot_sources(
            self.case, [selection | {"result_id": str(transcript.pk)}]
        )
        run = self.make_run("content_events", derived)
        (passages,) = resolve_inputs(run, self.case)
        suggestion = source_item(
            passages,
            "Commitment",
            text="Send the signed forms before noon.",
            anchors=[
                passages.anchor(start=segment["start"], end=segment["end"])
                for segment in passages.segments
                if segment["finding_index"] in {2, 4}
            ],
        )
        result = AnalysisResult.objects.create(
            case=self.case, run=run, data={"items": [suggestion]}
        )
        project_result(result)

    def make_run(self, operation, inputs):
        return AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.owner,
            operation=operation,
            method_version=get_operation(operation).version,
            inputs=inputs,
            status=AnalysisRun.Status.COMPLETE,
        )

    def save_result(self, operation, inputs, data):
        run = self.make_run(operation, inputs)
        return AnalysisResult.objects.create(case=self.case, run=run, data=data)

    def reader_url(self):
        return self.url(
            "core:evidence:detail",
            case_id=self.case.pk,
            kind="audio",
            evidence_id=self.recording.pk,
        )

    def test_compare_saved_versions_and_replay_both_citations_by_keyboard(self):
        original = AnalysisResult.objects.get(pk=self.transcript_id)
        rows = original.data["items"]
        rows[2]["text"] = "I will send the signed forms after noon."
        newer = self.save_result("transcription", original.run.inputs, {"items": rows})
        for engine in self.engines:
            for js in (True, False):
                with (
                    self.subTest(engine=engine, javascript=js),
                    self.browser_page(engine, java_script_enabled=js) as (_, page),
                ):
                    self.authenticate(page)
                    page.goto(
                        self.reader_url()
                        + f"?type=audio&audio_transcript={self.transcript_id}"
                    )
                    compare = page.get_by_role("link", name="Compare versions")
                    compare.press("Enter")
                    expect(
                        page.get_by_role(
                            "heading", name="Compare recordings and transcripts"
                        )
                    ).to_be_visible()
                    expect(page.get_by_role("link", name="Cancel")).to_have_attribute(
                        "href",
                        re.compile(
                            f"type=audio.*audio_transcript={self.transcript_id}"
                        ),
                    )
                    selected = page.get_by_role(
                        "checkbox", name=re.compile(self.transcript_id.hex[:8])
                    )
                    expect(selected).to_be_checked()
                    other = page.get_by_role(
                        "checkbox", name=re.compile(newer.pk.hex[:8])
                    )
                    other.press("Space")
                    expect(other).to_be_checked()
                    self.capture(page, engine, f"compare-picker-js-{js}")
                    page.get_by_role("button", name="Start analysis").press("Enter")
                    expect(
                        page.get_by_text("Analysis queued.", exact=True)
                    ).to_be_visible()
                    run_id = urlsplit(page.url).path.rstrip("/").split("/")[-1]
                    self.db(process_run, run_id)
                    page.reload()
                    result = page.get_by_role(
                        "heading", name="Wording differs · 2–3 seconds"
                    )
                    expect(result).to_be_visible()
                    expect(page.locator(".analysis-source-excerpt")).to_have_count(2)
                    if js:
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
                            )
                            self.capture(page, engine, f"compare-{width}x{height}")
                        page.evaluate(
                            "document.documentElement.style.fontSize = '200%'"
                        )
                        self.assertLessEqual(
                            page.evaluate("document.documentElement.scrollWidth"), 321
                        )
                        page.evaluate("document.documentElement.style.fontSize = ''")
                        page.emulate_media(color_scheme="dark", reduced_motion="reduce")
                        self.capture(page, engine, "compare-dark")
                        page.emulate_media(forced_colors="active")
                        self.capture(page, engine, "compare-forced-colors")
                    for version, wording in (
                        (newer.pk, "after noon"),
                        (self.transcript_id, "before noon"),
                    ):
                        citation = page.locator(".analysis-finding-sources li").filter(
                            has_text=wording
                        )
                        citation.get_by_role("link", name="Open original").press(
                            "Enter"
                        )
                        expect(page.locator(".audio-cue-cited")).to_contain_text(
                            wording
                        )
                        self.assertIn(f"audio_transcript={version}", page.url)
                        expect(
                            page.locator("#audio-review audio source")
                        ).to_have_attribute("src", re.compile(r"#t=2,3$"))
                        page.get_by_role("link", name="Back to finding").press("Enter")
                        expect(result).to_be_visible()

    def test_follow_seek_and_replay_quiet_sections(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page, user=self.viewer)
                page.goto(self.reader_url())
                review = page.get_by_role("region", name="Recording review")
                audio = review.locator("audio")
                transcript = review.locator("[data-audio-transcript]")
                play = review.get_by_role("button", name="Play", exact=True)
                active = transcript.locator('[aria-current="true"]')
                follow = review.get_by_role("checkbox", name="Follow transcript")
                skip = review.get_by_role("checkbox", name="Skip quiet sections")
                seek = review.get_by_role("slider", name="Seek recording")
                expect(follow).to_be_checked()
                expect(skip).not_to_be_checked()
                expect(
                    review.get_by_role("region", name="Audio markers").get_by_text(
                        "Sustained near-silence"
                    )
                ).to_have_count(2)
                moments = review.get_by_role("region", name="Key moments")
                expect(moments.get_by_text("AI suggestion")).to_be_visible()
                expect(moments.get_by_role("link")).to_have_count(2)
                expect(active).to_contain_text("Opening phrase")
                expect(seek).to_have_css("background-color", "rgba(0, 0, 0, 0)")
                self.assertTrue(
                    review.locator("canvas").evaluate(
                        """node => {
                            const context = node.getContext('2d');
                            const pixels = context.getImageData(0, 0, 30, node.height);
                            return pixels.data.some((value, i) => i % 4 === 3 && value);
                        }"""
                    )
                )
                self.capture(page, engine, "review-initial-1440x900")

                transcript.locator("li").filter(
                    has_text="Overlapping phrase"
                ).get_by_role("link").click()
                expect(audio).to_have_js_property("currentTime", 0.5)
                expect(audio).to_have_js_property("paused", True)
                expect(active).to_contain_text("Overlapping phrase")
                expect(follow).not_to_be_checked()
                review.get_by_role("button", name="Resume follow").click()
                expect(follow).to_be_checked()
                expect(follow).to_be_focused()

                last = transcript.locator("li").filter(has_text="Review passage 28")
                last.get_by_role("link").click()
                expect(active).to_contain_text("Review passage 28")
                expect(audio).to_have_js_property("paused", True)
                transcript.evaluate("node => { node.scrollTop = 0; }")
                review.get_by_role("button", name="Resume follow").click()
                self.assertGreater(transcript.evaluate("node => node.scrollTop"), 0)
                transcript.hover()
                page.mouse.wheel(0, -200)
                expect(follow).not_to_be_checked()
                seek.press("ArrowLeft")
                expect(audio).to_have_js_property("currentTime", 22.75)
                review.get_by_role("combobox", name="Playback speed").select_option("2")
                expect(audio).to_have_js_property("playbackRate", 2)

                seek.evaluate(
                    "(node, value) => { node.value = value; "
                    "node.dispatchEvent(new Event('input')); }",
                    "2.9",
                )
                expect(audio).to_have_js_property("currentTime", 2.9)
                skip.check()
                play.click()
                skipped = review.locator("[data-audio-skipped-label]")
                expect(skipped).to_have_text("Skipped 00:03–00:06.")
                review.get_by_role("button", name="Pause", exact=True).click()
                review.get_by_role("button", name="Play skipped section").click()
                page.wait_for_function(
                    "media => media.currentTime >= 3.2 && media.currentTime < 6.5",
                    arg=audio.element_handle(),
                )
                review.get_by_role("button", name="Pause", exact=True).click()
                expect(active).to_have_count(0)
                expect(skipped).to_have_text("Skipped 00:03–00:06.")
                expect(
                    review.get_by_role("button", name="Play skipped section")
                ).to_be_visible()

                seek.evaluate(
                    "(node, value) => { node.value = value; "
                    "node.dispatchEvent(new Event('input')); }",
                    "12",
                )
                expect(audio).to_have_js_property("currentTime", 12)
                expect(audio).to_have_js_property("paused", True)
                play.click()
                page.wait_for_function(
                    "media => media.currentTime > 12.1 && media.currentTime < 16.5",
                    arg=audio.element_handle(),
                )
                review.get_by_role("button", name="Pause", exact=True).click()
                expect(skipped).to_have_text("Skipped 00:03–00:06.")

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
                    self.capture(page, engine, f"review-{width}x{height}")
                page.evaluate("document.documentElement.style.fontSize = '200%'")
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 321
                )
                page.evaluate("document.documentElement.style.fontSize = ''")
                page.emulate_media(color_scheme="dark")
                self.capture(page, engine, "review-dark-320")
                page.emulate_media(forced_colors="active", reduced_motion="reduce")
                self.capture(page, engine, "review-forced-colors-320")

    def test_rounded_replay_start_preserves_full_skip_and_allows_later_skips(self):
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page, user=self.viewer)
                page.goto(self.reader_url())
                review = page.get_by_role("region", name="Recording review")
                expect(review.locator("[data-audio-skip]")).to_be_enabled()
                labels = review.evaluate(
                    """review => {
                        const audio = review.querySelector("audio");
                        const replay = review.querySelector("[data-audio-replay]");
                        const label = review.querySelector(
                            "[data-audio-skipped-label]"
                        );
                        const tick = () => audio.dispatchEvent(new Event("timeupdate"));
                        Object.defineProperties(audio, {
                            currentTime: {value: 3.204372000042349, writable: true},
                            readyState: {value: 4},
                            paused: {value: false},
                            seeking: {value: false},
                        });
                        audio.play = async () => {};
                        review.querySelector("[data-audio-skip]").checked = true;
                        tick();
                        const labels = [label.textContent];
                        for (const delta of [-0.000000000042349, 0, 0.0005]) {
                            replay.click();
                            audio.currentTime += delta;
                            tick();
                            labels.push(label.textContent);
                        }
                        audio.currentTime = 12;
                        tick();
                        return [...labels, label.textContent];
                    }"""
                )
                self.assertEqual(labels[:4], ["Skipped 00:03–00:06."] * 4)
                self.assertTrue(labels[-1].startswith("Skipped 00:12–"))

    def test_citation_remains_a_playable_link_without_javascript(self):
        for engine in self.engines:
            with (
                self.subTest(engine=engine),
                self.browser_page(engine, java_script_enabled=False) as (_, page),
            ):
                self.sign_in(page, user=self.viewer)
                page.goto(self.reader_url())
                review = page.get_by_role("region", name="Recording review")
                expect(
                    review.get_by_label("Play Synthetic interview recording")
                ).to_be_visible()
                moment = (
                    review.get_by_role("region", name="Key moments")
                    .get_by_role("link")
                    .first
                )
                moment.click()
                expect(review.locator("audio source")).to_have_attribute(
                    "src", re.compile(r"#t=2,3$")
                )
                self.assertIn(f"audio_transcript={self.transcript_id}", page.url)
                expect(review.get_by_text("Cited passage")).to_be_visible()

    def test_cited_quiet_range_and_back_navigation(self):
        AudioEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Alternate recording",
            file=ContentFile(wav_bytes(), name="alternate.wav"),
        )
        for engine in self.engines:
            with self.subTest(engine=engine), self.browser_page(engine) as (_, page):
                self.sign_in(page, user=self.viewer)
                page.goto(
                    f"{self.reader_url()}?audio_transcript={self.transcript_id}&audio_interval=3.4,4.8"
                )
                review = page.get_by_role("region", name="Recording review")
                audio = review.locator("audio").element_handle()
                skip = review.get_by_role("checkbox", name="Skip quiet sections")
                skip.check()
                review.get_by_role("button", name="Play", exact=True).click()
                page.wait_for_function(
                    "media => media.currentTime > 3.6 && media.currentTime < 4.8",
                    arg=audio,
                )
                expect(
                    review.get_by_role("button", name="Play skipped section")
                ).to_be_hidden()
                page.get_by_role("link", name="Alternate recording", exact=True).click()
                expect(
                    page.get_by_role("heading", name="Alternate recording", exact=True)
                ).to_be_visible()
                self.assertTrue(audio.evaluate("node => node.paused"))
                page.go_back()
                expect(
                    page.get_by_role(
                        "heading", name="Synthetic interview recording", exact=True
                    )
                ).to_be_visible()
                expect(
                    review.get_by_role("button", name="Play", exact=True)
                ).to_have_count(1)
                expect(review.locator("canvas")).to_be_visible()
                expect(skip).to_be_enabled()
                expect(skip).not_to_be_checked()
                self.assertIn(f"audio_transcript={self.transcript_id}", page.url)
                page.get_by_role("link", name="Alternate recording", exact=True).click()
                page.get_by_role(
                    "link", name="Synthetic interview recording", exact=True
                ).click()
                expect(review.locator("canvas")).to_be_visible()
                expect(skip).to_be_enabled()
