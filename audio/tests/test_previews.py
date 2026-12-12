"""Original recording access, format validation, and byte-range seeking."""

from pathlib import Path
from struct import pack
from unittest.mock import patch

from allauth.account.models import EmailAddress
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from audio.models import AudioEvidence
from audio.previews import inspect_recording, run_parser, verify_open_file_contents
from audio.tests.testing import m4a_bytes
from cases.models import CaseMembership
from core.analysis.readiness import source_readiness
from core.analysis.services import start_run
from core.analysis.tests.testing import wav_bytes
from core.analysis.worker import process_run
from core.evidence.citation_navigation import citation_link
from core.models import AnalysisRun
from core.r2_storage import PrivateR2Storage
from core.tests.test_r2_storage import ObjectResponse
from core.tests.testing import EvidenceViewTestMixin
from phone.models import CallEvidenceAttachment, PhoneCallEvidence


class RecordingPreviewTests(EvidenceViewTestMixin, TestCase):
    def recording(self, content=None, *, filename="recording.wav"):
        return AudioEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic recording",
            file=SimpleUploadedFile(
                filename, wav_bytes() if content is None else content
            ),
        )

    def play_url(self, item, case=None):
        return reverse(
            "core:evidence:audio_play",
            kwargs={"case_id": (case or self.case).pk, "evidence_id": item.pk},
        )

    def test_roles_play_without_analysis_and_original_bytes_are_preserved(self):
        item = self.recording()
        original = item.file.read()
        for role in ("owner", "editor", "viewer"):
            self.login(role)
            response = self.client.get(self.play_url(item))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.getvalue(), original)
            self.assertEqual(response["Content-Type"], "audio/wav")
            self.assertEqual(response["Accept-Ranges"], "bytes")
            self.assertIn("no-store", response["Cache-Control"])
        self.assertContains(
            self.client.get(self.url("detail", item, kind="audio")), self.play_url(item)
        )
        download = self.client.get(self.url("download", item, kind="audio"))
        self.assertEqual(b"".join(download.streaming_content), original)

    def test_reader_and_seeks_reuse_one_verified_version_until_changed_or_revoked(self):
        data = wav_bytes(seconds=600)
        item = self.recording(data)
        self.login("viewer")
        url = self.play_url(item)
        with (
            patch("audio.previews.run_parser", wraps=run_parser) as parser,
            patch(
                "audio.previews.verify_open_file_contents",
                wraps=verify_open_file_contents,
            ) as verify,
        ):
            self.assertContains(
                self.client.get(self.url("detail", item, kind="audio")), url
            )
            for start in (0, 50000, 9500000):
                response = self.client.get(
                    url, HTTP_RANGE=f"bytes={start}-{start + 99}"
                )
                self.assertEqual(response.getvalue(), data[start : start + 100])
            self.assertEqual((parser.call_count, verify.call_count), (1, 1))
            CaseMembership.objects.filter(
                case=self.case, user=self.users["viewer"]
            ).delete()
            self.assertEqual(self.client.get(url).status_code, 404)
            self.login("owner")
            ongoing = self.client.get(url, HTTP_RANGE="bytes=0-99")
            Path(item.file.path).write_bytes(b"X" + data[1:])
            with self.assertRaisesMessage(OSError, "changed during playback"):
                ongoing.getvalue()
            self.assertEqual(self.client.get(url).status_code, 422)
            self.assertEqual((parser.call_count, verify.call_count), (1, 2))

    def test_remote_seeks_share_verified_spool_with_independent_offsets(self):
        data = wav_bytes()
        item = self.recording(data)
        self.login("viewer")
        storage = PrivateR2Storage(
            account_id="a" * 32,
            bucket_name="synthetic",
            access_key="test",
            secret_key="test",
        )
        metadata = {
            "ETag": '"first"',
            "ContentLength": len(data),
            "LastModified": "one",
        }
        with (
            patch.object(item._meta.get_field("file"), "storage", storage),
            patch.object(
                storage.connection.meta.client, "head_object", return_value=metadata
            ) as head,
            patch(
                "core.r2_storage._read_opener.open",
                side_effect=[
                    ObjectResponse(data, len(data)),
                    ObjectResponse(b"X" + data[1:], len(data)),
                ],
            ) as fetch,
            patch("audio.previews.run_parser", wraps=run_parser) as parser,
            patch(
                "audio.previews.verify_open_file_contents",
                wraps=verify_open_file_contents,
            ) as verify,
        ):
            url = self.play_url(item)
            self.assertContains(
                self.client.get(self.url("detail", item, kind="audio")), url
            )
            first = self.client.get(url, HTTP_RANGE="bytes=0-99")
            second = self.client.get(url, HTTP_RANGE="bytes=100-199")
            self.assertEqual(second.getvalue(), data[100:200])
            self.assertEqual(first.getvalue(), data[:100])
            self.assertEqual(
                (parser.call_count, verify.call_count, fetch.call_count), (1, 1, 1)
            )
            metadata["ETag"] = '"changed"'
            self.assertEqual(self.client.get(url).status_code, 422)
            self.assertEqual(
                (parser.call_count, verify.call_count, fetch.call_count), (1, 2, 2)
            )
            head.side_effect = OSError()
            self.assertEqual(self.client.get(url).status_code, 422)

    def test_byte_ranges_head_suffix_invalid_and_if_range(self):
        item = self.recording()
        original = item.file.read()
        self.login("viewer")
        for header, expected in (
            ("bytes=2-5", original[2:6]),
            ("bytes=20-", original[20:]),
            ("bytes=-8", original[-8:]),
        ):
            response = self.client.get(self.play_url(item), HTTP_RANGE=header)
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.getvalue(), expected)
            self.assertEqual(int(response["Content-Length"]), len(expected))
        for header in (
            "bytes=999999999-",
            "bytes=-0",
            "bytes=8-2",
            "bytes=1-2,4-5",
            "bytes=-",
            "invalid",
        ):
            self.assertEqual(
                self.client.get(self.play_url(item), HTTP_RANGE=header).status_code, 416
            )
        response = self.client.head(self.play_url(item), HTTP_RANGE="bytes=2-5")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, b"")
        self.assertEqual(response["Content-Length"], "4")
        response = self.client.get(
            self.play_url(item), HTTP_RANGE="bytes=2-5", HTTP_IF_RANGE='"old"'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.getvalue(), original)

    def test_large_and_long_recordings_seek_and_prepare_timelines(self):
        self.login("owner")
        rate = 8000
        long_wav = wav_bytes(seconds=1801, rate=rate)
        late_peak = pack("<h", 8192) * (rate // 2)
        long_wav = long_wav[: -len(late_peak)] + late_peak
        for filename, original, duration in (
            ("long.wav", long_wav, 1801),
            ("stereo.m4a", m4a_bytes(seconds=90, channels=2, rate=48000), 90),
            ("short.wav", wav_bytes(seconds=3), 3),
        ):
            with self.subTest(filename=filename):
                item = self.recording(original, filename=filename)
                url = self.play_url(item)
                detail = self.url("detail", item, kind="audio")
                action = self.url("audio_timeline", item, kind="audio")
                reader = self.client.get(detail)
                self.assertContains(reader, url)
                self.assertContains(reader, f'data-duration="{duration}.0"')
                self.assertContains(reader, f'action="{action}"')
                self.assertNotContains(
                    reader, "exceeds the timeline preparation limits"
                )
                response = self.client.get(url, HTTP_RANGE="bytes=-32")
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response.getvalue(), original[-32:])
                size = len(original)
                self.assertEqual(
                    response["Content-Range"], f"bytes {size - 32}-{size - 1}/{size}"
                )
                self.assertEqual(self.client.post(action).status_code, 302)
                run = AnalysisRun.objects.get(
                    case=self.case,
                    operation="audio_metadata",
                    inputs__contains=[{"evidence_id": str(item.pk)}],
                )
                process_run(str(run.pk))
                run.refresh_from_db()
                self.assertEqual(
                    run.status, AnalysisRun.Status.COMPLETE, run.error_code
                )
                metadata = run.result.data["items"][0]
                self.assertEqual(metadata["values"]["Audio-byte SHA-256"], item.sha256)
                timeline = metadata["timeline"]
                self.assertEqual(timeline["duration_seconds"], duration)
                reader = self.client.get(detail)
                self.assertContains(
                    reader, f"&quot;duration_seconds&quot;: {duration}.0"
                )
                self.assertNotContains(reader, f'action="{action}"')
                key = f"audio:{item.pk}"
                state = source_readiness(
                    self.case, "audio_metadata", [(key, item.title)]
                )[key]
                self.assertEqual(state["blocking"], filename != "short.wav")
                self.assertEqual(
                    state["label"],
                    {
                        "long.wav": "Exceeds full audio inspection size limit",
                        "stereo.m4a": "Exceeds full audio decoding limits",
                        "short.wav": "Not yet inspected",
                    }[filename],
                )
                if filename == "long.wav":
                    self.assertEqual(timeline["waveform"][-1], 0.25)
                    self.assertContains(reader, 'data-audio-start="1800.5"')

    def test_m4a_playback_and_ranges_preserve_original_bytes_and_access(self):
        original = m4a_bytes(channels=2, rate=44100)
        item = self.recording(original, filename="recording.m4a")
        url = self.play_url(item)
        self.login("viewer")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "audio/mp4")
        self.assertEqual(response.getvalue(), original)
        self.assertEqual(response["ETag"], f'"{item.sha256}"')
        detail = self.client.get(self.url("detail", item, kind="audio"))
        self.assertContains(detail, 'type="audio/mp4"')
        self.assertContains(detail, "Original M4A recording")
        response = self.client.get(url, HTTP_RANGE="bytes=20-39")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.getvalue(), original[20:40])
        self.assertEqual(response["Content-Range"], f"bytes 20-39/{len(original)}")
        download = self.client.get(self.url("download", item, kind="audio"))
        self.assertEqual(b"".join(download.streaming_content), original)
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "audio_metadata",
            [{"kind": "audio", "id": str(item.pk)}],
        )
        analysis_url = reverse(
            "core:analysis:audio",
            kwargs={
                "case_id": self.case.pk,
                "run_id": run.pk,
                "source_id": run.inputs[0]["id"],
            },
        )
        response = self.client.get(analysis_url, HTTP_RANGE="bytes=20-39")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response["Content-Type"], "audio/mp4")
        self.assertEqual(response.getvalue(), original[20:40])
        self.assertEqual(
            self.client.get(self.play_url(item, self.other_case)).status_code, 404
        )
        self.login("outsider")
        self.assertEqual(self.client.get(url).status_code, 404)
        self.login("viewer")
        AudioEvidence.objects.filter(pk=item.pk).update(sha256="0" * 64)
        self.assertEqual(self.client.get(url).status_code, 422)

    def test_m4a_call_addition_plays_with_its_audio_hash(self):
        original = m4a_bytes()
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Call with M4A recording",
            sender=self.person,
            recipient=self.person,
        )
        attachment = CallEvidenceAttachment.objects.create(
            case=self.case,
            phone_call=call,
            uploaded_by=self.users["owner"],
            transcript="Supplied transcript stays separate",
            file=SimpleUploadedFile("call.m4a", original),
        )
        url = reverse(
            "phone:attachment_play",
            kwargs={
                "case_id": self.case.pk,
                "kind": "phone-call",
                "evidence_id": call.pk,
                "attachment_id": attachment.pk,
            },
        )
        self.login("viewer")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "audio/mp4")
        self.assertEqual(response.getvalue(), original)
        self.assertEqual(response["ETag"], f'"{attachment.audio_sha256}"')
        CallEvidenceAttachment.objects.filter(pk=attachment.pk).update(
            audio_sha256="0" * 64
        )
        self.assertEqual(self.client.get(url).status_code, 422)

    def test_current_access_and_unsupported_changed_truncated_recordings(self):
        item = self.recording()
        url = self.play_url(item)
        self.assertEqual(self.client.get(url).status_code, 302)
        self.login("outsider")
        self.assertEqual(self.client.get(url).status_code, 404)
        self.login("viewer")
        self.assertEqual(
            self.client.get(self.play_url(item, self.other_case)).status_code, 404
        )
        self.assertEqual(self.client.post(url).status_code, 405)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        self.assertEqual(self.client.get(url).status_code, 404)
        self.login("owner")
        for content in (b"<html>active content</html>", wav_bytes()[:-10]):
            bad = self.recording(content)
            self.assertEqual(self.client.get(self.play_url(bad)).status_code, 422)
            self.assertContains(
                self.client.get(self.url("detail", bad, kind="audio")),
                "This recording cannot be played in the reader.",
            )
        AudioEvidence.objects.filter(pk=item.pk).update(sha256="0" * 64)
        self.assertEqual(self.client.get(url).status_code, 422)
        EmailAddress.objects.filter(user=self.users["owner"]).update(verified=False)
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_call_reader_paginates_additions_and_only_inspects_the_selected_recording(
        self,
    ):
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Call with recordings",
            sender=self.person,
            recipient=self.person,
        )
        content = wav_bytes()
        transcript = "One repeated word. " * 100 + "End of supplied transcript."
        attachments = [
            CallEvidenceAttachment.objects.create(
                case=self.case,
                phone_call=call,
                uploaded_by=self.users["owner"],
                transcript=transcript,
                file=SimpleUploadedFile(f"call-{index}.wav", content),
            )
            for index in range(11)
        ]
        selected = attachments[-1]
        detail_url = self.url("detail", call, kind="phone-call")
        other = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Another call",
            sender=self.person,
            recipient=self.person,
        )
        self.login("viewer")
        with patch(
            "audio.templatetags.audio_reader.inspect_recording",
            wraps=inspect_recording,
        ) as inspect:
            first_page = self.client.get(detail_url)
            self.assertEqual(len(first_page.context["attachments"]), 10)
            self.assertNotContains(first_page, "call-10.wav")
            self.assertNotContains(first_page, "End of supplied transcript.")
            self.assertContains(first_page, "attachment_page=2#call-content-heading")
            page_two = self.client.get(detail_url, {"attachment_page": 2})
            self.assertContains(
                page_two, f"audio_attachment={selected.pk}#attachment-{selected.pk}"
            )
            self.assertContains(page_two, "Read full supplied transcript")
            self.assertNotContains(page_two, "call-0.wav")
            self.assertNotContains(page_two, "<audio")
            self.assertContains(
                self.client.get(
                    self.url("detail", other, kind="phone-call"),
                    {"audio_attachment": selected.pk},
                ),
                "This recording or transcript is unavailable.",
            )
            inspect.assert_not_called()
            response = self.client.get(
                detail_url,
                {"audio_attachment": selected.pk, "audio_interval": "0,0.5"},
            )
            self.assertContains(response, 'id="attachment-' + str(selected.pk) + '"')
            self.assertContains(response, "#t=0,0.5")
            self.assertContains(response, "End of supplied transcript.")
            self.assertNotContains(response, "call-0.wav")
            self.assertContains(response, "Browse all recordings and transcripts")
            inspect.assert_called_once()
            self.assertEqual(inspect.call_args.kwargs["attachment"].pk, selected.pk)

        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "audio_metadata",
            [
                {
                    "kind": "phone-call",
                    "id": str(call.pk),
                    "attachment_id": str(selected.pk),
                }
            ],
        )
        signed = citation_link(
            detail_url + f"#attachment-{selected.pk}",
            reverse("core:analysis:detail", args=[self.case.pk, run.pk]),
            self.case.pk,
            "Back to finding",
        )
        self.assertContains(self.client.get(signed), "End of supplied transcript.")

    def test_call_recording_checks_exact_parent_and_audio_hash(self):
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Call",
            sender=self.person,
            recipient=self.person,
        )
        other = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Other call",
            sender=self.person,
            recipient=self.person,
        )
        attachment = CallEvidenceAttachment.objects.create(
            case=self.case,
            phone_call=call,
            uploaded_by=self.users["owner"],
            transcript="Supplied transcript",
            file=SimpleUploadedFile("call.wav", wav_bytes()),
        )
        kwargs = {
            "case_id": self.case.pk,
            "kind": "phone-call",
            "evidence_id": call.pk,
            "attachment_id": attachment.pk,
        }
        url = reverse("phone:attachment_play", kwargs=kwargs)
        self.login("viewer")
        self.assertEqual(self.client.get(url).getvalue(), wav_bytes())
        reader = self.url("detail", call, kind="phone-call")
        self.assertNotContains(self.client.get(reader), url)
        self.assertContains(
            self.client.get(reader, {"audio_attachment": attachment.pk}), url
        )
        self.assertEqual(
            self.client.get(
                reverse(
                    "phone:attachment_play", kwargs=kwargs | {"evidence_id": other.pk}
                )
            ).status_code,
            404,
        )
        CallEvidenceAttachment.objects.filter(pk=attachment.pk).update(
            audio_sha256="0" * 64
        )
        self.assertEqual(self.client.get(url).status_code, 422)
