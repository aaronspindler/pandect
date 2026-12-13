"""Bulk preparation covers selected domains, additions, and configured locality."""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.utils import timezone

from core.analysis.bulk import prepare_case_analysis_batch
from core.analysis.execution import configured_external_executions
from core.analysis.reprocessing import start_reprocessing
from core.analysis.tests.test_gateway import TRANSCRIPTION_CONFIG
from core.analysis.tests.test_openai_gateway import OPENAI
from core.analysis.tests.testing import (
    approve_case_execution,
    image_bytes,
    reprocessing_token,
    wav_bytes,
)
from core.analysis.worker import process_run
from core.evidence.types import CALL_KINDS, COMMUNICATION_KINDS, KINDS, LOCATION_KINDS
from core.tests.testing import EvidenceViewTestMixin
from geo.tests.test_geographic_context import MAP_SETTINGS
from geo.tests.testing import EXTERNAL_GEOCODER
from phone.models import CallEvidenceAttachment


class ReprocessingDomainTests(EvidenceViewTestMixin, TestCase):
    def source(self, kind, **overrides):
        values = {
            "case": self.case,
            "uploaded_by": self.users["owner"],
            "title": f"Synthetic {kind}",
        }
        if kind in {"image", "audio", "document"}:
            name, content = {
                "image": ("source.png", image_bytes()),
                "audio": ("source.wav", wav_bytes()),
                "document": ("source.txt", b"Synthetic contact@example.test"),
            }[kind]
            values["file"] = ContentFile(content, name=name)
        if kind in COMMUNICATION_KINDS:
            values |= {
                "sender": self.person,
                "recipient": self.person,
                "occurred_at": timezone.now(),
            }
        if kind in {"text", "text-message"}:
            values["body"] = "The proposed meeting remains unconfirmed."
        if kind in LOCATION_KINDS:
            values |= {
                "address": "Synthetic harbour",
                "latitude": "43.650000",
                "longitude": "-79.380000",
                "observed_at": timezone.now(),
            }
        if kind == "person-location":
            values["person"] = self.person
        if kind == "vehicle-location":
            values["vehicle"] = self.vehicle
        return KINDS[kind].objects.create(**(values | overrides))

    def start(self, kinds, *, approved=False):
        if approved:
            approve_case_execution(
                self.case,
                self.users["owner"],
                configured_external_executions(self.case),
            )
        batch, _ = start_reprocessing(
            self.users["owner"],
            self.case.pk,
            submission_id=uuid4(),
            kinds=list(kinds),
            route_token=reprocessing_token(self.case, self.users["owner"], kinds),
        )
        return batch

    def drain(self, batch):
        for _ in range(100):
            prepare_case_analysis_batch(batch.pk)
            batch.refresh_from_db()
            if batch.status != "queued":
                self.assertEqual(batch.status, "complete", batch.error_code)
                return
        self.fail("Reprocessing did not finish preparing its selected domains")

    @override_settings(PANDECT_AI_GATEWAY=OPENAI)
    def test_audio_only_routes_require_transcription_on_the_selected_backend(self):
        self.source("audio")
        batch = self.start(("audio",), approved=True)
        self.drain(batch)
        self.assertEqual(
            set(batch.runs.values_list("operation", flat=True)), {"audio_metadata"}
        )
        self.assertNotIn("content_events:gateway", batch.scope["executions"])

    @override_settings(
        PANDECT_AI_GATEWAY=TRANSCRIPTION_CONFIG | {"stored_key_providers": ["openai"]}
    )
    def test_all_domains_include_files_messages_and_every_call_recording(self):
        sources = {kind: self.source(kind) for kind in KINDS}
        attachments = {}
        for kind in CALL_KINDS:
            parent = "phone_call" if kind == "phone-call" else "facetime"
            attachments[kind] = CallEvidenceAttachment.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                transcript="Synthetic supplied transcript.",
                file=ContentFile(wav_bytes(), name="call.wav"),
                **{parent: sources[kind]},
            )
        batch = self.start(KINDS, approved=True)
        self.drain(batch)
        runs = list(batch.runs.all())
        self.assertEqual(
            {source["kind"] for run in runs for source in run.inputs}, set(KINDS)
        )
        self.assertEqual(batch.processed_sources, len(KINDS) + len(attachments))
        self.assertEqual(batch.unavailable_sources, 0)
        for kind, expected in (
            ("image", {"image_metadata", "ocr", "plate_ocr"}),
            ("audio", {"audio_metadata", "transcription"}),
            ("document", {"native_text"}),
            ("text-message", {"comm_patterns", "session_summaries"}),
        ):
            with self.subTest(kind=kind):
                self.assertTrue(
                    expected
                    <= {
                        run.operation
                        for run in runs
                        if any(source["kind"] == kind for source in run.inputs)
                    }
                )
        for kind, addition in attachments.items():
            with self.subTest(kind=kind):
                transcriptions = [
                    run
                    for run in runs
                    if run.operation == "transcription"
                    and run.inputs[0]["attachment_id"] == str(addition.pk)
                ]
                self.assertEqual(
                    [run.parameters["backend"] for run in transcriptions], ["gateway"]
                )
                self.assertTrue(
                    any(
                        run.operation == "entities"
                        and any(
                            source["attachment_id"] == str(addition.pk)
                            for source in run.inputs
                        )
                        for run in runs
                    )
                )
                self.assertTrue(
                    any(
                        run.operation == "conversation_link"
                        and any(
                            source["attachment_id"] == str(addition.pk)
                            for source in run.inputs
                        )
                        for run in runs
                    )
                )

    @override_settings(
        PANDECT_AI_GATEWAY=TRANSCRIPTION_CONFIG | {"stored_key_providers": ["openai"]}
    )
    def test_new_call_transcript_receives_exact_communication_followups(self):
        call = self.source("phone-call")
        addition = CallEvidenceAttachment.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            phone_call=call,
            file=ContentFile(wav_bytes(), name="call.wav"),
        )
        batch = self.start(("phone-call",), approved=True)
        self.drain(batch)
        transcription = batch.runs.get(operation="transcription")
        self.assertTrue(transcription.external_processing)
        words = "Synthetic spoken claim."
        with patch(
            "core.analysis.gateway.GatewayClient.request",
            return_value={
                "text": words,
                "segments": [{"start": 0, "end": 1, "text": words}],
            },
        ):
            process_run(transcription.pk)
        transcription.refresh_from_db()
        self.assertEqual(transcription.status, "complete", transcription.error_code)
        followups = list(
            batch.runs.filter(previous_run=transcription, operation="conversation_link")
        )
        self.assertCountEqual(
            [run.external_processing for run in followups], [False, True]
        )
        for run in followups:
            self.assertEqual(run.inputs[0]["attachment_id"], str(addition.pk))
            self.assertEqual(run.inputs[0]["result_id"], str(transcription.result.pk))

    def test_message_pages_cover_null_times_and_only_selected_call_kinds(self):
        moment = timezone.now()
        messages = [
            self.source(
                "text-message",
                occurred_at=moment + timedelta(seconds=index) if index < 25 else None,
            )
            for index in range(27)
        ]
        call = self.source("phone-call", occurred_at=moment)
        self.source("facetime", occurred_at=moment)
        batch = self.start(("text-message", "phone-call"))
        self.drain(batch)
        runs = list(batch.runs.all())
        self.assertEqual(
            set(
                batch.conversation_groupings.values_list(
                    "sessions__members__message_id", flat=True
                )
            ),
            {message.pk for message in messages},
        )
        self.assertEqual(
            {source["kind"] for run in runs for source in run.inputs},
            {"text-message", "phone-call"},
        )
        self.assertTrue(
            any(
                run.operation == "conversation_link"
                and any(source["kind"] == "text-message" for source in run.inputs)
                and any(source["evidence_id"] == str(call.pk) for source in run.inputs)
                for run in runs
            )
        )
        self.assertEqual(batch.processed_sources, 28)

    def test_all_call_transcript_additions_are_prepared_across_page_boundaries(self):
        call = self.source("phone-call")
        additions = [
            CallEvidenceAttachment.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                phone_call=call,
                transcript=f"Synthetic addition {index}.",
            )
            for index in range(26)
        ]
        unselected = self.source("facetime")
        CallEvidenceAttachment.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            facetime=unselected,
            transcript="Unselected addition.",
        )
        batch = self.start(("phone-call",))
        self.drain(batch)
        self.assertEqual(batch.processed_sources, 27)
        self.assertEqual(
            {
                source["attachment_id"]
                for run in batch.runs.filter(operation="entities")
                for source in run.inputs
            },
            {str(addition.pk) for addition in additions},
        )
        self.assertTrue(
            all(
                source["kind"] == "phone-call"
                for run in batch.runs.all()
                for source in run.inputs
            )
        )

    @override_settings(**(EXTERNAL_GEOCODER | MAP_SETTINGS))
    def test_geographic_methods_follow_each_operator_configured_locality(self):
        self.source("location")
        for geocoder_local, context_local in ((True, False), (False, True)):
            with self.settings(
                PANDECT_GEOCODER_LOCAL=geocoder_local,
                PANDECT_MAP_CONTEXT_LOCAL=context_local,
            ):
                for external_enabled in (False, True):
                    with self.subTest(
                        geocoder_local=geocoder_local, external_enabled=external_enabled
                    ):
                        self.case.external_ai_enabled = external_enabled
                        self.case.save(update_fields=["external_ai_enabled"])
                        batch = self.start(("location",))
                        self.drain(batch)
                        for operation, local in (
                            ("geocode_locations", geocoder_local),
                            ("geographic_context", context_local),
                        ):
                            runs = list(batch.runs.filter(operation=operation))
                            self.assertEqual(bool(runs), local or external_enabled)
                            for run in runs:
                                self.assertEqual(run.external_processing, not local)
                                self.assertEqual(
                                    run.parameters["_execution"]["location"],
                                    "local" if local else "external",
                                )

    def test_failure_total_remains_exact_when_error_details_are_capped(self):
        for _ in range(60):
            self.source("image")
        batch = self.start(("image",))
        with patch(
            "core.analysis.reprocessing.start_run",
            side_effect=ValidationError("Synthetic method failure"),
        ):
            self.drain(batch)
        self.assertEqual(batch.processed_sources, 60)
        self.assertEqual(batch.unavailable_sources, 60)
        self.assertEqual(len(batch.preparation_errors), 60)
        self.assertFalse(batch.runs.exists())
