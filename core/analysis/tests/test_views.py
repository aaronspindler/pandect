"""Investigator routes enforce current case access for retained analysis work."""

import hashlib
import io
import json
import wave
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.core.files.base import ContentFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from audio.models import AudioEvidence
from cases.models import CaseMembership
from core.analysis.bulk import prepare_case_analysis_batch
from core.analysis.errors import AnalysisError
from core.analysis.operations import get_operation
from core.analysis.services import start_run
from core.analysis.source_picker import source_choices
from core.analysis.tests.test_gateway import CONFIG, TRANSCRIPTION_CONFIG
from core.analysis.tests.testing import (
    external_grant_kwargs,
    image_bytes,
    mock_worker_operation,
    reprocessing_token,
)
from core.analysis.worker import process_run
from core.case_search.discovery import Discovery
from core.case_search.tests.fixtures import indexed
from core.models import AnalysisResult, AnalysisReview, AnalysisRun, CaseAnalysisBatch
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from geo.models import LocationEvidence
from image.models import ImageEvidence
from people.models import Person
from phone.models import (
    CallEvidenceAttachment,
    CommunicationContext,
    FaceTimeEvidence,
    PhoneCallEvidence,
    TextMessageEvidence,
)
from text.models import TextEvidence
from vehicle.models import Vehicle


def wav_bytes():
    stream = io.BytesIO()
    with wave.open(stream, "wb") as recording:
        recording.setnchannels(1)
        recording.setsampwidth(2)
        recording.setframerate(8000)
        recording.writeframes(b"\x00\x00" * 800)
    return stream.getvalue()


class AnalysisViewTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.note = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Selected <script>source</script>",
            body="Write to source@example.test. <script>alert('source')</script>",
        )
        self.foreign = TextEvidence.objects.create(
            case=self.other_case,
            uploaded_by=self.users["outsider"],
            title="Private foreign source",
            body="hidden@example.test",
        )

    @override_settings(PANDECT_AI_GATEWAY=TRANSCRIPTION_CONFIG)
    def test_transfer_notice_describes_enabled_routes_and_mixed_analysis(self):
        self.login("owner")
        self.case.external_ai_enabled = True
        self.case.save(update_fields=["external_ai_enabled"])
        chooser = self.analysis_url("create")
        for url, params, data in (
            (chooser, {"operation": "transcription"}, "Audio from selected recordings"),
            (chooser, {"operation": "text_topics"}, "This runs local checks"),
            (self.analysis_url("reprocess"), {}, "Selected text"),
        ):
            with self.subTest(params=params):
                response = self.client.get(url, params)
                self.assertContains(response, data)
                self.assertContains(response, "Workers AI via Cloudflare AI Gateway")
                self.assertNotContains(response, TRANSCRIPTION_CONFIG["gateway_token"])
        with self.settings(PANDECT_AIRGAP=True):
            response = self.client.get(chooser, {"operation": "text_topics"})
            self.assertNotContains(response, "Workers AI via Cloudflare AI Gateway")
            self.assertFalse(response.context["form"].processing_unavailable)

    def test_empty_supported_source_selection_offers_a_useful_next_action(self):
        self.login("owner")
        response = self.client.get(
            self.analysis_url("create"), {"operation": "native_text"}
        )
        self.assertContains(response, "No suitable sources")
        self.assertContains(
            response, reverse("core:evidence:create", kwargs={"case_id": self.case.pk})
        )
        self.assertContains(response, 'type="submit" disabled>Start analysis')

    @patch("core.case_search.hosted.hits")
    def test_findings_empty_states_link_to_processing_or_reset(self, hosted):
        self.login("viewer")
        browse = self.analysis_url("browse")
        processing = self.analysis_url("processing")
        for params in ({}, {"sort": "value"}, {"history": "all"}):
            with self.subTest(params=params):
                response = self.client.get(browse, params)
                self.assertContains(response, "No findings yet")
                self.assertContains(
                    response, f'href="{processing}">View processing</a>'
                )
                self.assertContains(response, "including checks with no findings")
                self.assertNotContains(response, "Try different keywords")
                self.assertNotContains(response, "Try a name")
                if "sort" in params:
                    self.assertContains(response, "Filters and sort · Applied")
                    self.assertNotContains(
                        response, 'class="catalogue-menu" data-disclosure open'
                    )
        response = self.client.get(browse, {"method": "entities", "sort": "value"})
        self.assertContains(response, 'class="catalogue-menu" data-disclosure open')
        self.assertContains(response, "Try changing or clearing your filters")
        self.assertNotContains(response, "Try a name")
        self.assertContains(
            response, '<label for="id_q">Search findings</label>', html=True
        )
        self.assertContains(response, 'aria-label="Submit findings search"')

        # The catalogue and case-wide search have different forms. A local query
        # stays in the catalogue even when no hosted index has been enabled.
        response = self.client.get(browse, {"q": "paused", "method": "entities"})
        self.assertContains(response, "No matching findings")
        self.assertContains(response, "Try different keywords")
        self.assertNotContains(response, "No findings yet")
        self.assertEqual(response.context["form"]["q"].value(), "paused")
        self.assertContains(
            response, 'id="case-search-query" name="q" type="search" value=""'
        )
        self.assertContains(response, 'href="?method=entities">Clear search</a>')
        self.assertContains(response, f'href="{browse}">Show all findings</a>')

        self.enterContext(indexed(self.case, []))
        response = self.client.get(browse, {"q": "Synthetic search"})
        self.assertContains(response, "No matching findings")
        self.assertContains(response, f'href="{browse}">Show all findings</a>')
        self.assertContains(response, 'value="Synthetic search"')

        response = self.client.get(
            browse, {"q": "Synthetic search", "method": "unavailable"}
        )
        self.assertContains(response, "Check the search and filters")
        self.assertNotContains(response, "No matching findings")
        self.assertContains(response, 'value="Synthetic search"')
        self.assertContains(response, f'href="{browse}">Show all findings</a>')
        hosted.assert_not_called()

    def test_analysis_chooser_defers_source_selection_until_a_task_is_chosen(self):
        self.login("editor")
        for query in ({}, {"operation": "unknown"}):
            response = self.client.get(self.analysis_url("create"), query)
            self.assertContains(response, "All analysis methods")
            self.assertContains(response, 'href="?operation=entities"')
            self.assertNotIn("form", response.context)
            self.assertNotContains(response, 'name="sources"')
            self.assertNotContains(response, ">Start analysis</button>")
        selected = self.client.get(
            self.analysis_url("create"), {"operation": "entities"}
        )
        self.assertEqual(selected.context["operation"], "entities")
        self.assertContains(selected, "Choose evidence")
        self.assertContains(selected, 'name="sources"')
        self.assertContains(selected, "Change analysis")
        self.assertNotContains(selected, 'id="analysis-operation"')
        self.assertFalse(AnalysisRun.objects.exists())

    def test_unfinished_local_search_keeps_the_analysis_draft_unfiltered(self):
        self.login("editor")
        selected = f"text:{self.note.pk}"
        other = self.text()
        notice = "The local search did not finish."
        with patch(
            "core.case_search.discovery.discover", return_value=Discovery(notice=notice)
        ):
            response = self.client.post(
                self.analysis_url("create"),
                {
                    "operation": "entities",
                    "q": "absent",
                    "browse_sources": "search",
                    "sources": [selected],
                    "local_only": "1",
                },
            )
        self.assertContains(response, notice)
        self.assertContains(response, "Unfiltered sources")
        self.assertNotContains(response, "Exact matches")
        self.assertNotContains(response, "Other sources on matching records")
        self.assertNotContains(response, self.foreign.title)
        form = response.context["form"]
        self.assertEqual(form["sources"].value(), [selected])
        self.assertIn(f"text:{other.pk}", dict(form.fields["sources"].choices))

    def test_analysis_chooser_filters_methods_and_keeps_the_current_source(self):
        self.login("editor")
        chooser = self.analysis_url("create")
        filtered = self.client.get(chooser, {"type": "location"})
        self.assertContains(filtered, "?operation=proximity&amp;type=location")
        self.assertNotContains(filtered, "?operation=entities")
        other = self.text()
        focused = f"text:{self.note.pk}"
        selected = self.client.get(chooser, {"source": focused})
        self.assertContains(
            selected, f"?operation=entities&amp;source=text%3A{self.note.pk}"
        )
        self.assertNotContains(selected, "?operation=proximity")
        form_page = self.client.get(
            chooser, {"operation": "entities", "source": focused}
        )
        form = form_page.context["form"]
        self.assertEqual(form["sources"].value(), [focused])
        self.assertIn(f"text:{other.pk}", dict(form.fields["sources"].choices))
        self.assertEqual(
            form_page.context["chooser_url"], f"{chooser}?source=text%3A{self.note.pk}"
        )
        self.assertEqual(
            self.client.get(chooser, {"source": f"text:{self.foreign.pk}"}).status_code,
            404,
        )

    def test_reader_chooser_requires_a_recording_from_the_current_call(self):
        self.login("editor")
        chooser = self.analysis_url("create")
        for kind, model, parent in (
            ("phone-call", PhoneCallEvidence, "phone_call"),
            ("facetime", FaceTimeEvidence, "facetime"),
        ):
            with self.subTest(kind=kind):
                fields = {
                    "case": self.case,
                    "uploaded_by": self.users["owner"],
                    "sender": self.person,
                    "recipient": self.person,
                }
                call = model.objects.create(title="Current call", **fields)
                empty = model.objects.create(title="Call without audio", **fields)
                other = model.objects.create(title="Unrelated call", **fields)
                attachment = CallEvidenceAttachment.objects.create(
                    **{
                        "case": self.case,
                        "uploaded_by": self.users["owner"],
                        parent: call,
                        "file": ContentFile(wav_bytes(), name="current-call.wav"),
                    }
                )
                CallEvidenceAttachment.objects.create(
                    **{
                        "case": self.case,
                        "uploaded_by": self.users["owner"],
                        parent: call,
                        "transcript": "Synthetic transcript",
                    }
                )
                unrelated = CallEvidenceAttachment.objects.create(
                    **{
                        "case": self.case,
                        "uploaded_by": self.users["owner"],
                        parent: other,
                        "file": ContentFile(wav_bytes(), name="unrelated-call.wav"),
                    }
                )
                focus = f"{kind}:{call.pk}"
                reader = self.client.get(
                    reverse("core:evidence:detail", args=[self.case.pk, kind, call.pk])
                )
                self.assertContains(
                    reader, f'{chooser}?source={focus}">All analysis methods'
                )
                methods = self.client.get(chooser, {"source": focus})
                for operation in ("audio_metadata", "transcription"):
                    self.assertContains(
                        methods, f"?operation={operation}&amp;source={kind}%3A{call.pk}"
                    )
                    params = {"source": focus, "operation": operation}
                    response = self.client.get(chooser, params)
                    self.assertContains(response, "Choose a recording from this call")
                    form = response.context["form"]
                    self.assertEqual(
                        list(dict(form.fields["sources"].choices)),
                        [f"{focus}:{attachment.pk}"],
                    )
                    self.assertFalse(form["sources"].value())
                    stale = f"{focus}:{unrelated.pk}"
                    self.assertEqual(
                        self.client.get(
                            chooser, params | {"source": stale}
                        ).status_code,
                        404,
                    )
                    exact = self.client.get(
                        chooser, params | {"source": f"{focus}:{attachment.pk}"}
                    )
                    self.assertEqual(
                        exact.context["form"]["sources"].value(),
                        [f"{focus}:{attachment.pk}"],
                    )
                    no_recordings = self.client.get(
                        chooser, params | {"source": f"{kind}:{empty.pk}"}
                    )
                    self.assertContains(
                        no_recordings, "This call has no retained recordings"
                    )
                    self.assertContains(
                        no_recordings, 'type="submit" disabled>Start analysis'
                    )
                rejected = self.client.post(
                    f"{chooser}?source={focus}",
                    {
                        "operation": "audio_metadata",
                        "submission_id": uuid4(),
                        "sources": [f"{kind}:{other.pk}:{unrelated.pk}"],
                    },
                )
                self.assertIn("sources", rejected.context["form"].errors)
                self.assertFalse(AnalysisRun.objects.exists())

    def test_chooser_requires_exact_retained_text_when_original_has_none(self):
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic document",
            file=ContentFile(b"Contact source@example.test", name="source.txt"),
        )
        chooser = self.analysis_url("create")
        self.login("editor")
        focus = f"document:{document.pk}"
        query = {"source": focus, "operation": "entities"}
        unprepared = self.client.get(chooser, query)
        self.assertContains(unprepared, "Needs extraction")
        self.assertContains(unprepared, 'type="submit" disabled>Start analysis')
        self.assertNotContains(unprepared, 'type="checkbox" name="sources"')

        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(document.pk)}],
        )
        process_run(run.pk)
        prepared = self.client.get(chooser, query)
        self.assertNotContains(prepared, self.note.title)
        self.assertFalse(prepared.context["form"]["sources"].value())
        self.assertContains(prepared, f'value="{focus}:-:{run.result.pk}"')
        self.assertNotContains(prepared, f'value="{focus}" id="id_sources_0"')

    @override_settings(
        PANDECT_GEOCODER_URL="https://lookup.example.test/first",
        PANDECT_GEOCODER_LOCAL=False,
        PANDECT_GEOCODER_NAME="Synthetic geocoder",
        PANDECT_GEOCODER_VERSION="1",
        PANDECT_GEOCODER_ATTRIBUTION="Synthetic reference data",
    )
    def test_geographic_selection_requires_review_before_changing_origin(self):
        point = LocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Reported address",
            address="Synthetic address",
        )
        self.login("owner")
        chooser = self.analysis_url("create")
        screen = self.client.get(chooser, {"operation": "geocode_locations"})
        self.assertNotContains(screen, "external_processing")
        self.assertNotContains(screen, "https://lookup.example.test/first")
        form = screen.context["form"]
        payload = {
            "operation": "geocode_locations",
            "sources": [f"location:{point.pk}"],
            "submission_id": form["submission_id"].value(),
            "route_token": form.route_token,
        }
        with self.settings(PANDECT_GEOCODER_URL="https://another.example.test/second"):
            changed = self.client.post(chooser, payload)
            self.assertContains(changed, "Review the destinations")
            self.assertContains(changed, "https://another.example.test")
            self.assertFalse(AnalysisRun.objects.exists())
            payload["route_token"] = changed.context["form"].route_token
            queued = self.client.post(chooser, payload)
        self.assertEqual(queued.status_code, 302)
        run = AnalysisRun.objects.get()
        self.assertEqual(
            run.parameters["_execution"]["url"], "https://another.example.test/second"
        )
        with patch("geo.analysis.external.geocoding.build_opener") as outbound:
            self.assertEqual(process_run(run.pk), "execution_changed")
        outbound.assert_not_called()

    def test_required_comparison_inputs_are_visible_and_blank_event_never_queues(self):
        point = LocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Reported point",
            latitude=0,
            longitude=0,
        )
        self.login("editor")
        for operation, names in (
            ("style_change", ["group_a", "group_b"]),
            (
                "proximity",
                ["reference_latitude", "reference_longitude", "radius_m", "polygon"],
            ),
            ("location_conflicts", ["event_label"]),
        ):
            with self.subTest(operation=operation):
                response = self.client.get(
                    self.analysis_url("create"), {"operation": operation}
                )
                form = response.context["form"]
                self.assertEqual([field.name for field in form.task_fields], names)
                self.assertFalse(
                    set(names) & {field.name for field in form.assumptions}
                )
                if operation == "style_change":
                    self.assertContains(response, 'name="assign:text:')
                    self.assertContains(response, 'value="group_a"')
                    self.assertContains(response, 'value="group_b"')
                else:
                    self.assertContains(
                        response, 'class="form-layout analysis-task-fields"'
                    )
        payload = self.payload(
            operation="location_conflicts",
            sources=[f"location:{point.pk}"],
            event_label="  ",
        )
        response = self.client.post(self.analysis_url("create"), payload)
        self.assertIn("event_label", response.context["form"].errors)
        self.assertEqual(
            response.context["form"]["sources"].value(), payload["sources"]
        )
        self.assertFalse(AnalysisRun.objects.exists())
        self.assertIn("sources", response.context["form"].errors)
        other = LocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Second point",
            latitude=1,
            longitude=1,
        )
        payload["sources"].append(f"location:{other.pk}")
        valid = self.client.post(
            self.analysis_url("create"), payload | {"event_label": "Reported delivery"}
        )
        self.assertEqual(valid.status_code, 302)
        self.assertEqual(
            AnalysisRun.objects.get().parameters["event_label"], "Reported delivery"
        )

    def test_required_sample_and_area_errors_keep_selection_and_open_options(self):
        self.login("editor")
        response = self.client.post(
            self.analysis_url("create"), self.payload(operation="style_change")
        )
        form = response.context["form"]
        self.assertIn("group_a", form.errors)
        self.assertIn("group_b", form.errors)
        self.assertEqual(form["sources"].value(), [f"text:{self.note.pk}"])
        self.assertContains(response, 'class="analysis-assumptions" open')
        point = LocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Area source",
            latitude=0,
            longitude=0,
        )
        response = self.client.post(
            self.analysis_url("create"),
            self.payload(
                operation="proximity",
                sources=[f"location:{point.pk}"],
                reference_latitude="0",
            ),
        )
        form = response.context["form"]
        self.assertIn("reference_latitude", form.errors)
        self.assertEqual(form["reference_latitude"].value(), "0")
        self.assertEqual(form["sources"].value(), [f"location:{point.pk}"])
        self.assertFalse(AnalysisRun.objects.exists())

    def test_configuration_errors_keep_the_exact_extraction_version(self):
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Two extraction versions",
            file=ContentFile(b"Write to source@example.test.", name="source.txt"),
        )
        runs = []
        for _ in range(2):
            run, _ = start_run(
                self.users["owner"],
                self.case.pk,
                "native_text",
                [{"kind": "document", "id": str(document.pk)}],
            )
            process_run(run.pk)
            runs.append(run)
        selected = f"document:{document.pk}:-:{runs[0].result.pk}"
        self.login("owner")
        response = self.client.post(
            self.analysis_url("create"),
            self.payload(
                operation="content_events", sources=[selected], backend="gateway"
            ),
        )
        form = response.context["form"]
        self.assertIn("No configured service", str(form.non_field_errors()))
        self.assertEqual(form["sources"].value(), [selected])
        self.assertIn(
            f"document:{document.pk}:-:{runs[1].result.pk}",
            dict(form.fields["sources"].choices),
        )
        self.assertEqual(AnalysisRun.objects.count(), 2)

    def test_history_names_current_sources_without_exposing_foreign_case_titles(self):
        own = self.analysis_run(complete=False)
        foreign, _ = start_run(
            self.users["outsider"],
            self.other_case.pk,
            "entities",
            [{"kind": "text", "id": str(self.foreign.pk)}],
        )
        # Inconsistent historical references must not reveal another case's title.
        AnalysisRun.objects.filter(pk=foreign.pk).update(case=self.case)
        self.login("owner")
        response = self.client.get(self.analysis_url("processing"))
        self.assertContains(response, "Selected &lt;script&gt;source&lt;/script&gt;")
        self.assertNotContains(response, self.foreign.title)
        queued_checks = response.context["pending_work"]["checks"]["page"]
        labels = {run.pk: run.source_title for run in queued_checks}
        self.assertEqual(labels[own.pk], self.note.title)
        self.assertEqual(labels[foreign.pk], "Source unavailable")

    def test_title_filter_empty_state_can_be_cleared_without_losing_operation(self):
        self.login("owner")
        self.enterContext(indexed(self.case, []))
        response = self.client.get(
            self.analysis_url("create"),
            {"operation": "entities", "q": "Unmatched synthetic source"},
        )
        self.assertContains(response, "No suitable sources")
        self.assertContains(response, 'name="browse_sources" value="clear"')
        self.assertNotContains(response, self.foreign.title)
        response = self.client.post(
            self.analysis_url("create"),
            self.payload(q="Unmatched synthetic source", browse_sources="clear"),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["query"], "")
        form = response.context["form"]
        self.assertEqual(form["operation"].value(), "entities")
        self.assertEqual(form["sources"].value(), [f"text:{self.note.pk}"])
        self.assertIn(f"text:{self.note.pk}", dict(form.fields["sources"].choices))
        self.assertNotContains(response, self.foreign.title)
        self.assertFalse(AnalysisRun.objects.exists())

    def analysis_url(self, route, *, run=None, case=None, **extra):
        kwargs = {"case_id": (case or self.case).pk, **extra}
        if run is not None:
            kwargs["run_id"] = run.pk
        return reverse(f"core:analysis:{route}", kwargs=kwargs)

    def payload(self, **values):
        return {
            "operation": "entities",
            "submission_id": str(uuid4()),
            "sources": [f"text:{self.note.pk}"],
        } | values

    def analysis_run(
        self,
        *,
        complete=True,
        actor="owner",
        source=None,
        operation="entities",
        parameters=None,
    ):
        item = source or self.note
        run, _ = start_run(
            self.users[actor],
            self.case.pk,
            operation,
            [{"kind": "text", "id": str(item.pk)}],
            parameters=parameters,
        )
        if complete:
            process_run(run.pk)
            run.refresh_from_db()
            self.assertEqual(run.status, "complete", run.error_code)
        return run

    def assert_private(self, response):
        self.assertIn("private", response["Cache-Control"])
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")

    def test_earlier_identifier_results_offer_a_new_run_without_changing_history(self):
        self.login("editor")
        run = self.analysis_run()
        original = run.result.data
        AnalysisRun.objects.filter(pk=run.pk).update(method_version="3")
        url = self.analysis_url("detail", run=run)
        response = self.client.get(url)
        self.assertContains(response, "Earlier identifier rules")
        self.assertContains(response, "Run again with current rules")
        retry = self.client.post(
            self.analysis_url("retry", run=run), {"submission_id": uuid4()}
        )
        self.assertEqual(retry.status_code, 302)
        next_run = AnalysisRun.objects.get(previous_run=run)
        self.assertEqual(next_run.method_version, "5")
        process_run(next_run.pk)
        run.refresh_from_db()
        self.assertEqual(run.method_version, "3")
        self.assertEqual(run.result.data, original)
        self.login("viewer")
        self.assertNotContains(self.client.get(url), "Run again with current rules")

    def test_read_routes_roles_superusers_and_revocation(self):
        run = self.analysis_run()
        paths = [
            self.analysis_url("index"),
            self.analysis_url("detail", run=run),
            self.analysis_url("download", run=run),
            self.analysis_url("report", name="calls"),
        ]
        for role, expected in (
            ("owner", 200),
            ("editor", 200),
            ("viewer", 200),
            ("outsider", 404),
        ):
            self.login(role)
            for path in paths:
                with self.subTest(role=role, path=path):
                    response = self.client.get(path)
                    self.assertEqual(response.status_code, expected)
                    if expected == 200:
                        self.assert_private(response)
        self.users["outsider"].is_superuser = True
        self.users["outsider"].save()
        self.login("outsider")
        self.assertEqual(self.client.get(paths[1]).status_code, 404)
        self.login("viewer")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        self.assertEqual(self.client.get(paths[2]).status_code, 404)

    def test_create_is_current_editor_operation_and_picker_is_scoped(self):
        for role, expected in (
            ("owner", 200),
            ("editor", 200),
            ("viewer", 403),
            ("outsider", 404),
        ):
            self.login(role)
            response = self.client.get(
                self.analysis_url("create"), {"operation": "entities"}
            )
            self.assertEqual(response.status_code, expected)
            if expected == 200:
                self.assertNotContains(response, "source@example.test")
                self.assertContains(
                    response, "Selected &lt;script&gt;source&lt;/script&gt;"
                )
                self.assertNotContains(response, self.foreign.title)
                self.assert_private(response)
        choices = source_choices(self.case, "entities")
        self.assertIn(f"text:{self.note.pk}", [value for value, label in choices])
        self.assertNotIn(f"text:{self.foreign.pk}", [value for value, label in choices])

    def test_evidence_analysis_is_readable_but_only_editors_can_start_it(self):
        url = self.analysis_url(
            "process_evidence", kind="text", evidence_id=self.note.pk
        )
        self.assertEqual(self.client.get(url).status_code, 302)
        for role, expected in (
            ("owner", 302),
            ("editor", 302),
            ("viewer", 302),
            ("outsider", 404),
        ):
            self.login(role)
            with self.subTest(role=role):
                detail = self.client.get(self.url("detail", self.note))
                response = self.client.get(url)
                self.assertEqual(response.status_code, expected)
                if expected == 302:
                    self.assertRedirects(
                        response,
                        self.url("detail", self.note) + "#evidence-findings-heading",
                    )
                    self.assert_private(detail)
                    self.assertContains(detail, 'id="evidence-findings-heading"')
                    self.assertNotContains(detail, 'aria-label="Evidence sections"')
                    if role == "viewer":
                        self.assertNotContains(detail, "All analysis methods")
                        self.assertNotContains(detail, ">Run checks</button>")
                    else:
                        self.assertContains(
                            detail, f'action="{url}#evidence-analysis-error"'
                        )
                        self.assertContains(detail, ">Run checks</button>")
                if role in {"viewer", "outsider"}:
                    self.assertEqual(
                        self.client.post(url, self.payload()).status_code,
                        403 if role == "viewer" else 404,
                    )
        self.assertFalse(AnalysisRun.objects.exists())
        self.login("editor")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, self.payload()).status_code, 404)

    def test_evidence_analysis_retains_collection_filters_separately_from_results_page(
        self,
    ):
        self.login("editor")
        url = self.analysis_url(
            "process_evidence", kind="text", evidence_id=self.note.pk
        )
        suffix = "?q=Selected&type=text&state=all&page=2"
        original = self.url("detail", self.note) + suffix
        self.assertRedirects(
            self.client.get(url + suffix + "&results_page=99"),
            original + "&results_page=99#evidence-findings-heading",
        )
        selected = self.analysis_run(complete=False)
        TextEvidence.objects.bulk_create(
            [
                TextEvidence(
                    case=self.case,
                    uploaded_by=self.users["owner"],
                    title=f"Selected source {number}",
                    body="Synthetic retained source.",
                    sha256=hashlib.sha256(b"Synthetic retained source.").hexdigest(),
                )
                for number in range(30)
            ]
        )
        AnalysisRun.objects.bulk_create(
            [
                AnalysisRun(
                    case=self.case,
                    requested_by=self.users["owner"],
                    operation=selected.operation,
                    method_version=selected.method_version,
                    inputs=selected.inputs,
                )
                for _ in range(25)
            ]
        )
        self.enterContext(
            indexed(
                self.case,
                [
                    ("original", "text", item.pk)
                    for item in TextEvidence.objects.filter(case=self.case)
                ],
            )
        )
        response = self.client.get(original + "&results_page=2")
        self.assertFalse(response.context["info_open"])
        self.assertTrue(response.context["analysis_outcomes_open"])
        self.assertEqual(response.context["page_obj"].number, 2)
        self.assertEqual(response.context["page_obj"].paginator.count, 31)
        self.assertEqual(response.context["analysis_page_obj"].number, 2)
        self.assertEqual(response.context["analysis_page_obj"].paginator.count, 26)
        self.assertEqual(
            [run.pk for run in response.context["analysis_page_obj"]], [selected.pk]
        )
        self.assertNotContains(
            response,
            f'action="{(url + suffix).replace("&", "&amp;")}#evidence-analysis-error"',
        )
        self.assertContains(response, 'aria-label="Analysis history pages"')
        self.assertContains(
            response,
            'href="?q=Selected&amp;type=text&amp;state=all&amp;page=2'
            '&amp;results_page=1#evidence-history-heading"',
        )
        batch_response = self.client.post(
            url + suffix + "&results_page=2",
            {
                "submission_id": str(uuid4()),
                "route_token": reprocessing_token(
                    self.case, self.users["editor"], ["text"], evidence_id=self.note.pk
                ),
            },
        )
        self.assertIn(f"batch={CaseAnalysisBatch.objects.get().pk}", batch_response.url)

    def test_evidence_analysis_uses_url_source_and_ignores_forged_operation_settings(
        self,
    ):
        other = self.text()
        self.login("owner")
        url = self.analysis_url(
            "process_evidence", kind="text", evidence_id=self.note.pk
        )
        response = self.client.get(self.url("detail", self.note))
        self.assertEqual(
            set(response.context["analysis_form"].fields), {"submission_id"}
        )
        self.assertNotContains(response, "Find source titles")
        self.assertNotContains(response, self.foreign.title)
        payload = self.payload(
            operation="content_events",
            sources=[f"text:{self.foreign.pk}", f"text:{other.pk}"],
            external_processing="on",
            include_summary="on",
        )
        submitted = self.client.post(url, payload)
        batch = CaseAnalysisBatch.objects.get()
        self.assertIn(f"batch={batch.pk}", submitted.url)
        self.assertEqual(prepare_case_analysis_batch(batch.pk), "complete")
        runs = list(batch.runs.all())
        self.assertTrue(
            {"entities", "style_profiles", "text_topics"}
            <= {run.operation for run in runs}
        )
        for run in runs:
            self.assertFalse(run.external_processing)
            self.assertEqual(
                [selected["evidence_id"] for selected in run.inputs],
                [str(self.note.pk)],
            )
            if run.operation == "text_topics":
                self.assertFalse(run.parameters["include_summary"])
        for kind, item in (("text", self.foreign), ("image", self.note)):
            target = self.analysis_url(
                "process_evidence", kind=kind, evidence_id=item.pk
            )
            self.assertEqual(self.client.get(target).status_code, 404)
            self.assertEqual(self.client.post(target, self.payload()).status_code, 404)

    def test_archived_evidence_is_excluded_from_new_analysis(self):
        self.login("editor")
        saved_run = self.analysis_run(actor="editor")
        original = (self.note.body, self.note.sha256)
        self.client.post(self.url("archive", self.note))
        url = self.analysis_url(
            "process_evidence", kind="text", evidence_id=self.note.pk
        )
        detail = self.client.get(self.url("detail", self.note))
        self.assertContains(detail, "Archived")
        self.assertNotContains(detail, "Run checks")
        self.assertContains(
            self.client.post(url, self.payload()),
            "A selected source was archived",
            status_code=400,
        )
        chooser = self.analysis_url("create") + "?operation=entities"
        source = f"text:{self.note.pk}"
        self.assertNotContains(self.client.get(chooser), f'value="{source}"')
        self.assertEqual(self.client.get(chooser, {"source": source}).status_code, 404)
        self.assertEqual(
            self.client.post(chooser, self.payload(sources=[source])).status_code, 200
        )
        saved_result = self.client.get(self.analysis_url("detail", run=saved_run))
        self.assertContains(saved_result, "Result withheld")
        self.assertNotContains(saved_result, "source@example.test")
        self.assertTrue(AnalysisResult.objects.filter(run=saved_run).exists())
        self.assertNotContains(saved_result, 'id="run-again"')
        self.assertEqual(
            self.client.get(self.analysis_url("download", run=saved_run)).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(self.analysis_url("retry", run=saved_run)).status_code,
            302,
        )
        self.assertFalse(CaseAnalysisBatch.objects.exists())
        self.assertEqual(list(AnalysisRun.objects.all()), [saved_run])
        self.note.refresh_from_db()
        self.assertEqual((self.note.body, self.note.sha256), original)

    def test_archive_stops_queued_analysis_and_in_progress_publication(self):
        self.login("editor")
        operation = get_operation("entities")

        def archive(source):
            self.assertEqual(
                self.client.post(self.url("archive", source)).status_code, 302
            )

        def analyze(sources, parameters):
            archive(sources[0].item)
            return operation.function(sources, parameters)

        for stage in ("queued", "processing"):
            with self.subTest(stage=stage):
                source = self.text()
                run, _ = start_run(
                    self.users["editor"],
                    self.case.pk,
                    "entities",
                    [{"kind": "text", "id": source.pk}],
                )

                if stage == "queued":
                    archive(source)
                with mock_worker_operation(run, analyze) as resolve_operation:
                    self.assertEqual(process_run(run.pk), "source_archived")
                if stage == "queued":
                    resolve_operation.assert_not_called()
                else:
                    resolve_operation.assert_called_once_with("entities")
                run.refresh_from_db()
                self.assertEqual(run.status, "failed")
                self.assertEqual(run.error_code, "source_archived")
                self.assertFalse(AnalysisResult.objects.filter(run=run).exists())

    def test_evidence_analysis_validation_csrf_and_history_are_scoped(self):
        self.login("owner")
        selected = self.analysis_run()
        other = self.analysis_run(source=self.text(), complete=False)
        url = self.analysis_url(
            "process_evidence", kind="text", evidence_id=self.note.pk
        )
        response = self.client.get(self.url("detail", self.note))
        self.assertEqual(
            [run.pk for run in response.context["analysis_page_obj"]], [selected.pk]
        )
        self.assertNotContains(response, self.analysis_url("detail", run=other))
        invalid = self.client.post(url, {"submission_id": "invalid"})
        self.assertContains(invalid, "Checks could not start", status_code=400)
        self.assertTemplateUsed(invalid, "core/evidence/workspace.html")
        self.assertTrue(invalid.context["analysis_form"].is_bound)
        self.assertEqual(
            invalid.context["analysis_form"]["submission_id"].value(), "invalid"
        )
        self.assertContains(invalid, "source@example.test", status_code=400)
        self.assertContains(invalid, 'id="evidence-details-heading"', status_code=400)
        self.assertContains(invalid, "data-error-summary", status_code=400)
        self.assertContains(invalid, 'id="evidence-analysis-error"', status_code=400)
        self.assertEqual(AnalysisRun.objects.count(), 2)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.users["owner"])
        self.assertEqual(csrf_client.post(url, self.payload()).status_code, 403)

    def test_reader_follows_current_work_after_an_older_intake_batch(self):
        batch = CaseAnalysisBatch.objects.create(
            case=self.case,
            requested_by=self.users["owner"],
            status="failed",
            scope={"type": "added", "kind": "text", "id": str(self.note.pk)},
        )
        self.login("viewer")
        reader = self.url("detail", self.note)
        self.assertContains(self.client.get(reader), "Review stopped analysis")
        run = self.analysis_run(complete=False)
        processing = self.analysis_url("processing")
        for state in ("failed", "complete"):
            CaseAnalysisBatch.objects.filter(pk=batch.pk).update(status=state)
            response = self.client.get(reader)
            self.assertContains(response, f'href="{processing}#in-progress-heading"')
            self.assertNotContains(response, f"batch={batch.pk}")
        CaseAnalysisBatch.objects.filter(pk=batch.pk).update(status="failed")
        process_run(run.pk)
        response = self.client.get(reader)
        self.assertNotContains(response, "Review stopped analysis")
        self.assertNotContains(response, "Refresh status")
        AnalysisRun.objects.filter(pk=run.pk).update(status="failed")
        self.assertContains(self.client.get(reader), "Review failed check")

    def test_evidence_shows_saved_outcomes_even_without_highlighted_findings(self):
        run = self.analysis_run(
            complete=False,
            operation="text_topics",
            parameters={"include_summary": False},
        )
        AnalysisRun.objects.filter(pk=run.pk).update(status=AnalysisRun.Status.EMPTY)
        AnalysisResult.objects.create(
            case=self.case,
            run=run,
            data={"outcome": "empty", "summary": "No recurring topic appeared."},
        )
        self.login("viewer")
        reader = self.url("detail", self.note)
        response = self.client.get(reader)
        self.assertFalse(response.context["findings_page"])
        self.assertContains(response, 'id="evidence-outcomes" class="disclosure" open')
        self.assertContains(response, "No recurring topic appeared.")
        self.assertContains(response, self.analysis_url("detail", run=run))

        # A retained summary must follow the same source availability rules
        # as its canonical result page.
        TextEvidence.objects.filter(pk=self.note.pk).update(sha256="a" * 64)
        unavailable = self.client.get(reader)
        self.assertNotContains(unavailable, "No recurring topic appeared.")
        self.assertContains(
            unavailable, "A retained source is unavailable or has changed."
        )

    def test_evidence_analysis_start_failure_keeps_the_complete_reader_and_submission(
        self,
    ):
        self.login("editor")
        url = self.analysis_url(
            "process_evidence", kind="text", evidence_id=self.note.pk
        )
        submission_id = str(uuid4())
        with patch(
            "core.analysis.reprocessing_views.start_evidence_reprocessing",
            side_effect=AnalysisError("source_changed"),
        ):
            response = self.client.post(
                url + "?q=Selected&state=all", {"submission_id": submission_id}
            )
        self.assertContains(
            response, "A retained source is unavailable or changed", status_code=400
        )
        self.assertTemplateUsed(response, "core/evidence/workspace.html")
        self.assertEqual(
            response.context["analysis_form"]["submission_id"].value(), submission_id
        )
        self.assertContains(response, "source@example.test", status_code=400)
        self.assertContains(response, 'id="evidence-details-heading"', status_code=400)
        self.assertContains(response, 'id="evidence-analysis-error"', status_code=400)
        self.assertEqual(response.context["query"], "Selected")
        self.assertEqual(response.context["state"], "all")
        self.assertFalse(AnalysisRun.objects.exists())

    def test_evidence_highlights_use_latest_result_regardless_of_legacy_decisions(self):
        earlier = self.analysis_run()
        other = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Other retained note",
            body="Contact other@example.test.",
        )
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "entities",
            [
                {"kind": "text", "id": str(self.note.pk)},
                {"kind": "text", "id": str(other.pk)},
            ],
        )
        process_run(run.pk)
        result = AnalysisResult.objects.get(run=run)
        for decision in ("rejected", "accepted"):
            AnalysisReview.objects.create(
                case=self.case,
                result=result,
                item_index=0,
                reviewed_by=self.users["owner"],
                decision=decision,
            )
        # Fill the first history page with newer queued runs.
        AnalysisRun.objects.bulk_create(
            [
                AnalysisRun(
                    case=self.case,
                    requested_by=self.users["owner"],
                    operation=run.operation,
                    method_version=run.method_version,
                    inputs=run.inputs,
                )
                for _ in range(25)
            ]
        )
        self.login("viewer")
        url = self.url("detail", self.note)
        response = self.client.get(url)
        self.assertNotContains(
            response, f'href="{self.analysis_url("detail", run=run)}"'
        )
        self.assertContains(response, "source@example.test", count=3)
        self.assertNotContains(response, "other@example.test")
        self.assertNotContains(response, "Awaiting review")
        target = next(
            row["url"]
            for row in response.context["findings_page"]
            if str(run.pk) in row["url"]
        )
        self.assertContains(response, target.replace("&", "&amp;"))
        self.assertContains(self.client.get(target), "source@example.test")
        second_page = self.client.get(url, {"results_page": 2})
        self.assertContains(second_page, "source@example.test", count=3)
        self.assertContains(second_page, self.analysis_url("detail", run=earlier))
        self.assertEqual(
            {row["id"] for row in response.context["findings_page"]},
            {row["id"] for row in second_page.context["findings_page"]},
        )

        AnalysisReview.objects.create(
            case=self.case,
            result=result,
            item_index=0,
            reviewed_by=self.users["owner"],
            decision="rejected",
        )
        response = self.client.get(url)
        self.assertContains(response, "source@example.test", count=3)
        self.assertContains(response, target.replace("&", "&amp;"))

    def test_evidence_history_opens_embedded_capture_time_until_source_changes(self):
        image = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic photo",
            file=ContentFile(image_bytes(exif=True), name="synthetic.jpeg"),
        )
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "image_metadata",
            [{"kind": "image", "id": str(image.pk)}],
        )
        process_run(run.pk)
        self.login("owner")
        url = self.url("detail", image, kind="image")
        response = self.client.get(url)
        self.assertFalse(response.context["findings_page"])
        self.assertContains(response, "Analysis history")
        history_url = response.context["analysis_page_obj"][0].history_url
        metadata = self.client.get(history_url)
        self.assertContains(metadata, "Capture time candidate")
        self.assertContains(metadata, "2026-10-27T12:34:56")

        ImageEvidence.objects.filter(pk=image.pk).update(sha256="a" * 64)
        response = self.client.get(url)
        self.assertContains(response, "Result unavailable")
        self.assertNotContains(self.client.get(history_url), "2026-10-27T12:34:56")

    def test_external_evidence_picker_preselects_target_beyond_case_choice_limit(self):
        TextEvidence.objects.bulk_create(
            [
                TextEvidence(
                    case=self.case,
                    uploaded_by=self.users["owner"],
                    title=f"Other retained note {index}",
                    body="Synthetic other evidence.",
                    sha256="a" * 64,
                )
                for index in range(501)
            ]
        )
        self.login("owner")
        response = self.client.get(
            self.analysis_url(
                "external_evidence", kind="text", evidence_id=self.note.pk
            ),
            {"operation": "content_events", "q": "Does not match the target"},
        )
        form = response.context["form"]
        self.assertEqual(form["sources"].value(), [f"text:{self.note.pk}"])
        self.assertEqual(len(form.fields["sources"].choices), 1)
        self.assertEqual(
            dict(form.fields["operation"].choices),
            {
                "content_events": "Suggest claims and commitments",
                "text_topics": "Inspect keywords and topics",
            },
        )
        self.assertNotContains(response, "Other retained note")
        self.assertNotContains(response, self.foreign.title)
        self.assertNotContains(response, "Search case evidence")

    @override_settings(PANDECT_AI_GATEWAY=CONFIG)
    def test_external_evidence_requires_case_enabled_current_edit_access_and_csrf(self):
        self.case.external_ai_enabled = False
        self.case.save(update_fields=["external_ai_enabled"])
        url = self.analysis_url(
            "external_evidence", kind="text", evidence_id=self.note.pk
        )
        payload = self.payload(operation="content_events", backend="gateway")
        for role, expected in (("viewer", 403), ("outsider", 404)):
            self.login(role)
            self.assertEqual(self.client.get(url).status_code, expected)
            self.assertEqual(self.client.post(url, payload).status_code, expected)
        self.login("owner")
        response = self.client.post(url, payload)
        self.assertContains(response, "Enable external services")
        self.assertFalse(AnalysisRun.objects.exists())
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.users["owner"])
        self.assertEqual(csrf_client.post(url, payload).status_code, 403)
        self.case.external_ai_enabled = True
        self.case.save(update_fields=["external_ai_enabled"])
        notice = self.client.post(url, payload)
        self.assertContains(notice, "Review the destinations")
        payload["route_token"] = notice.context["form"].route_token
        self.assertEqual(self.client.post(url, payload).status_code, 302)
        self.assertTrue(AnalysisRun.objects.get().external_processing)

    def test_external_evidence_rejects_other_sources_and_local_operations(self):
        other = self.text()
        self.login("owner")
        url = self.analysis_url(
            "external_evidence", kind="text", evidence_id=self.note.pk
        )
        for values in (
            {"sources": [f"text:{other.pk}"]},
            {"sources": [f"text:{self.foreign.pk}"]},
            {"sources": [f"text:{self.note.pk}", f"text:{other.pk}"]},
            {"operation": "entities"},
        ):
            with self.subTest(values=values):
                response = self.client.post(
                    url,
                    self.payload(operation="content_events", external_processing="on")
                    | values,
                )
                self.assertTrue(response.context["form"].errors)
                self.assertContains(response, "Review your selection")
        self.assertFalse(AnalysisRun.objects.exists())

    def test_external_evidence_retained_extraction_and_call_additions_stay_scoped(self):
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic extraction source",
            file=ContentFile(b"Write to extracted@example.test", name="source.txt"),
        )
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(document.pk)}],
        )
        process_run(run.pk)
        result = AnalysisResult.objects.get(run=run)
        self.login("owner")
        url = self.analysis_url(
            "external_evidence", kind="document", evidence_id=document.pk
        )
        derived = f"document:{document.pk}:-:{result.pk}"
        response = self.client.get(url, {"operation": "content_events"})
        self.assertIn(derived, dict(response.context["form"].fields["sources"].choices))
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic call",
            sender=self.person,
            recipient=self.person,
        )
        attachment = CallEvidenceAttachment.objects.create(
            case=self.case,
            phone_call=call,
            uploaded_by=self.users["owner"],
            file=ContentFile(wav_bytes(), name="call.wav"),
        )
        response = self.client.get(
            self.analysis_url(
                "external_evidence", kind="phone-call", evidence_id=call.pk
            ),
            {"operation": "transcription"},
        )
        self.assertEqual(
            response.context["form"]["sources"].value(),
            [f"phone-call:{call.pk}:{attachment.pk}"],
        )
        empty_call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Metadata only",
            sender=self.person,
            recipient=self.person,
        )
        url = self.analysis_url(
            "external_evidence", kind="phone-call", evidence_id=empty_call.pk
        )
        response = self.client.get(url, {"operation": "transcription"})
        self.assertContains(response, "No suitable sources")
        self.assertContains(response, 'type="submit" disabled>Start analysis')
        self.assertNotContains(response, "call.wav")
        response = self.client.post(
            self.analysis_url(
                "process_evidence", kind="phone-call", evidence_id=empty_call.pk
            ),
            {"submission_id": str(uuid4())},
            follow=True,
        )
        batch = CaseAnalysisBatch.objects.get()
        self.assertContains(response, "Evidence analysis")
        self.assertContains(response, "Queued or preparing")
        self.assertEqual(list(response.context["active_batches"]), [batch])
        self.assertEqual(prepare_case_analysis_batch(batch.pk), "complete")
        self.assertFalse(
            batch.runs.filter(
                operation__in=("audio_metadata", "transcription")
            ).exists()
        )

    def test_start_result_download_and_escaped_findings(self):
        self.login("editor")
        response = self.client.post(self.analysis_url("create"), self.payload())
        self.assertEqual(response.status_code, 302)
        run = AnalysisRun.objects.get()
        self.assertEqual(run.status, "queued")
        self.assertEqual(run.requested_by, self.users["editor"])
        self.assertEqual(AnalysisResult.objects.count(), 0)
        process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, "complete", run.error_code)
        response = self.client.get(self.analysis_url("detail", run=run))
        self.assertContains(response, "source@example.test")
        self.assertContains(response, "Analysis run details")
        self.assertNotContains(response, "Coverage and notes")
        self.assertNotContains(
            response, "Names, organizations, and free-form addresses"
        )
        self.assertContains(response, "Selected &lt;script&gt;source&lt;/script&gt;")
        self.assertNotContains(response, "<script>source</script>")
        self.assertContains(response, "Character offsets")
        self.assertContains(
            response,
            reverse(
                "core:evidence:detail",
                kwargs={
                    "case_id": self.case.pk,
                    "kind": "text",
                    "evidence_id": self.note.pk,
                },
            ),
        )
        self.assert_private(response)
        response = self.client.get(self.analysis_url("download", run=run))
        data = json.loads(response.content)
        self.assertEqual(data["case_id"], str(self.case.pk))
        self.assertEqual(data["inputs"][0]["sha256"], self.note.sha256)
        self.assertEqual(data["result"]["items"][0]["text"], "source@example.test")
        self.assertEqual(data["result"]["warnings"], run.result.data["warnings"])
        self.assertIn(
            "Names, organizations, and free-form addresses",
            data["result"]["warnings"][0],
        )
        self.assertEqual(response["Content-Type"], "application/octet-stream")
        self.assertEqual(
            response["Content-Disposition"],
            f'attachment; filename="analysis-{run.pk}.json"',
        )
        self.assert_private(response)
        self.note.refresh_from_db()
        self.assertIn("<script>", self.note.body)

    def test_viewer_cannot_start_cancel_or_retry(self):
        run = self.analysis_run()
        queued = self.analysis_run(complete=False)
        self.login("viewer")
        for name, target, payload in (
            ("create", None, self.payload()),
            ("cancel", queued, {}),
            ("retry", run, {"submission_id": str(uuid4())}),
        ):
            with self.subTest(name=name):
                self.assertEqual(
                    self.client.post(
                        self.analysis_url(name, run=target), payload
                    ).status_code,
                    403,
                )
        self.assertEqual(AnalysisReview.objects.count(), 0)
        self.assertEqual(AnalysisRun.objects.count(), 2)
        response = self.client.get(self.analysis_url("detail", run=run))
        self.assertNotContains(response, "Record review")
        self.assertNotContains(response, "Start another run with these inputs")

    def test_legacy_decisions_are_retained_and_the_review_route_is_gone(self):
        run = self.analysis_run()
        legacy = AnalysisReview.objects.create(
            case=self.case,
            result=run.result,
            reviewed_by=self.users["owner"],
            decision="rejected",
            item_index=0,
            comment="Saved investigator reasoning.",
        )
        self.login("editor")
        detail_url = self.analysis_url("detail", run=run)
        finding = self.client.get(detail_url, {"finding": 1})
        self.assertContains(finding, "source@example.test")
        self.assertNotContains(finding, "Review this finding")
        self.assertNotContains(finding, "Review and history")
        self.assertNotContains(finding, "Rejected")
        self.assertNotContains(finding, legacy.comment)
        self.assertEqual(
            self.client.post(
                detail_url + "review/", {"decision": "accepted"}
            ).status_code,
            404,
        )
        estimate_url = reverse(
            "core:analysis:select_estimate", args=[self.case.pk, run.pk, 0]
        )
        self.assertEqual(
            self.client.post(estimate_url, {"action": "use"}).status_code, 404
        )
        self.assertEqual(run.result.reviews.get().comment, legacy.comment)

    def test_crosscase_run_source_and_relation_parameters_fail_closed(self):
        run = self.analysis_run()
        self.login("outsider")
        for name in ("detail", "download", "cancel", "retry"):
            method = (
                self.client.get if name in {"detail", "download"} else self.client.post
            )
            self.assertEqual(
                method(
                    self.analysis_url(name, run=run, case=self.other_case)
                ).status_code,
                404,
            )
        self.login("owner")
        response = self.client.post(
            self.analysis_url("create"),
            self.payload(sources=[f"text:{self.foreign.pk}"]),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Review your selection")
        self.assertContains(response, 'href="#id_sources_group"')
        self.assertContains(
            response, 'aria-describedby="analysis-source-guidance id_sources_error"'
        )
        self.assertEqual(AnalysisRun.objects.count(), 1)
        foreign_vehicle = Vehicle.objects.create(case=self.other_case, model="Foreign")
        response = self.client.get(
            self.analysis_url("report", name="vehicle-coverage"),
            {"state": "all", "vehicle_id": str(foreign_vehicle.pk)},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Select a valid choice")
        self.assertNotContains(response, foreign_vehicle.model)

    def test_csrf_and_post_only_mutations(self):
        queued = self.analysis_run(complete=False)
        self.login("owner")
        for name in ("cancel", "retry"):
            self.assertEqual(
                self.client.get(self.analysis_url(name, run=queued)).status_code, 405
            )
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.users["owner"])
        self.assertEqual(
            client.post(self.analysis_url("create"), self.payload()).status_code, 403
        )
        client.get(self.analysis_url("create"), {"operation": "entities"})
        data = self.payload() | {
            "csrfmiddlewaretoken": client.cookies["csrftoken"].value
        }
        self.assertEqual(
            client.post(self.analysis_url("create"), data).status_code, 302
        )

    def test_cancel_retry_and_submission_recovery_preserve_history(self):
        self.login("owner")
        data = self.payload()
        self.assertEqual(
            self.client.post(self.analysis_url("create"), data).status_code, 302
        )
        original = AnalysisRun.objects.get()
        self.assertEqual(
            self.client.post(self.analysis_url("create"), data).status_code, 302
        )
        self.assertEqual(AnalysisRun.objects.count(), 1)
        self.assertEqual(
            self.client.post(self.analysis_url("cancel", run=original)).status_code, 302
        )
        original.refresh_from_db()
        self.assertEqual(original.status, "cancelled")
        process_run(original.pk)
        self.assertFalse(AnalysisResult.objects.filter(run=original).exists())
        detail = self.client.get(self.analysis_url("detail", run=original))
        self.assertNotContains(detail, "I approve external processing")
        retry_id = str(uuid4())
        self.assertEqual(
            self.client.post(
                self.analysis_url("retry", run=original), {"submission_id": retry_id}
            ).status_code,
            302,
        )
        retry = AnalysisRun.objects.exclude(pk=original.pk).get()
        self.assertEqual(retry.previous_run, original)
        self.assertEqual(retry.inputs, original.inputs)
        self.assertEqual(
            self.client.post(
                self.analysis_url("retry", run=original), {"submission_id": retry_id}
            ).status_code,
            302,
        )
        self.assertEqual(AnalysisRun.objects.count(), 2)

    @override_settings(PANDECT_AI_GATEWAY=CONFIG)
    def test_external_rerun_requires_current_route_and_recovers_receipt(self):
        original, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "content_events",
            [{"kind": "text", "id": str(self.note.pk)}],
            parameters={"backend": "gateway"},
            **external_grant_kwargs(self.case, "content_events"),
        )
        self.login("owner")
        self.client.post(self.analysis_url("cancel", run=original))
        detail = self.client.get(self.analysis_url("detail", run=original))
        retry_url = self.analysis_url("retry", run=original)
        payload = {
            "submission_id": detail.context["retry_submission_id"],
            "route_token": detail.context["retry_route_token"],
        }
        self.assertContains(detail, 'name="route_token"')
        self.login("editor")
        stale = self.client.post(retry_url, payload, follow=True)
        self.assertContains(stale, "Review the destinations")
        payload["route_token"] = stale.context["retry_route_token"]
        replacement = CONFIG | {"gateway": "replacement-gateway"}
        with self.settings(PANDECT_AI_GATEWAY=replacement):
            self.case.external_ai_enabled = False
            self.case.save(update_fields=["external_ai_enabled"])
            blocked = self.client.post(retry_url, payload, follow=True)
            self.assertContains(blocked, "The service for this run is unavailable.")
            self.assertEqual(AnalysisRun.objects.count(), 1)
            self.case.external_ai_enabled = True
            self.case.save(update_fields=["external_ai_enabled"])
            stale = self.client.post(retry_url, payload, follow=True)
            self.assertContains(stale, "Review the destinations")
            self.assertContains(stale, "replacement-gateway")
            self.assertEqual(AnalysisRun.objects.count(), 1)
            payload["route_token"] = stale.context["retry_route_token"]
            queued = self.client.post(retry_url, payload)
            run = AnalysisRun.objects.get(previous_run=original)
            self.assertEqual(run.requested_by, self.users["editor"])
            self.assertEqual(run.inputs, original.inputs)
            self.assertEqual(
                run.parameters["_execution"]["gateway"], "replacement-gateway"
            )
            self.assertTrue(run.external_processing)
        self.assertEqual(self.client.post(retry_url, payload).url, queued.url)
        self.assertEqual(AnalysisRun.objects.count(), 2)

    @override_settings(
        PANDECT_GEOCODER_NAME="Synthetic geocoder",
        PANDECT_GEOCODER_VERSION="1",
        PANDECT_GEOCODER_ATTRIBUTION="Synthetic reference data",
    )
    def test_local_geographic_rerun_keeps_the_original_processing_location(self):
        location = LocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic location",
            address="Synthetic Example Street",
        )
        with self.settings(
            PANDECT_GEOCODER_LOCAL=True, PANDECT_GEOCODER_URL="http://internal.test"
        ):
            original, _ = start_run(
                self.users["owner"],
                self.case.pk,
                "geocode_locations",
                [{"kind": "location", "id": str(location.pk)}],
            )
            self.login("owner")
            self.client.post(self.analysis_url("cancel", run=original))
            response = self.client.get(self.analysis_url("detail", run=original))
            payload = {"submission_id": response.context["retry_submission_id"]}

        with self.settings(
            PANDECT_GEOCODER_LOCAL=False,
            PANDECT_GEOCODER_URL="https://geocoder.example.test/internal-path",
        ):
            external_grant_kwargs(self.case, "geocode_locations")
            response = self.client.post(
                self.analysis_url("retry", run=original),
                payload,
                follow=True,
            )
            self.assertContains(response, "The service for this run is unavailable.")
            self.assertNotContains(response, "geocoder.example.test")
            self.assertEqual(AnalysisRun.objects.count(), 1)

    def test_revocation_and_downgrade_before_publication_blocks_result(self):
        self.login("editor")
        response = self.client.post(self.analysis_url("create"), self.payload())
        self.assertEqual(response.status_code, 302)
        run = AnalysisRun.objects.get()
        CaseMembership.objects.filter(case=self.case, user=self.users["editor"]).update(
            role="viewer"
        )
        process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.error_code, "access_removed")
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())

    def test_stale_source_withholds_result_and_download(self):
        run = self.analysis_run()
        TextEvidence.objects.filter(pk=self.note.pk).update(
            body="Changed via trusted maintenance"
        )
        self.login("owner")
        response = self.client.get(self.analysis_url("detail", run=run))
        self.assertContains(response, "result is withheld")
        self.assertNotContains(response, "source@example.test")
        self.assertEqual(
            self.client.get(self.analysis_url("download", run=run)).status_code, 404
        )

    def test_report_filters_unknown_durations_archive_and_empty_state(self):
        stamp = datetime(2026, 10, 27, 12, tzinfo=UTC)
        for title, duration, archived in (
            ("Unknown duration", None, False),
            ("Real zero duration", timedelta(), False),
            ("Archived duration", timedelta(seconds=90), True),
        ):
            PhoneCallEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                title=title,
                sender=self.person,
                recipient=self.person,
                occurred_at=stamp,
                duration=duration,
                is_archived=archived,
                archive_changed_at=stamp if archived else None,
                archive_changed_by=self.users["owner"] if archived else None,
            )
        self.login("viewer")
        url = self.analysis_url("report", name="calls")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Unknown duration")
        self.assertContains(response, "Real zero duration")
        self.assertNotContains(response, "Archived duration")
        response = self.client.get(url, {"state": "archived"})
        self.assertNotContains(response, "Archived duration")
        self.assertContains(response, "Real zero duration")
        self.assertNotContains(response, 'name="state"')
        response = self.client.get(url, {"state": "all", "start": "2026-10-28T00:00"})
        self.assertContains(response, "No records in this selection")
        response = self.client.get(
            url,
            {"state": "all", "start": "2026-10-29T00:00", "end": "2026-10-28T00:00"},
        )
        self.assertContains(response, "The end must follow the start")
        self.assertEqual(
            self.client.get(self.analysis_url("report", name="unknown")).status_code,
            404,
        )

    def test_standalone_and_call_recordings_have_private_scoped_inline_access(self):
        recording = AudioEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Standalone recording",
            file=ContentFile(wav_bytes(), name="recording.wav"),
        )
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Retained call",
            sender=self.person,
            recipient=self.person,
        )
        addition = CallEvidenceAttachment.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            phone_call=call,
            file=ContentFile(wav_bytes(), name="call.wav"),
        )
        for choice in (
            {"kind": "audio", "id": str(recording.pk)},
            {
                "kind": "phone-call",
                "id": str(call.pk),
                "attachment_id": str(addition.pk),
            },
        ):
            with self.subTest(choice=choice):
                run, _ = start_run(
                    self.users["owner"], self.case.pk, "audio_metadata", [choice]
                )
                source_id = run.inputs[0]["id"]
                url = self.analysis_url("audio", run=run, source_id=source_id)
                self.login("viewer")
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Content-Type"], "audio/wav")
                self.assert_private(response)
                self.assertEqual(response.getvalue(), wav_bytes())
                self.login("outsider")
                self.assertEqual(self.client.get(url).status_code, 404)
                self.login("owner")
                self.assertEqual(
                    self.client.get(
                        self.analysis_url("audio", run=run, source_id=uuid4())
                    ).status_code,
                    404,
                )
        choices = source_choices(self.case, "audio_metadata")
        self.assertTrue(
            any(value.endswith(str(addition.pk)) for value, label in choices)
        )
        self.client.post(self.url("archive", call, kind="phone-call"))
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_retained_import_context_remains_private_and_escaped(self):
        account = "Account <unsafe>"
        html = (
            '<div class="message" data-message-id="native-1" '
            'data-thread-id="native-thread"><span class="timestamp">'
            '2026-10-27T12:00:00Z</span><span class="sender">'
            'Account &lt;unsafe&gt;</span><span class="bubble">'
            "A proposed meeting.</span></div>"
        )
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Retained message export",
            file=ContentFile(html.encode(), name="export.html"),
        )
        other = Person.objects.create(case=self.case, first_name="Explicit recipient")
        message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Previously imported message",
            body="A proposed meeting.",
            sender=self.person,
            recipient=other,
        )
        CommunicationContext.objects.create(
            case=self.case,
            message=message,
            source_document=document,
            source_sha256=document.sha256,
            source_row=1,
            source_start=0,
            source_end=len(html),
            parser_version="imessage-html-v3",
            timezone="UTC",
            raw_sender=account,
            native_message_id="native-1",
            native_thread_id="native-thread",
        )
        self.login("viewer")
        url = reverse(
            "core:evidence:detail",
            kwargs={
                "case_id": self.case.pk,
                "kind": "text-message",
                "evidence_id": message.pk,
            },
        )
        response = self.client.get(url)
        self.assertContains(response, "Imported source context")
        self.assertContains(response, "native-1")
        self.assertContains(response, "native-thread")
        self.assertContains(response, "Account &lt;unsafe&gt;")
        self.assertNotContains(response, "Account <unsafe>")
        self.assertContains(response, "Retained message export")
        self.assert_private(response)
        self.login("outsider")
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_navigation_and_queued_progress_remain_available_without_ai(self):
        run = self.analysis_run(complete=False)
        self.login("owner")
        response = self.client.get(
            reverse("core:evidence:list", kwargs={"case_id": self.case.pk})
        )
        self.assertContains(response, self.analysis_url("index"))
        response = self.client.get(self.analysis_url("detail", run=run))
        self.assertContains(response, "Queued")
        self.assertContains(response, "Refresh status")
        self.assertContains(response, "Cancel processing")
        self.assertNotContains(response, "Download results")
