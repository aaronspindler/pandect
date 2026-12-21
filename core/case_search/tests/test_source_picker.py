"""Only the retained version that supplied a hit can inherit its excerpt."""

from unittest.mock import patch
from uuid import uuid4

from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse

from core.analysis.address_estimates import set_address_estimate
from core.analysis.catalogue import finding_queryset, project_result
from core.analysis.source_selection import snapshot_sources
from core.case_search import discovery, exact, hosted, indexing, material
from core.case_search.tests.fixtures import CONFIG, indexed
from core.evidence.retention import set_evidence_archive
from core.evidence_chat.corpus import cite, read_saved_window, read_window
from core.models import (
    AnalysisResult,
    AnalysisRun,
    ExtractedPassage,
    HostedSearchItem,
    HostedSearchSource,
)
from core.tests.testing import EvidenceViewTestMixin
from geo.models import LocationEvidence
from phone.models import CallEvidenceAttachment, PhoneCallEvidence
from ui.navigation import call_attachment_url


@override_settings(PANDECT_CLOUDFLARE_SEARCH=CONFIG)
class SourceSearchTests(EvidenceViewTestMixin, TestCase):
    def test_parent_shows_the_best_cited_match_without_relabelling_other_versions(self):
        local = discovery.Discovery()
        related = discovery.Discovery()
        key = ("text", str(uuid4()))
        token = ":".join(key)
        finding = {"origin": "Unreviewed AI hypothesis", "excerpt": "Unconfirmed cause"}
        parent = {"origin": "Original", "excerpt": "Open question"}
        related.excerpts[key] = finding
        related.source_hits[key][token] = parent
        self.assertEqual(
            local.choice_match(token, related),
            ("Originals cited by matching material", finding),
        )
        self.assertEqual(
            local.choice_match(token + ":-:" + str(uuid4()), related),
            ("Other sources on matching records", None),
        )
        local.source_hits[key][token] = parent
        self.assertEqual(local.choice_match(token, related), ("Exact matches", parent))

    def setUp(self):
        super().setUp()
        self.case.external_ai_enabled = True
        self.case.save(update_fields=["external_ai_enabled"])
        self.login("editor")
        self.actor = self.users["editor"]
        self.url = reverse("core:analysis:create", args=(self.case.pk,))

    def call(self):
        return PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.actor,
            title="Dispatcher handoff",
            sender=self.person,
            recipient=self.person,
        )

    def source(self, query, operation="entities", *, local=False):
        page = self.client.post(
            self.url,
            {
                "operation": operation,
                "q": query,
                "browse_sources": "search",
                "local_only": "1" if local else "",
            },
        )
        self.assertEqual(page.status_code, 200)
        return page

    def choices(self, page):
        return {
            str(option.data["value"]): (option.data["group"], option.data["match"])
            for option, _, _ in page.context["source_options"]
        }

    @patch.object(exact, "SCAN_WINDOWS", 1)
    def test_attachment_scan_limit_discards_partial_original_and_transcript_hits(self):
        call = self.call()
        CallEvidenceAttachment.objects.create(
            case=self.case,
            phone_call=call,
            uploaded_by=self.actor,
            transcript="Dispatcher instructions",
        )
        matches = discovery.discover(self.case, self.actor, "Dispatcher")
        self.assertIn("The local search did not finish", matches.notice)
        self.assertFalse(matches.evidence)
        self.assertFalse(matches.source_hits)
        self.assertFalse(matches.excerpts)
        self.assertFalse(matches.deferred)

    @patch("core.case_search.hosted.hits", return_value=[])
    def test_supplied_transcripts_never_share_a_match_or_inspect_link(self, lookup):
        call = self.call()
        airport, train = [
            CallEvidenceAttachment.objects.create(
                case=self.case, phone_call=call, uploaded_by=self.actor, transcript=text
            )
            for text in ("Airport pickup", "Train pickup")
        ]
        prefix = f"phone-call:{call.pk}"
        first, second = f"{prefix}:{airport.pk}", f"{prefix}:{train.pk}"
        local = self.source("airport", local=True)
        lookup.assert_not_called()
        options = self.choices(local)
        self.assertEqual(list(options), [first])
        self.assertEqual(options[first][0], "Exact matches")
        self.assertIn("Airport pickup", options[first][1]["excerpt"])
        self.assertContains(local, "<mark>Airport</mark> pickup")
        self.assertEqual(
            options[first][1]["url"],
            call_attachment_url(self.case.pk, "phone-call", call.pk, airport.pk),
        )
        both = self.choices(self.source("pickup", local=True))
        self.assertEqual(set(both), {first, second})
        self.assertIn("Train pickup", both[second][1]["excerpt"])
        self.assertEqual(
            both[second][1]["url"],
            call_attachment_url(self.case.pk, "phone-call", call.pk, train.pk),
        )
        context = self.choices(self.source("handoff", local=True))
        self.assertEqual(context[prefix][0], "Exact matches")
        self.assertEqual(context[first], ("Other sources on matching records", None))
        self.assertEqual(context[second], context[first])

        lookup.return_value = list(exact.iter_hits(self.case, self.actor, "Airport"))
        overlap = self.source("handoff")
        mixed = self.choices(overlap)
        self.assertEqual(mixed[first][0], "Related sources")
        self.assertEqual(mixed[first][1]["url"], options[first][1]["url"])
        self.assertEqual(mixed[second], context[second])
        self.assertNotContains(overlap, "No additional eligible related sources")
        lookup.assert_called_once()
        lookup.reset_mock()

        page = self.source("flight")
        related = self.choices(page)
        self.assertEqual(list(related), [first])
        self.assertEqual(related[first][0], "Related sources")
        self.assertEqual(related[first][1]["url"], options[first][1]["url"])
        # Saving a related selection reopens this exact addition locally.
        payload = {"operation": "entities", "q": "flight", "sources": [first]}
        saved = self.client.post(self.url, payload | {"submission_id": uuid4()})
        self.assertEqual(saved.status_code, 302)
        run = AnalysisRun.objects.get(case=self.case, operation="entities")
        self.assertEqual([s["attachment_id"] for s in run.inputs], [str(airport.pk)])
        set_evidence_archive(
            self.actor, self.case.pk, "phone-call", call.pk, archived=True
        )
        unavailable = self.client.post(self.url, payload | {"submission_id": uuid4()})
        self.assertIn("sources", unavailable.context["form"].errors)
        self.assertEqual(
            AnalysisRun.objects.filter(case=self.case, operation="entities").count(), 1
        )
        lookup.assert_called_once()

    def retained_result(self, choice, operation, words):
        inputs = snapshot_sources(self.case, [choice])
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.actor,
            operation=operation,
            method_version="1",
            status="complete",
            inputs=inputs,
        )
        items = [
            {
                "label": "Candidate address estimate"
                if operation == "geocode_locations"
                else "Transcribed speech",
                "text": word,
                "source_ids": [inputs[0]["id"]],
                "anchors": [{"source_id": inputs[0]["id"]}],
                "values": {
                    "latitude": "43.6501",
                    "longitude": "-79.38",
                    "address": word,
                    "Lookup source": "Synthetic register",
                    "Reference version": "Dataset 1",
                    "Attribution": "Synthetic attribution",
                    "licence": "Synthetic licence",
                    "granularity": "street",
                    "Review": "Unresolved",
                    "Lookup query": "Private query",
                    "raw": {"diagnostics": "Private response"},
                    "endpoint": "https://private.invalid?token=hidden",
                }
                if operation == "geocode_locations"
                else {},
            }
            for word in words
        ]
        return AnalysisResult.objects.create(
            case=self.case, run=run, data={"items": items}
        )

    @patch("core.case_search.hosted.hits", return_value=[])
    def test_extracted_transcriptions_keep_attachment_result_and_item_link(
        self, lookup
    ):
        call = self.call()
        audio = CallEvidenceAttachment.objects.create(
            case=self.case,
            phone_call=call,
            uploaded_by=self.actor,
            file=ContentFile(b"Synthetic recording", name="call.wav"),
        )
        choice = {
            "kind": "phone-call",
            "id": str(call.pk),
            "attachment_id": str(audio.pk),
        }
        versions = []
        for words in (("Morning", "Airport terminal"), ("Bus station",)):
            result = self.retained_result(choice, "transcription", words)
            versions.append(f"phone-call:{call.pk}:{audio.pk}:{result.pk}")
            for index, word in enumerate(words):
                ExtractedPassage.objects.create(
                    case=self.case,
                    result=result,
                    kind="phone-call",
                    evidence_id=call.pk,
                    evidence_sha256=call.sha256,
                    attachment_id=audio.pk,
                    item_index=index,
                    text=word,
                )
        (hit,) = exact.iter_hits(self.case, self.actor, "Airport")
        found, _, _ = hit
        self.assertNotIn("attachment_id", found.locator)
        self.assertNotIn("item_index", found.locator)
        self.assertEqual(
            read_window(self.case, found.locator)["text"], "Airport terminal"
        )
        lookup.return_value = [hit]
        for term, group in (
            ("airport", "Exact matches"),
            ("flight", "Related sources"),
        ):
            options = self.choices(self.source(term))
            self.assertEqual(list(options), versions[:1])
            self.assertEqual(options[versions[0]][0], group)
            self.assertEqual(options[versions[0]][1]["url"], found.url)
        saved = self.client.post(
            self.url,
            {
                "operation": "entities",
                "submission_id": uuid4(),
                "sources": versions[:1],
                "q": "flight",
            },
        )
        self.assertEqual(saved.status_code, 302)
        (selected,) = AnalysisRun.objects.get(
            case=self.case, operation="entities"
        ).inputs
        self.assertEqual(selected["attachment_id"], str(audio.pk))
        self.assertEqual(selected["result_id"], versions[0].split(":")[3])
        self.assertEqual(lookup.call_count, 2)

    @patch("core.case_search.hosted.hits", return_value=[])
    def test_reviewed_candidates_match_only_their_own_item_and_recheck_approval(
        self, lookup
    ):
        place = LocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.actor,
            title="Pickup",
            address="Example street",
        )
        result = self.retained_result(
            {"kind": "location", "id": str(place.pk)},
            "geocode_locations",
            ("Airport entrance", "Railway platform"),
        )
        project_result(result)
        for index in (0, 1):
            set_address_estimate(
                self.actor, self.case.pk, result.run_id, index, use=True
            )
        token = f"location:{place.pk}:-:{result.pk}:0"
        lookup.return_value = list(exact.iter_hits(self.case, self.actor, "Airport"))
        for term, group in (
            ("airport", "Exact matches"),
            ("flight", "Related sources"),
        ):
            options = self.choices(self.source(term, "location_quality"))
            self.assertEqual(list(options), [token])
            self.assertEqual(options[token][0], group)
            self.assertIn("Airport", options[token][1]["excerpt"])
        set_address_estimate(self.actor, self.case.pk, result.run_id, 0, use=False)
        response = self.client.post(
            self.url,
            {
                "operation": "location_quality",
                "submission_id": uuid4(),
                "q": "flight",
                "sources": [token],
            },
        )
        self.assertIn("sources", response.context["form"].errors)
        self.assertFalse(
            AnalysisRun.objects.filter(operation="location_quality").exists()
        )
        self.assertEqual(lookup.call_count, 2)

    def test_estimates_use_current_review_without_replacing_the_cited_text(self):
        place = LocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.actor,
            title="Pickup",
            address="Example street",
        )
        with indexed(self.case, []) as publish:
            result = self.retained_result(
                {"kind": "location", "id": str(place.pk)},
                "geocode_locations",
                ("Airport entrance",),
            )
            project_result(result)
            indexing.result_published(result)
            finding = result.findings.get()
            self.assertFalse(finding_queryset(self.case, {}).exists())
            source = HostedSearchSource.objects.get(
                surface="finding", index__case_key=self.case.pk, source_key=finding.pk
            )
            self.assertTrue(source.dirty)
            publish([("finding", "", finding.pk)])
            item = HostedSearchItem.objects.get(source=source)
            _, content, _ = material.current_upload(self.case, item)
            self.assertIn("Synthetic register", content)
            self.assertIn("Synthetic attribution · Synthetic licence", content)
            self.assertIn("43.6501", content)
            for excluded in ("Private", "token", "Unresolved", "private.invalid"):
                self.assertNotIn(excluded, content)
            local = exact.search(self.case, self.actor, "Airport")
            self.assertEqual((local.occurrences, local.records), (1, 1))
            ((original, offset, quote),) = local.hits
            self.assertIn("Accuracy unknown", exact.origin_label(original.locator))
            self.assertIn("Not selected", original.locator["label"])
            # Selection is resolved locally on each read. It does not require
            # a new upload of the candidate or change the quote offsets.
            set_address_estimate(self.actor, self.case.pk, result.run_id, 0, use=True)
            ((accepted, _, _),) = hosted.hits(self.case, self.actor, "Airport")
            self.assertIn("Selected for spatial analysis", accepted.locator["label"])
            self.assertEqual(accepted.locator["version"], original.locator["version"])
            self.assertIsNone(read_window(self.case, original.locator))
            saved = cite(
                self.case, original.locator, offset, quote, read=read_saved_window
            )
            self.assertEqual((saved["url"], saved["quote"]), (original.url, "Airport"))
            self.assertIn("Selection changed", saved["label"])
            self.assertIsNone(
                cite(
                    self.other_case,
                    original.locator,
                    offset,
                    quote,
                    read=read_saved_window,
                )
            )
            set_address_estimate(self.actor, self.case.pk, result.run_id, 0, use=False)
            current = read_saved_window(self.case, accepted.locator, 0, 1600)
            self.assertIn("Not selected", current["label"])
            self.assertIn("Selection changed", current["label"])
            self.assertEqual(current["text"], content)
            set_evidence_archive(
                self.actor, self.case.pk, "location", place.pk, archived=True
            )
            self.assertEqual(exact.search(self.case, self.actor, "Airport").records, 0)
            self.assertEqual(hosted.hits(self.case, self.actor, "Airport"), [])
            self.assertIsNone(read_saved_window(self.case, original.locator, 0, 1600))
            set_evidence_archive(
                self.actor, self.case.pk, "location", place.pk, archived=False
            )
            self.assertEqual(exact.search(self.case, self.actor, "Airport").records, 1)
            self.assertEqual(
                read_saved_window(self.case, original.locator, 0, 1600)["url"],
                original.url,
            )

    @patch("core.case_search.hosted.hits", return_value=[])
    def test_sighting_restore_and_picker_gets_never_replay_related_search(self, lookup):
        anchor = reverse("core:analysis:sighting_create", args=(self.case.pk,))
        entry = {"q": "pickup", "find": "1"}
        self.client.get(anchor, entry)
        lookup.assert_called_once()
        lookup.reset_mock()
        self.client.get(anchor, entry | {"page": "2"})
        self.client.get(anchor, entry, headers={"X-Pandect-Restore": "1"})
        self.client.head(anchor, entry)
        self.client.get(
            self.url, entry | {"operation": "entities", "browse_sources": "search"}
        )
        self.client.get(
            self.url,
            entry
            | {
                "operation": "journey_claims",
                "browse": "claim-search",
                "claim_query": "pickup",
            },
        )
        self.client.get(
            reverse("core:evidence:packet", args=(self.case.pk,)),
            entry | {"action": "filter"},
        )
        lookup.assert_not_called()
