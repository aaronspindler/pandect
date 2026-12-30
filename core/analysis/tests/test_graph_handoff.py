"""Graph disclosures use retained citations and current case access only."""

import json
from uuid import uuid4

from django.test import TestCase
from django.urls import reverse

from cases.models import CaseMembership
from core.analysis.catalogue import project_result
from core.analysis.source_resolution import resolve_snapshots
from core.analysis.source_selection import snapshot_source_references
from core.analysis.sources import source_item
from core.analysis.tests.test_graph_leads import relationship
from core.analysis.tests.testing import graph_photo
from core.models import AnalysisResult, AnalysisReview, AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from text.models import TextEvidence


def publish(case, inputs, items, *, operation="plate_ocr", previous=None):
    run = AnalysisRun.objects.create(
        case=case,
        requested_by=case.owner,
        operation=operation,
        method_version="1",
        inputs=inputs,
        status="complete",
        previous_run=previous,
    )
    result = AnalysisResult.objects.create(case=case, run=run, data={"items": items})
    project_result(result)
    return list(result.findings.order_by("item_index"))


class GraphHandoffTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("editor")
        self.graph = reverse("core:analysis:graph", args=[self.case.pk])
        self.handoff = self.graph + "handoffs/"
        self.photo, self.inputs, self.items = graph_photo(self.case)
        self.rows = publish(self.case, self.inputs, self.items)

    def selection(self, rows=None, **options):
        if rows is None:
            rows = self.rows
        return {"preview": "1", "chosen": [str(row.pk) for row in rows], **options}

    def preview(self, data):
        response = self.client.get(self.handoff, data)
        self.assertEqual(response.status_code, 200)
        return response

    def save(self, data):
        preview = self.preview(data)
        response = self.client.post(
            self.handoff,
            dict(
                preview.context["fields"],
                action="save",
                signature=preview.context["signature"],
            ),
        )
        self.assertEqual(response.status_code, 302)
        return self.client.get(response.url)

    def download(self, page, kind="json"):
        return self.client.post(
            self.handoff,
            {
                "version": page.context["version"].pk,
                "action": kind,
                "signature": page.context["signature"],
            },
        )

    def decide(self, row, decision):
        return AnalysisReview.objects.create(
            case=self.case,
            result=row.result,
            item_index=row.item_index,
            decision=decision,
            reviewed_by=self.case.owner,
            comment="private review reason",
        )

    def test_shared_original_and_held_suggestion_exclude_unavailable_before_counts(
        self,
    ):
        note = self.text()
        inputs = snapshot_source_references(
            self.case, [{"kind": "text", "id": note.pk}]
        )
        (source,) = resolve_snapshots(inputs, self.case)
        claim = source_item(
            source,
            "Potentially supporting",
            text="Original",
            anchors=[source.anchor(start=0, end=8)],
        )
        claim["values"] = {"Interpretation": "AI suggestion"}
        [held] = publish(self.case, inputs, [claim], operation="claim_comparison")
        hidden, other, items = graph_photo(self.case)
        items[0]["label"] = "Restricted link"
        [private] = publish(self.case, other, items[:1])
        self.client.post(self.url("archive", hidden, "image"))
        self.decide(self.rows[0], "accepted")
        submitted = self.selection([*self.rows, held, private])
        preview = self.preview(submitted)
        filtered = self.preview(submitted | {"accepted": "1"})
        self.assertEqual(filtered.context["manifest"]["coverage"]["held"], 2)
        self.assertEqual(filtered.context["manifest"]["coverage"]["held_ai"], 1)
        self.assertContains(preview, "1 shared original")
        self.assertContains(preview, "Low OCR score")
        self.assertNotContains(preview, "Restricted link")
        self.assertNotContains(preview, str(private.pk))
        page = self.save(submitted)
        for source in (preview, filtered, page):
            picker = self.client.get(source.context["change_url"])
            self.assertEqual(picker.status_code, 200)
            self.assertIn(held.pk, picker.context["chosen"])
            self.assertNotIn(private.pk, picker.context["chosen"])
        self.assertEqual(page.status_code, 200)
        exported = self.download(page)
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(exported["Content-Type"], "application/octet-stream")
        manifest = json.loads(exported.content)
        self.assertEqual(manifest, page.context["manifest"])
        self.assertEqual(exported.content.decode(), page.context["encoded"])
        self.assertIn("no-store", exported["Cache-Control"])
        self.assertEqual(manifest["format"], "pandect-graph-v1")
        self.assertEqual(
            manifest["coverage"],
            {
                "findings": 2,
                "originals": 1,
                "shared": 1,
                "links": 2,
                "held": 1,
                "held_ai": 1,
            },
        )
        self.assertEqual(
            {edge["review"] for edge in manifest["links"]}, {"accepted", "unreviewed"}
        )
        for edge in manifest["links"]:
            self.assertEqual(edge["relation"], "cites")
            self.assertEqual(edge["direction"], "finding-to-original")
            self.assertEqual(edge["original"], str(self.photo.pk))
            self.assertEqual(edge["checksum"], self.photo.sha256)
            self.assertEqual(edge["source"], self.inputs[0]["id"])
            self.assertTrue(edge["anchors"][0]["region"])
        table = self.download(page, "html")
        self.assertContains(table, "<table")
        self.assertContains(table, "Low OCR score")
        self.assertContains(table, "Original pixels before rotation")
        self.assertNotContains(table, "original_unoriented_pixels")
        self.assertNotContains(table, "<script")
        self.assertIn("sandbox", table["Content-Security-Policy"])
        self.assertNotContains(table, "href=")
        for output in (exported, table):
            for value in (
                held.pk,
                private.pk,
                hidden.pk,
                note.pk,
                note.body,
                self.photo.file.name,
                "Restricted link",
                "private review reason",
                "Harbour photograph",
                "LOCAL",
            ):
                self.assertNotContains(output, str(value))

    def test_exact_preview_and_current_access_are_required_for_disclosure(self):
        chosen = self.selection()
        preview = self.preview(chosen)
        self.decide(self.rows[1], "accepted")
        stale = self.client.post(
            self.handoff,
            dict(
                preview.context["fields"],
                action="save",
                signature=preview.context["signature"],
            ),
        )
        self.assertEqual(stale.status_code, 409)
        page = self.save(chosen)
        self.assertEqual(
            self.client.post(
                self.handoff, {"action": "json", "version": page.context["version"].pk}
            ).status_code,
            409,
        )
        self.client.post(self.url("archive", self.photo, "image"))
        blocked = self.download(page)
        self.assertEqual(blocked.status_code, 409)
        self.assertNotContains(blocked, self.photo.sha256, status_code=409)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        self.assertEqual(self.download(page).status_code, 404)

    def test_bound_selection(self):
        page = self.client.get(
            self.handoff, {"preview": "1", "chosen": [uuid4() for _ in range(25)]}
        )
        self.assertEqual(page.status_code, 400)

    def compare(self, latest, number=1):
        response = self.client.get(
            self.handoff, {"version": latest.context["version"].pk, "against": number}
        )
        self.assertEqual(response.status_code, 200)
        return response

    def test_explicit_correction_and_decisions_are_distinct_from_filters(self):
        old = self.rows[0]
        self.decide(old, "accepted")
        first = self.save(self.selection([old]))
        self.items[0]["anchors"][0]["region"] = [0.1, 0.4, 0.8, 0.6]
        [fresh] = publish(
            self.case, self.inputs, self.items[:1], previous=old.result.run
        )
        self.decide(fresh, "unresolved")
        second = self.save(self.selection([fresh], revise=first.context["version"].pk))
        compared = self.compare(second)
        self.assertEqual(compared.context["before"], first.context["manifest"])
        self.assertEqual(
            {
                k: [c["action"] for c in rows]
                for k, rows in compared.context["changes"].items()
            },
            {
                "Links": ["Changed"],
                "Citations": ["Changed"],
                "Review decisions": ["Changed"],
            },
        )
        for value in ("Accepted", "Unresolved", "0.26", "0.4"):
            self.assertContains(compared, value)
        self.assertEqual(
            json.loads(self.download(first).content), first.context["manifest"]
        )
        self.assertNotContains(second, str(old.pk))

    def test_added_removed_and_changed_decisions_do_not_rewrite_history(self):
        old, ongoing = self.rows
        self.decide(old, "rejected")
        first = self.save(self.selection())
        photo, inputs, items = graph_photo(self.case)
        [new] = publish(self.case, inputs, items[:1])
        self.decide(ongoing, "accepted")
        self.decide(new, "unresolved")
        second = self.save(
            self.selection([ongoing, new], revise=first.context["version"].pk)
        )
        compared = self.compare(second)

        def actions(response, section):
            return [row["action"] for row in response.context["changes"][section]]

        self.assertEqual(actions(compared, "Links"), ["Added", "Removed"])
        self.assertEqual(actions(compared, "Citations"), ["Added", "Removed"])
        self.assertCountEqual(
            actions(compared, "Review decisions"), ["Added", "Added", "Removed"]
        )
        self.assertEqual(compared.context["before"], first.context["manifest"])
        self.assertNotIn(str(old.pk), compared.context["change_url"])
        third = self.save(
            self.selection(
                [ongoing, new], revise=second.context["version"].pk, accepted="1"
            )
        )
        filtered = self.compare(third, 2)
        self.assertContains(filtered, "The filters differ")
        self.assertFalse(any(filtered.context["changes"].values()))
        self.assertEqual(filtered.context["manifest"]["coverage"]["held"], 1)
        self.assertIn("accepted=1", filtered.context["change_url"])
        self.assertNotContains(self.download(third), str(new.pk))
        self.client.post(self.url("archive", photo, "image"))
        limited = self.compare(second)
        for value in (new.pk, photo.pk, inputs[0]["id"], "Unresolved"):
            self.assertNotContains(limited, str(value))
        self.assertEqual(actions(limited, "Links"), ["Removed"])
        self.assertEqual(limited.context["manifest"]["coverage"]["links"], 1)
        self.client.post(self.url("archive", self.photo, "image"))
        empty = self.compare(second)
        self.assertFalse(any(empty.context["changes"].values()))
        for which in ("before", "manifest"):
            self.assertFalse(any(empty.context[which]["coverage"].values()))
        for pk in [new.pk, old.pk, ongoing.pk, photo.pk, self.photo.pk]:
            self.assertNotContains(empty, str(pk))
        self.assertNotContains(empty, "Download manifest")

    def test_comparison_cannot_cross_selection_or_case(self):
        first = self.save(self.selection())
        independent = self.save(self.selection())
        for version, against in [
            (independent.context["version"].pk, 1),
            (independent.context["version"].pk, first.context["version"].pk),
            (first.context["version"].pk, -100),
            (uuid4(), 1),
        ]:
            self.assertEqual(
                self.client.get(
                    self.handoff, {"version": version, "against": against}
                ).status_code,
                404,
            )
        foreign = reverse("core:analysis:graph_handoff", args=[self.other_case.pk])
        self.login("outsider")
        self.assertEqual(
            self.client.get(
                foreign, {"version": first.context["version"].pk}
            ).status_code,
            404,
        )
        self.assertEqual(self.client.get(self.handoff).status_code, 404)
        preview = self.client.get(foreign, self.selection())
        self.assertEqual(preview.context["manifest"]["links"], [])
        self.assertNotContains(preview, str(self.photo.pk))

    def test_viewer_can_only_download_a_reviewed_saved_version(self):
        saved = self.save(self.selection())
        selection = saved.context["version"]
        self.login("viewer")
        self.assertEqual(self.download(saved).status_code, 409)
        self.assertEqual(
            self.client.get(self.handoff, self.selection()).status_code, 403
        )
        self.assertContains(self.client.get(self.handoff), str(selection.pk))
        page = self.client.get(self.handoff, {"version": selection.pk})
        self.assertNotContains(page, "Choose findings for a new version")
        self.assertEqual(self.download(page).status_code, 200)
        attempt = self.client.post(
            self.handoff, {"action": "save", **saved.context["fields"]}
        )
        self.assertEqual(attempt.status_code, 403)
        self.assertEqual(self.case.graph_revisions.count(), 1)

    def test_duplicate_confirmation_cannot_replace_a_version(self):
        from django.core.exceptions import ValidationError

        preview = self.preview(self.selection())
        payload = dict(
            preview.context["fields"],
            action="save",
            signature=preview.context["signature"],
        )
        self.assertEqual(self.client.post(self.handoff, payload).status_code, 302)
        self.assertEqual(self.client.post(self.handoff, payload).status_code, 409)
        version = self.case.graph_revisions.get()
        with self.assertRaises(ValidationError):
            version.save()
        self.assertEqual(
            self.client.post(self.handoff, dict(payload, accepted="1")).status_code, 409
        )
        self.assertEqual(self.case.graph_revisions.count(), 1)

    def test_changed_bytes_and_revoked_membership_during_verification(self):
        from unittest.mock import patch

        from core.storage import verify_file_contents

        saved = self.save(self.selection())

        def revoke(*args, **kwargs):
            verify_file_contents(*args, **kwargs)
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()

        with patch(
            "core.analysis.graph_manifest.verify_file_contents", side_effect=revoke
        ) as check:
            self.assertEqual(self.download(saved).status_code, 404)
            self.assertEqual(check.call_count, 1)
        self.login("owner")
        owner = self.client.get(self.handoff, {"version": saved.context["version"].pk})
        (self.media_root / self.photo.file.name).write_bytes(b"changed original")
        self.assertEqual(self.download(owner).status_code, 409)
        preview = self.preview(self.selection())
        self.assertFalse(any(preview.context["manifest"]["coverage"].values()))
        self.assertNotContains(preview, self.photo.sha256)
        self.assertNotContains(preview, str(self.rows[0].pk))

    def test_current_case_deletion_review_and_source_local_history(self):
        from cases.deletion import case_deletion_review
        from cases.transfer_graph import capture

        counts, prior = case_deletion_review(self.case)
        self.assertEqual(counts["graph_revision_count"], 0)
        saved = self.save(self.selection())
        counts, latest = case_deletion_review(self.case)
        self.assertNotEqual(prior, latest)
        self.assertEqual(counts["graph_revision_count"], 1)
        graph, _ = capture(self.case)
        self.assertNotIn("core.graphrevision", graph["records"])
        self.assertNotIn(str(saved.context["version"].selection), json.dumps(graph))

    def test_authentic_preview_required_across_methods_and_filters(self):
        from unittest.mock import patch

        from django.test import Client

        self.decide(self.rows[0], "accepted")
        data = self.selection()
        form = self.preview(data)
        payload = dict(
            form.context["fields"], action="save", signature=form.context["signature"]
        )
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.users["editor"])
        self.assertEqual(csrf.post(self.handoff, payload).status_code, 403)
        for changed in (
            {"accepted": "1"},
            {"chosen": [self.rows[0].pk]},
            {"selection": uuid4()},
        ):
            self.assertEqual(
                self.client.post(self.handoff, payload | changed).status_code, 409
            )
        self.assertFalse(self.case.graph_revisions.exists())
        self.assertEqual(
            self.client.post(self.handoff, {"action": "html"}).status_code, 404
        )
        length = len(form.context["encoded"].encode())
        with patch("core.analysis.graph_manifest.MAX_MANIFEST_BYTES", length - 1):
            self.assertEqual(self.client.get(self.handoff, data).status_code, 422)
        with patch("core.analysis.graph_manifest.MAX_LINKS", 1):
            self.assertEqual(self.client.get(self.handoff, data).status_code, 422)
        with patch("core.analysis.graph_manifest.MAX_BYTES", 1):
            self.assertEqual(self.client.get(self.handoff, data).status_code, 422)
        with patch("core.analysis.graph_groups.reserve_request", return_value=False):
            limited = self.client.get(self.handoff, data)
        self.assertContains(limited, "Graph handoffs are busy", status_code=429)
        self.assertEqual(limited["Retry-After"], "60")
        self.assertNotContains(limited, str(self.photo.pk), status_code=429)

    def test_recording_verifies_transcript_audio_and_offsets(self):
        from django.core.files.base import ContentFile

        from core.analysis.tests.testing import wav_bytes
        from phone.models import CallEvidenceAttachment, PhoneCallEvidence

        owner = self.case.owner
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=owner,
            title="Call",
            sender=self.person,
            recipient=self.person,
        )
        recording = CallEvidenceAttachment.objects.create(
            case=self.case,
            uploaded_by=owner,
            phone_call=call,
            file=ContentFile(wav_bytes(), name="private.wav"),
        )
        inputs = snapshot_source_references(
            self.case,
            [{"kind": "phone-call", "id": call.pk, "attachment_id": recording.pk}],
        )
        rows = publish(
            self.case,
            inputs,
            [
                {
                    "label": "Uncertain speech",
                    "text": "Call again",
                    "source_ids": [inputs[0]["id"]],
                    "anchors": [
                        {
                            "source_id": inputs[0]["id"],
                            "start_seconds": 0.05,
                            "end_seconds": 1,
                            "filename": "private.wav",
                        }
                    ],
                }
            ],
            operation="transcription",
        )
        self.assertContains(self.preview(self.selection(rows)), "1 held")
        self.decide(rows[0], "accepted")
        page = self.save(self.selection(rows))
        response = self.download(page)
        [edge] = json.loads(response.content)["links"]
        self.assertEqual(edge["attachment"], str(recording.pk))
        self.assertEqual(edge["original"], str(call.pk))
        self.assertEqual(edge["checksum"], recording.sha256)
        self.assertEqual(edge["audio_checksum"], recording.audio_sha256)
        self.assertEqual(edge["anchors"], [{"start_seconds": 0.05, "end_seconds": 1}])
        self.assertNotContains(response, "private.wav")
        self.assertNotContains(response, "Call again")
        extracted = snapshot_source_references(
            self.case,
            [
                {
                    "kind": "phone-call",
                    "id": call.pk,
                    "attachment_id": recording.pk,
                    "result_id": rows[0].result_id,
                }
            ],
        )
        (source,) = resolve_snapshots(extracted, self.case)
        quoted = source_item(
            source,
            "Identifier candidate",
            text="Call",
            anchors=[source.anchor(start=0, end=4)],
        )
        cited = publish(self.case, extracted, [quoted], operation="entities")
        derived = self.save(self.selection(cited))
        [citation] = derived.context["manifest"]["links"]
        [part] = citation["anchors"][0]["extraction_ranges"]
        self.assertEqual(
            part["original_anchors"], [{"start_seconds": 0.05, "end_seconds": 1}]
        )
        offline = self.download(derived, "html")
        self.assertContains(offline, "Start 0.05 s")
        self.assertNotContains(offline, "private.wav")
        (self.media_root / recording.file.name).write_bytes(wav_bytes(value=400))
        self.assertEqual(self.download(page).status_code, 409)

    def test_relationship_replay_keeps_the_review_and_omits_quotation(self):
        quote = "Morgan denied meeting Robin"
        note = TextEvidence.objects.create(
            case=self.case, uploaded_by=self.case.owner, title="Interview", body=quote
        )
        first = relationship(self.case, note, quote)
        pending = self.preview(self.selection([first]))
        self.assertEqual(pending.context["manifest"]["coverage"]["held_ai"], 1)
        self.assertContains(self.client.get(pending.context["change_url"]), quote)

        self.decide(first, "accepted")
        replay = relationship(self.case, note, quote)
        page = self.save(self.selection([replay], accepted="1"))
        [link] = page.context["manifest"]["links"]
        self.assertEqual(link["finding"], str(replay.pk))
        self.assertEqual(link["basis"], "AI suggestion")
        self.assertEqual(link["review"], "accepted")
        self.assertNotIn("leads=", page.context["change_url"])
        self.assertNotContains(self.download(page), quote)
        self.assertNotContains(self.download(page, "html"), quote)
        self.assertContains(self.client.get(page.context["change_url"]), quote)

        self.client.post(self.url("archive", note, "text"))
        hidden = self.client.get(self.handoff, {"version": page.context["version"].pk})
        self.assertFalse(any(hidden.context["manifest"]["coverage"].values()))
        self.assertNotContains(hidden, str(replay.pk))

    def test_held_ai_only_becomes_eligible_after_acceptance(self):
        note = self.text()
        inputs = snapshot_source_references(
            self.case, [{"kind": "text", "id": note.pk}]
        )
        (source,) = resolve_snapshots(inputs, self.case)
        item = source_item(
            source,
            "Potentially supporting",
            text="Original",
            anchors=[source.anchor(start=0, end=8)],
        )
        item["values"] = {"Interpretation": "AI suggestion"}
        [claim] = publish(self.case, inputs, [item], operation="claim_comparison")
        chosen = self.selection([claim])
        for review in (None, "unresolved", "rejected"):
            if review:
                self.decide(claim, review)
            response = self.preview(chosen)
            self.assertContains(response, "1 held")
            self.assertNotContains(response, "Save version")
            self.assertEqual(response.context["manifest"]["links"], [])
        self.decide(claim, "accepted")
        page = self.save(chosen)
        [edge] = page.context["manifest"]["links"]
        self.assertEqual(edge["basis"], "AI suggestion")
        self.assertEqual(edge["review"], "accepted")
        self.assertEqual(edge["anchors"], [{"start": 0, "end": 8}])
        self.assertNotContains(self.download(page), "Original")

    def test_single_decision_on_a_finding_with_three_citations(self):
        originals = [self.text() for _ in range(3)]
        inputs = snapshot_source_references(
            self.case, [{"kind": "text", "id": text.pk} for text in originals]
        )
        [finding] = publish(
            self.case,
            inputs,
            [{"label": "Observed references", "source_ids": [s["id"] for s in inputs]}],
            operation="entities",
        )
        self.decide(finding, "accepted")
        first = self.save(self.selection([finding]))
        self.assertEqual(first.context["manifest"]["coverage"]["links"], 3)
        self.decide(finding, "rejected")
        second = self.save(
            self.selection([finding], revise=first.context["version"].pk)
        )
        diff = self.compare(second).context["changes"]
        self.assertFalse(diff["Links"] or diff["Citations"])
        self.assertEqual(
            [row["action"] for row in diff["Review decisions"]], ["Changed"]
        )
        third = self.save(self.selection(revise=second.context["version"].pk))
        removed = self.compare(third, 2).context["changes"]
        self.assertEqual(len(removed["Citations"]), 5)
        self.assertEqual(
            [row["action"] for row in removed["Review decisions"]], ["Removed"]
        )

    def test_a_split_does_not_assign_one_review_to_multiple_new_findings(self):
        inputs = snapshot_source_references(
            self.case, [{"kind": "text", "id": self.text().pk} for _ in range(2)]
        )
        [joint] = publish(
            self.case,
            inputs,
            [{"label": "Shared", "source_ids": [item["id"] for item in inputs]}],
            operation="entities",
        )
        self.decide(joint, "accepted")
        first = self.save(self.selection([joint]))
        separate = publish(
            self.case,
            inputs,
            [{"label": "Separate", "source_ids": [item["id"]]} for item in inputs],
            operation="entities",
            previous=joint.result.run,
        )
        self.decide(separate[0], "unresolved")
        self.decide(separate[1], "rejected")
        latest = self.save(self.selection(separate, revise=first.context["version"].pk))
        self.assertCountEqual(
            [
                change["action"]
                for change in self.compare(latest).context["changes"][
                    "Review decisions"
                ]
            ],
            ["Added", "Added", "Removed"],
        )

    def test_actors_and_activity_are_reloaded_after_the_case_lock(self):
        from unittest.mock import patch

        from allauth.account.models import EmailAddress
        from django.utils import timezone

        from cases import permissions

        lookup = permissions.get_case_with_role

        def when_locked(change):
            def after_lock(user, *args, **kwargs):
                result = lookup(user, *args, **kwargs)
                if kwargs.get("lock"):
                    change()
                return result

            return patch.object(permissions, "get_case_with_role", after_lock)

        def archive():
            type(self.photo).objects.filter(pk=self.photo.pk).update(
                is_archived=True,
                archive_changed_by=self.case.owner,
                archive_changed_at=timezone.now(),
            )

        saved = self.save(self.selection())
        with when_locked(archive):
            self.assertEqual(self.download(saved).status_code, 409)
        _, inputs, items = graph_photo(self.case)
        submitted = self.preview(self.selection(publish(self.case, inputs, items)))
        payload = dict(
            submitted.context["fields"],
            action="save",
            signature=submitted.context["signature"],
        )

        def withdraw():
            EmailAddress.objects.filter(user=self.users["editor"]).update(
                verified=False
            )

        with when_locked(withdraw):
            self.assertEqual(self.client.post(self.handoff, payload).status_code, 403)
        self.assertEqual(self.case.graph_revisions.count(), 1)

    def test_revocation_after_graph_timeout_hides_the_workspace(self):
        from unittest.mock import patch

        from core.analysis.errors import AnalysisError

        def timeout(**kwargs):
            CaseMembership.objects.filter(
                user=self.users["editor"], case=self.case
            ).delete()
            raise AnalysisError("graph_budget_exhausted")

        with patch("core.analysis.graph_groups.timed_query", side_effect=timeout):
            response = self.client.get(self.handoff, self.selection())
        self.assertNotContains(response, self.case.name, status_code=404)

    def test_serialized_observations_must_match_the_retained_hash(self):
        from django.utils import timezone

        from geo.models import LocationEvidence
        from phone.models import FaceTimeEvidence, PhoneCallEvidence

        for kind, model in (
            ("location", LocationEvidence),
            ("phone-call", PhoneCallEvidence),
            ("facetime", FaceTimeEvidence),
        ):
            with self.subTest(kind=kind):
                attrs = (
                    {"address": "Original stop"}
                    if kind == "location"
                    else {"sender": self.person, "recipient": self.person}
                )
                item = model.objects.create(
                    case=self.case,
                    uploaded_by=self.case.owner,
                    title="Synthetic",
                    **attrs,
                )
                inputs = snapshot_source_references(
                    self.case, [{"kind": kind, "id": item.pk}]
                )
                rows = publish(
                    self.case,
                    inputs,
                    [{"label": "Observed", "source_ids": [inputs[0]["id"]]}],
                    operation="entities",
                )
                page = self.save(self.selection(rows))
                self.assertEqual(self.download(page).status_code, 200)
                change = (
                    {"address": "Other stop"}
                    if kind == "location"
                    else {"occurred_at": timezone.now()}
                )
                model.objects.filter(pk=item.pk).update(**change)
                self.assertEqual(self.download(page).status_code, 409)
                hidden = self.preview(self.selection(rows))
                self.assertFalse(any(hidden.context["manifest"]["coverage"].values()))
                self.assertNotContains(hidden, str(item.pk))

    def test_extracted_quote_keeps_its_original_positions_but_no_private_fields(self):
        self.items[0]["anchors"][0].update(
            page=3,
            filename="private-ocr-name",
            url="https://private.example.test",
            extraction_ranges=[{"private": "opaque data"}],
        )
        publish(self.case, self.inputs, self.items, operation="ocr")
        prior = AnalysisResult.objects.get(case=self.case, run__operation="ocr")
        inputs = snapshot_source_references(
            self.case,
            [{"kind": "image", "id": self.photo.pk, "result_id": prior.pk}],
        )
        (source,) = resolve_snapshots(inputs, self.case)
        quote = source_item(
            source,
            "Identifier candidate",
            text="LOCAL",
            anchors=[source.anchor(start=0, end=5)],
        )
        rows = publish(self.case, inputs, [quote], operation="entities")
        page = self.save(self.selection(rows))
        exported = self.download(page)
        [link] = json.loads(exported.content)["links"]
        [part] = link["anchors"][0]["extraction_ranges"]
        self.assertEqual(
            part,
            {
                "finding_index": 0,
                "start": 0,
                "end": 5,
                "original_anchors": [
                    {
                        "page": 3,
                        "region": [0.26, 0.21, 0.43, 0.53],
                        "coordinate_space": "original_unoriented_pixels",
                    }
                ],
            },
        )
        table = self.download(page, "html")
        for output in (table, page):
            self.assertContains(output, "Image region 0.26")
            self.assertContains(output, "Page 3")
        for output in (exported, table, page):
            for private in (
                "private-ocr-name",
                "private.example.test",
                "opaque data",
                "LOCAL",
            ):
                self.assertNotContains(output, private)

        from unittest.mock import patch

        with patch("core.analysis.graph_manifest.MAX_POSITIONS", 2):
            limited = self.client.get(self.handoff, self.selection(rows))
        self.assertEqual(limited.status_code, 422)
        self.assertNotContains(limited, "private-ocr-name", status_code=422)
