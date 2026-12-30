"""Graph filters must agree with the exact passage and its retained review."""

from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from core.analysis.catalogue import project_result
from core.analysis.graph import FINDINGS_PER_PAGE
from core.analysis.source_resolution import resolve_snapshots
from core.analysis.source_selection import snapshot_source_references
from core.models import (
    AnalysisResult,
    AnalysisReview,
    AnalysisRun,
    NarrativeRelationship,
)
from core.relationships import publish_relationships
from core.tests.testing import EvidenceViewTestMixin
from people.models import Person
from phone.models import TextMessageEvidence
from text.analysis.relationships import extract_relationships
from text.analysis.written_communication import assign_writing
from text.models import TextEvidence


def publish(case, inputs, operation, items, **parameters):
    run = AnalysisRun.objects.create(
        case=case,
        requested_by=case.owner,
        status="complete",
        method_version="1",
        parameters=parameters,
        inputs=inputs,
        operation=operation,
    )
    result = AnalysisResult.objects.create(case=case, run=run, data={"items": items})
    project_result(result)
    return result


def relationship(
    case,
    record,
    quote,
    subject="Morgan",
    target="Robin",
    predicate="met",
    qualification="denied",
    *,
    kind="text",
    **parameters,
):
    inputs = snapshot_source_references(case, [{"kind": kind, "id": record.pk}])
    (source,) = resolve_snapshots(inputs, case)
    candidate = {
        "source_id": source.id,
        "start": source.text.index(quote),
        "quote": quote,
        "subject": subject,
        "object": target,
        "predicate": predicate,
        "qualification": qualification,
    }
    data = extract_relationships(
        [source], {}, infer=Mock(return_value={"relationships": [candidate]})
    )
    result = publish(
        case, inputs, "narrative_relationships", data["items"], **parameters
    )
    publish_relationships(result, [source])
    return result.findings.get()


@override_settings(PANDECT_AIRGAP=True)
class GraphLeadTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.graph = reverse("core:analysis:graph", args=[self.case.pk])
        self.listing = reverse("core:analysis:relationships", args=[self.case.pk])
        self.login("viewer")
        self.quote = "Morgan denied meeting Robin"
        self.record = self.note(self.quote)
        self.finding = relationship(self.case, self.record, self.quote)
        self.edge = NarrativeRelationship.objects.get()
        self.review = reverse(
            "core:analysis:relationship_review", args=[self.case.pk, self.edge.pk]
        )

    def note(self, passage):
        return TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Interview",
            body=f"Before. {passage}. After.",
        )

    def decide(self, decision, edge=None):
        edge = edge or self.edge
        previous = AnalysisReview.objects.filter(
            result=edge.result, item_index=edge.item_index
        ).first()
        response = self.client.post(
            reverse("core:analysis:relationship_review", args=[self.case.pk, edge.pk]),
            {"decision": decision, "review_id": str(previous.pk) if previous else ""},
            follow=True,
        )
        self.assertContains(
            response, f"{edge.qualification.title()} · {decision.title()}"
        )
        return response

    def citations(self, **params):
        response = self.client.get(self.graph, params)
        self.assertEqual(response.status_code, 200)
        return [edge for group in response.context["groups"] for edge in group["edges"]]

    def assert_visible(self, **params):
        (edge,) = self.citations(**params)
        response = self.client.get(edge["url"])
        self.assertContains(response, self.quote)
        self.assertContains(response, "AI suggestion")
        self.assertContains(response, "Denied")
        source = self.client.get(response.context["reader"]["source_url"])
        self.assertContains(source, 'id="cited-passage"')
        self.assertEqual(
            source.context["passage"],
            f"{self.edge.start}-{self.edge.start + len(self.quote)}",
        )
        return response

    def test_one_visibility_rule_for_status_replay_reader_and_unlinked_groups(self):
        person = Person.objects.create(case=self.case, first_name="Morgan")
        initial = self.client.get(self.graph)
        self.assertContains(initial, "Show suggested leads")
        self.assertNotContains(initial, self.quote)
        self.assertEqual(self.citations(), [])
        self.assertEqual(self.citations(leads="true"), [])
        with patch("core.analysis.gateway.GatewayClient.request") as remote:
            shown = self.assert_visible(leads=1)
            remote.assert_not_called()
        self.assertContains(shown, "Awaiting review")
        self.assertNotContains(
            shown, reverse("people:detail", args=[self.case.pk, person.pk])
        )
        for view in ("groups", "list"):
            for enabled, count in ((0, 0), (1, 1)):
                response = self.client.get(
                    self.graph, {"view": view, "section": "unlinked", "leads": enabled}
                )
                self.assertEqual(response.context["cited_count"], count)
                self.assertEqual(
                    [row.key for row in response.context["groups"]],
                    [] if enabled else ["text"],
                )
        self.login("editor")
        self.decide("unresolved")
        self.assertEqual(self.citations(), [])
        self.assertContains(self.assert_visible(leads=1), "Unresolved")
        self.decide("accepted")
        (first,) = self.citations()
        self.assertContains(self.assert_visible(), "Accepted")
        replay = relationship(self.case, self.record, self.quote)
        self.assertEqual(NarrativeRelationship.objects.count(), 1)
        self.assertContains(self.assert_visible(), "Accepted")
        self.assertEqual(
            parse_qs(urlsplit(self.citations()[0]["url"]).query)["finding"],
            [str(replay.pk)],
        )
        self.assertEqual(self.client.get(first["url"]).status_code, 404)
        relationship(self.case, self.record, self.quote, extra_input=True)
        self.assertEqual(len(self.citations(leads=1)), 1)
        self.decide("rejected")
        relationship(self.case, self.record, self.quote)
        for enabled in (0, 1):
            self.assertEqual(self.citations(leads=enabled), [])
            summary = self.client.get(
                self.graph, {"view": "list", "section": "unlinked", "leads": enabled}
            )
            self.assertEqual(summary.context["cited_count"], 0)
            self.assertEqual(summary.context["groups"][0].total, 1)

    def test_held_lead_on_another_page_cannot_create_a_shared_original_when_hidden(
        self,
    ):
        notes = [self.record] + [
            self.note(f"Note {i}") for i in range(FINDINGS_PER_PAGE - 1)
        ]
        inputs = snapshot_source_references(
            self.case, [{"kind": "text", "id": note.pk} for note in notes]
        )
        result = publish(
            self.case,
            inputs,
            "entities",
            [
                {"label": f"Reference {i}", "source_ids": [s["id"]]}
                for i, s in enumerate(inputs)
            ],
        )
        observed = list(result.findings.order_by("item_index"))
        query = {
            "view": "shared",
            "compare": 1,
            "chosen": [row.pk for row in observed[:2]],
        }
        hidden = self.client.get(self.graph, query)
        self.assertEqual((hidden.context["shared"], hidden.context["total"]), (0, 2))
        self.assertEqual(len(self.citations()), FINDINGS_PER_PAGE)
        page = self.client.get(
            self.graph,
            {"view": "shared", "leads": 1, "page": 2, "chosen": query["chosen"]},
        )
        self.assertContains(page, self.quote)
        self.assertContains(page, "Denied")
        self.assertEqual(page.context["other_pages"], sorted(query["chosen"]))
        query["chosen"].append(self.finding.pk)
        self.assertEqual(self.client.get(self.graph, query).status_code, 404)
        query["leads"] = 1
        response = self.client.get(self.graph, query)
        self.assertEqual(
            (response.context["shared"], response.context["total"]), (1, 2)
        )
        self.assertContains(response, "Denied")
        lead = next(
            e
            for e in response.context["groups"][0]["edges"]
            if e["finding"].pk == self.finding.pk
        )
        reader = self.client.get(lead["url"])
        self.assertContains(reader, self.quote)
        back = self.client.get(reader.context["shared_return"])
        self.assertEqual(back.context["shared"], 1)
        self.login("owner")
        self.decide("rejected")
        self.assertEqual(self.client.get(lead["url"]).status_code, 404)
        self.assertEqual(self.client.get(self.graph, query).status_code, 404)
        self.assertEqual(len(self.citations(leads=1)), FINDINGS_PER_PAGE)

    def test_current_authority_and_passage_are_rechecked(self):
        (edge,) = self.citations(leads=1)
        self.assertEqual(
            self.client.post(self.review, {"decision": "accepted"}).status_code, 403
        )
        self.assertFalse(AnalysisReview.objects.exists())
        self.record.title = "Corrected title"
        self.record.save(update_fields=["title"])
        self.assertEqual(self.citations(leads=1), [])
        self.assertEqual(self.client.get(edge["url"]).status_code, 404)
        self.assertContains(
            self.client.get(self.listing), "Original passage unavailable"
        )
        self.login("owner")
        self.assertEqual(
            self.client.post(self.review, {"decision": "accepted"}).status_code, 404
        )
        relationship(self.case, self.record, self.quote)
        self.assert_visible(leads=1)
        self.login("viewer")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        for url in (self.graph, edge["url"], self.listing):
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_distinct_copies_and_fresh_runs_do_not_inherit_a_different_review(self):
        self.login("editor")
        self.decide("accepted")
        copy = self.note(self.quote)
        relationship(self.case, copy, self.quote)
        self.assertEqual(len(self.citations()), 1)
        self.assertEqual(len(self.citations(leads=1)), 2)
        publish(
            self.case, self.finding.result.run.inputs, "narrative_relationships", []
        )
        self.assertEqual(self.citations(), [])
        self.assertEqual(len(self.citations(leads=1)), 1)

    def test_group_and_list_link_to_the_same_qualified_message(self):
        message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Message from a witness",
            body=self.quote,
            sender=self.person,
            recipient=self.person,
            occurred_at=timezone.now(),
        )
        relationship(self.case, message, self.quote, kind="text-message")
        for view in ("groups", "list"):
            params = {"view": view, "section": "conversations"}
            (hidden,) = self.client.get(self.graph, params).context["groups"]
            self.assertEqual((hidden.total, hidden.cited), (1, 0))
            params.update(leads=1, group=hidden.key)
            (day,) = self.client.get(self.graph, params).context["days"]
            self.assertEqual(day["cited"], 1)
            records = self.client.get(self.graph, params | {"day": day["key"]})
            self.assertContains(records, "AI suggestion · Denied · Awaiting review")
            (record,) = records.context["records"]
            self.assertIn("leads=1", record["origin"])
            self.assertIn("leads=1", record["citation"])
            reader = self.client.get(record["citation"])
            self.assertContains(reader, self.quote)
            source = self.client.get(reader.context["reader"]["source_url"])
            self.assertEqual(source.context["passage"], f"0-{len(self.quote)}")

    def test_names_require_separate_case_attribution(self):
        names = [
            Person.objects.create(case=self.case, first_name=name)
            for name in ("Morgan", "Robin")
        ]

        def counts(leads):
            page = self.client.get(
                self.graph, {"view": "list", "section": "people", "leads": leads}
            )
            rows = {row.key: (row.total, row.cited) for row in page.context["groups"]}
            return [rows[str(person.pk)] for person in names]

        self.assertEqual(counts(1), [(0, 0), (0, 0)])
        assign_writing(
            self.case.owner,
            self.case.pk,
            kind="text",
            source_id=self.record.pk,
            person_id=names[0].pk,
            start=self.edge.start,
            end=self.edge.start + len("Morgan"),
            source_version=self.record.sha256,
        )
        self.assertEqual(counts(0), [(1, 0), (0, 0)])
        self.assertEqual(counts(1), [(1, 1), (0, 0)])
        self.login("owner")
        self.decide("accepted")
        self.assertEqual(counts(0), [(1, 1), (0, 0)])
        self.decide("rejected")
        self.assertEqual(counts(1), [(1, 0), (0, 0)])

    def test_review_target_and_reader_are_case_bound(self):
        self.assertContains(self.assert_visible(leads=1), "View relationship")
        other = TextEvidence.objects.create(
            case=self.other_case,
            uploaded_by=self.other_case.owner,
            title="Other case",
            body=self.quote,
        )
        relationship(self.other_case, other, self.quote)
        foreign = NarrativeRelationship.objects.get(case=self.other_case)
        for key in (foreign.pk, "bad-id"):
            self.assertEqual(
                self.client.get(self.listing, {"lead": key}).status_code, 404
            )
        self.login("owner")
        foreign_url = reverse(
            "core:analysis:relationship_review", args=[self.case.pk, foreign.pk]
        )
        self.assertEqual(
            self.client.post(foreign_url, {"decision": "accepted"}).status_code, 404
        )
        self.assertFalse(AnalysisReview.objects.exists())
        selected = self.assert_visible(leads=1)
        self.assertContains(selected, "Review relationship")
        focus = self.client.get(selected.context["reader"]["relationship_url"])
        self.assertContains(focus, self.quote)
        self.assertNotContains(focus, "Back to graph")
        self.login("outsider")
        self.assertEqual(
            self.client.get(selected.context["reader"]["relationship_url"]).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(selected.context["reader"]["source_url"]).status_code, 404
        )

    def test_disagreement_between_projection_and_reviewed_passage_never_contributes(
        self,
    ):
        self.login("owner")
        self.decide("accepted")
        (link,) = self.citations()
        for field, wrong in [
            ("evidence_id", self.note(self.quote).pk),
            ("start", 0),
            ("subject", "Robin"),
            ("qualification", "reported"),
            ("quote", "Morgan met Robin"),
            ("locator", self.edge.locator | {"version": "other"}),
        ]:
            with self.subTest(field=field):
                edge = NarrativeRelationship.objects.filter(pk=self.edge.pk)
                edge.update(**{field: wrong})
                self.assertEqual(self.citations(), [])
                self.assertEqual(self.client.get(link["url"]).status_code, 404)
                groups = self.client.get(
                    self.graph, {"view": "groups", "section": "unlinked", "leads": 1}
                )
                self.assertEqual(groups.context["cited_count"], 0)
                edge.update(**{field: getattr(self.edge, field)})
        self.assert_visible()
        TextEvidence.objects.filter(pk=self.record.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.case.owner,
        )
        self.assertEqual(self.citations(leads=1), [])
        self.assertContains(
            self.client.get(self.listing), "Original passage unavailable"
        )

    def test_direction_and_attribution_survive_review_and_replay(self):
        # RE3D relations.json has separate source and target spans.
        # The stub supplies a broad predicate, never an observed payment.
        self.login("owner")
        self.decide("rejected")
        samples = [
            ("A paid B", (0, 1), (7, 8), "A", "B", "reported", None),
            ("A was paid by B", (14, 15), (0, 1), "B", "A", "reported", None),
            ("A denied paying B", (0, 1), (16, 17), "A", "B", "denied", "A"),
            ("C said A paid B", (7, 8), (14, 15), "A", "B", "hearsay", "C"),
        ]
        for (
            quote,
            subject_span,
            object_span,
            actor,
            target,
            qualification,
            speaker,
        ) in samples:
            with self.subTest(quote=quote):
                note = self.note(quote)
                args = (self.case, note, quote, actor, target, "gave", qualification)
                relationship(*args)
                edge = NarrativeRelationship.objects.get(
                    case=self.case, evidence_id=note.pk
                )
                self.assertEqual(self.citations(), [])
                last_url = None
                for stage in ("awaiting", "accepted", "replay", "rejected"):
                    if stage in ("accepted", "rejected"):
                        self.decide(stage, edge)
                    if stage in ("replay", "rejected"):
                        relationship(*args)
                    status = {"awaiting": "Awaiting review", "replay": "Accepted"}.get(
                        stage, stage.title()
                    )
                    listed = self.client.get(self.listing, {"lead": edge.pk})
                    self.assertContains(listed, f"{qualification.title()} · {status}")
                    self.assertContains(listed, f"{actor} · gave · {target}")
                    self.assertContains(listed, quote)
                    if stage == "rejected":
                        self.assertEqual(self.citations(leads=1), [])
                        self.assertEqual(self.client.get(last_url).status_code, 404)
                        continue
                    (link,) = self.citations(leads=int(stage == "awaiting"))
                    last_url = link["url"]
                    displayed = self.client.get(last_url)
                    self.assertContains(
                        displayed, f"{qualification.title()} · {status}"
                    )
                    self.assertContains(displayed, f"{actor} · gave · {target}")
                    self.assertContains(displayed, quote)
                    self.assertContains(displayed, "AI suggestion")
                    lead = link["relationship"]
                    self.assertEqual((lead.subject, lead.object), (actor, target))
                    source = self.client.get(displayed.context["reader"]["source_url"])
                    start, stop = map(int, source.context["passage"].split("-"))
                    passage = note.body[start:stop]
                    self.assertEqual(passage, quote)
                    self.assertEqual(passage[slice(*subject_span)], lead.subject)
                    self.assertEqual(passage[slice(*object_span)], lead.object)
                    if speaker:
                        self.assertEqual(lead.quote[0], speaker)
                        self.assertEqual(passage[0], speaker)
                    if speaker == "C":
                        self.assertNotIn(speaker, (lead.subject, lead.object))

    def test_unsupported_payment_predicate_is_not_promoted(self):
        note = self.note("A paid B")
        inputs = snapshot_source_references(
            self.case, [{"kind": "text", "id": note.pk}]
        )
        (source,) = resolve_snapshots(inputs, self.case)
        candidate = {
            "source_id": source.id,
            "quote": "A paid B",
            "start": note.body.index("A paid B"),
            "subject": "A",
            "object": "B",
            "predicate": "paid",
            "qualification": "reported",
        }
        data = extract_relationships(
            [source], {}, infer=Mock(return_value={"relationships": [candidate]})
        )
        self.assertEqual(data["outcome"], "partial")
        self.assertEqual(data["items"], [])
