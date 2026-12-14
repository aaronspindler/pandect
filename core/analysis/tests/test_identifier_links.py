"""Case-scoped, occurrence-specific identifier suggestions and review snapshots."""

import json
from unittest.mock import patch
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.test import TestCase
from django.urls import reverse

from cases.models import CaseMembership
from cases.transfer_graph import capture
from cases.transfer_publication import insert
from cases.transfer_validation import validate
from core.analysis.identifier_links import MAX_RECORDS
from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.evidence.deletion import plan_deletion
from core.evidence.retention import set_evidence_archive
from core.models import AnalysisResult, AnalysisReview, AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from people.models import Person
from socialmedia.models import SocialAccount
from text.models import TextEvidence
from vehicle.models import Vehicle


class IdentifierLinkTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("editor")
        self.list_url = reverse("core:analysis:connections", args=[self.case.pk])
        self.person.phone_number = "+1 (555) 123-4567"
        self.person.email = "Desk@example.test"
        self.person.save()
        self.first = self.original(
            "Opening hours", "Ask Desk@EXAMPLE.test or +1 555 123 4567 about REF-42."
        )
        self.second = self.original(
            "Later correction", "REF-42 now uses +15551234567 and Desk@example.test."
        )
        self.run = self.extract(self.first, self.second)

    def original(self, title, body):
        return TextEvidence.objects.create(
            case=self.case, uploaded_by=self.users["owner"], title=title, body=body
        )

    def extract(self, *notes):
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "entities",
            [{"kind": "text", "id": str(note.pk)} for note in notes],
        )
        process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, "complete", run.error_code)
        return run

    def group(self, kind):
        groups = self.client.get(self.list_url, {"identifier_type": kind}).context[
            "groups"
        ]
        self.assertEqual(len(groups), 1)
        return groups[0]["url"] + "&page=1&list_page=3"

    def post(self, url, row, decision="accepted", index=0):
        action = reverse(
            "core:analysis:identifier_review", args=[self.case.pk, row["id"]]
        )
        return self.client.post(
            f"{action}?{urlsplit(url).query}",
            {"decision": decision, "revision": row["links"][index]["revision"]},
        )

    def test_shared_number_revision_checks_all_candidates_and_is_not_transitive(self):
        other = Person.objects.create(
            case=self.case, first_name="Another contact", phone_number="+15551234567"
        )
        Person.objects.create(
            case=self.case, first_name="Synthetic person", phone_number="15551234567"
        )
        Person.objects.create(
            case=self.case, first_name="Extension", phone_number="1555 ext. 1234567"
        )
        url = self.group("phone")
        page = self.client.get(url)
        self.assertContains(page, "2 records share this value.")
        self.assertContains(page, "+1 (555) 123-4567")
        self.assertContains(page, "Match after normalization")
        self.assertContains(page, "Exact match")
        self.assertContains(page, "No country is assumed.")
        row, later = page.context["rows"]
        self.assertEqual(len(row["links"]), 2)
        self.assertEqual(row["links"][0]["locator"]["pk"], str(other.pk))
        response = self.post(url, row)
        self.assertRedirects(response, f"{url}#finding-{row['id']}")
        saved = AnalysisReview.objects.get()
        self.assertEqual(saved.reviewed_by, self.users["editor"])
        self.assertEqual(
            saved.result.run.parameters["finding_refs"],
            [{"result_id": str(row["result_id"]), "item_index": row["item_index"]}],
        )
        self.assertFalse(saved.result.findings.exists())
        self.assertEqual(len(saved.result.provenance["records"]), 2)
        # A different candidate in the same stale page must be reconsidered too.
        self.post(url, row, "rejected", index=1)
        self.assertEqual(AnalysisReview.objects.count(), 1)
        self.login("owner")
        current, later = self.client.get(url).context["rows"]
        self.assertEqual(current["links"][0]["review"].pk, saved.pk)
        self.assertIsNone(current["links"][1]["review"])
        self.assertTrue(all(link["review"] is None for link in later["links"]))
        self.post(url, current, "unresolved")
        current = self.client.get(url).context["rows"][0]
        self.post(url, current, "rejected")
        reviews = self.client.get(url).context["review_history"]
        self.assertEqual(
            [entry.decision for entry in reviews],
            ["rejected", "unresolved", "accepted"],
        )
        self.assertEqual(reviews[0].reviewed_by, self.users["owner"])
        self.assertEqual(reviews[0].result_id, saved.result_id)
        email = self.client.get(self.group("email"))
        self.assertNotContains(email, "Another contact")
        self.assertNotContains(email, "Accepted")
        self.assertEqual(self.run.result.findings.count(), 6)
        self.assertEqual(
            self.first.body, TextEvidence.objects.get(pk=self.first.pk).body
        )

    def test_email_case_and_negative_matches_foreign_case_access_and_revocation(self):
        Person.objects.create(
            case=self.case, first_name="Different mailbox", email="desk@example.test"
        )
        Person.objects.create(
            case=self.other_case, first_name="Foreign alias", email=self.person.email
        )
        CaseMembership.objects.create(
            case=self.other_case, user=self.users["editor"], role="editor"
        )
        url = self.group("email")
        page = self.client.get(url)
        self.assertContains(page, "Desk@EXAMPLE.test")
        self.assertContains(page, "Desk@example.test")
        self.assertNotContains(page, "Different mailbox")
        self.assertNotContains(page, "Foreign alias")
        row = page.context["rows"][0]
        self.assertEqual(len(row["links"]), 1)
        self.login("viewer")
        self.assertNotContains(self.client.get(url), "Accept link")
        self.assertEqual(self.post(url, row).status_code, 403)
        self.login("editor")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.post(url, row).status_code, 404)
        self.assertFalse(AnalysisReview.objects.exists())

    def test_exact_identifier_in_reported_accounts_and_vehicle_records(self):
        Vehicle.objects.create(case=self.case, model="Unrelated match", vin="ref-42")
        Vehicle.objects.create(
            case=self.case, model="One candidate", license_plate="REF-42"
        )
        Vehicle.objects.create(case=self.case, model="Other candidate", vin="REF-42")
        SocialAccount.objects.create(
            person=self.person, platform="Example", username="REF-42"
        )
        url = self.group("identifier")
        page = self.client.get(url)
        self.assertNotContains(page, "Unrelated match")
        self.assertContains(page, "Example username")
        self.assertContains(page, "License plate")
        self.assertContains(page, "VIN")
        row = page.context["rows"][0]
        self.assertEqual(len(row["links"]), 3)
        self.post(url, row)
        self.assertEqual(AnalysisReview.objects.count(), 1)
        self.assertEqual(SocialAccount.objects.count(), 1)

    def test_reported_username_link_opens_its_current_page_for_this_person_only(self):
        account = SocialAccount.objects.create(
            person=self.person, platform="Example", username="REF-42"
        )
        row = self.client.get(self.group("identifier")).context["rows"][0]
        url = row["links"][0]["url"]
        self.assertEqual(urlsplit(url).fragment, f"account-{account.pk}")
        SocialAccount.objects.bulk_create(
            SocialAccount(person=self.person, platform="Example", username=f"A{number}")
            for number in range(25)
        )
        detail = self.client.get(url)
        self.assertEqual(detail.context["social_accounts"].number, 2)
        self.assertContains(detail, f'id="account-{account.pk}"')
        other = Person.objects.create(case=self.case, first_name="Different person")
        other_url = reverse("people:detail", args=[self.case.pk, other.pk])
        self.assertEqual(
            self.client.get(other_url, {"account": account.pk}).status_code, 404
        )

    def test_changed_support_abstains_and_old_decision_stays_with_saved_records(self):
        url = self.group("email")
        before = self.client.get(url).context["rows"][0]
        self.post(url, before)
        page = self.client.get(url)
        link = page.context["review_history"][0].url
        row = page.context["rows"][0]
        Person.objects.create(
            case=self.case, first_name="New competing contact", email=self.person.email
        )
        self.post(url, row, "rejected")
        self.assertEqual(AnalysisReview.objects.count(), 1)
        new = self.client.get(url).context["rows"][0]
        self.assertTrue(all(candidate["review"] is None for candidate in new["links"]))
        self.post(url, new, "unresolved")
        self.assertEqual(
            AnalysisRun.objects.filter(operation="identifier_link").count(), 2
        )
        detail = self.client.get(link)
        self.assertContains(detail, "Back to comparison")
        self.assertContains(detail, "Accepted")
        self.assertNotContains(detail, "New competing contact")
        self.assertContains(detail, "Open exact prior finding")
        self.assertNotContains(detail, "Run again")
        self.assertContains(
            self.client.get(
                reverse("core:analysis:processing", args=[self.case.pk]) + "?history=1"
            ),
            "Identifier link review",
        )
        old = AnalysisReview.objects.last()
        download = reverse(
            "core:analysis:download", args=[self.case.pk, old.result.run_id]
        )
        exported = json.loads(self.client.get(download).content)
        self.assertEqual(
            exported["provenance"]["records"][0]["pk"], str(self.person.pk)
        )
        self.assertNotIn("New competing contact", json.dumps(exported))
        self.assertEqual(plan_deletion(self.first, "text").analysis_count, 3)
        TextEvidence.objects.filter(pk=self.first.pk).update(body="Changed evidence")
        self.assertEqual(self.client.get(download).status_code, 404)
        self.assertContains(self.client.get(link), "Result withheld")
        self.assertNotContains(self.client.get(link), "Accepted")

    def test_changed_anchor_replaced_extraction_and_failed_save_do_not_publish(self):
        url = self.group("phone")
        row = self.client.get(url).context["rows"][0]
        with patch(
            "core.analysis.identifier_links.AnalysisReview.objects.create",
            side_effect=ValidationError("Invalid review"),
        ):
            self.post(url, row)
        self.assertFalse(
            AnalysisRun.objects.filter(operation="identifier_link").exists()
        )
        data = self.run.result.data
        data["items"][row["item_index"]]["anchors"][0]["start"] += 1
        AnalysisResult.objects.filter(pk=self.run.result.pk).update(data=data)
        self.post(url, row)
        self.assertNotIn("links", self.client.get(url).context["rows"][0])
        self.extract(self.first, self.second)
        self.assertEqual(self.post(url, row).status_code, 404)
        self.assertFalse(AnalysisReview.objects.exists())

    def test_newer_extraction_with_a_different_selection_replaces_an_open_row(self):
        url = self.group("phone")
        row, other = self.client.get(url).context["rows"]
        self.extract(self.first)
        self.assertEqual(self.post(url, row).status_code, 404)
        self.assertFalse(AnalysisReview.objects.exists())
        self.post(url, other)
        self.assertEqual(AnalysisReview.objects.count(), 1)

    def test_archived_and_altered_anchors_withhold_saved_context_and_download(self):
        url = self.group("phone")
        row = self.client.get(url).context["rows"][0]
        self.post(url, row)
        review = AnalysisReview.objects.get()
        links = [
            reverse(f"core:analysis:{name}", args=[self.case.pk, review.result.run_id])
            for name in ("detail", "download")
        ]
        args = (self.users["owner"], self.case.pk, "text", self.first.pk)
        set_evidence_archive(*args, archived=True)
        self.assertContains(self.client.get(links[0]), "Result withheld")
        self.assertEqual(self.client.get(links[1]).status_code, 404)
        set_evidence_archive(*args, archived=False)
        self.assertEqual(self.client.get(links[1]).status_code, 200)
        self.login("outsider")
        for link in links:
            self.assertEqual(self.client.get(link).status_code, 404)
        self.login("viewer")
        data = self.run.result.data
        data["items"][row["item_index"]]["anchors"][0]["end"] -= 1
        AnalysisResult.objects.filter(pk=self.run.result.pk).update(data=data)
        self.assertContains(self.client.get(links[0]), "Result withheld")
        self.assertEqual(self.client.get(links[1]).status_code, 404)

    def extract_document(self, title):
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title=title,
            file=ContentFile(b"Reach Desk@example.test at noon.", name="contacts.txt"),
        )
        selection = {"kind": "document", "id": str(document.pk)}
        for operation in ("native_text", "entities"):
            run, _ = start_run(
                self.users["owner"], self.case.pk, operation, [selection]
            )
            process_run(run.pk)
            run.refresh_from_db()
            self.assertEqual(run.status, "complete", run.error_code)
            if operation == "native_text":
                extraction = run.result
                selection["result_id"] = str(extraction.pk)
        return document, extraction

    def test_missing_original_only_withholds_its_own_extracted_occurrence(self):
        valid, _ = self.extract_document("Available")
        missing, _ = self.extract_document("Unavailable")
        url = self.group("email") + "&kind=document"
        before, _ = self.client.get(url).context["rows"]
        with self.settings(PANDECT_ANALYSIS_MAX_SOURCES=1):
            self.assertNotContains(self.client.get(url), "Accept link")
        with (
            self.settings(PANDECT_MEDIA_BACKEND="r2"),
            patch(
                "core.analysis.source_resolution.original_exists",
                side_effect=lambda file, **kwargs: file.name != missing.file.name,
            ),
        ):
            unavailable, available = self.client.get(url).context["rows"]
            self.assertEqual(unavailable["sources"][0]["id"], missing.pk)
            self.assertNotIn("links", unavailable)
            self.assertEqual(available["sources"][0]["id"], valid.pk)
            self.assertIn("links", available)
            self.post(url, before)
            self.assertFalse(AnalysisReview.objects.exists())
            self.post(url, available)
            self.assertEqual(AnalysisReview.objects.count(), 1)

    def test_extracted_passage_requires_the_exact_saved_text_and_anchor(self):
        document, extraction = self.extract_document("Contact sheet")
        url = self.group("email")
        row = self.client.get(url).context["rows"][0]
        self.assertEqual(row["sources"][0]["id"], document.pk)
        self.post(url, row)
        saved = AnalysisReview.objects.get().result
        anchor = saved.data["items"][0]["anchors"][0]
        self.assertEqual(anchor["derived_result_id"], str(extraction.pk))
        self.assertTrue(anchor["extraction_ranges"])
        data = extraction.data
        data["items"][0]["text"] = "Different text"
        AnalysisResult.objects.filter(pk=extraction.pk).update(data=data)
        self.assertNotIn("links", self.client.get(url).context["rows"][0])
        self.assertEqual(
            self.client.get(
                reverse("core:analysis:download", args=[self.case.pk, saved.run_id])
            ).status_code,
            404,
        )

    def test_overflow_and_large_group_keep_pages_and_do_not_offer_partial_links(self):
        Person.objects.bulk_create(
            Person(case=self.case, first_name=f"Contact {n}", email=self.person.email)
            for n in range(MAX_RECORDS)
        )
        self.extract(
            *(self.original(f"Source {i}", f"Desk@example.test {i}") for i in range(27))
        )
        url = self.group("email")
        page = self.client.get(url)
        self.assertContains(page, "More than 10 case records match.")
        self.assertNotContains(page, "Accept link")
        self.assertEqual(len(page.context["rows"]), 25)
        self.assertEqual(page.context["page_obj"].paginator.count, 29)

    def test_review_round_trips_with_the_case_and_historical_actor(self):
        url = self.group("phone")
        row = self.client.get(url).context["rows"][0]
        self.post(url, row, "unresolved")
        previous = AnalysisReview.objects.get()
        graph, files = capture(self.case)
        self.assertFalse(files)
        validate(graph)
        self.case.delete()
        with transaction.atomic():
            restored = insert(graph, self.users["owner"], "Imported review", {})
        self.login("owner")
        review = AnalysisReview.objects.get(pk=previous.pk)
        self.assertEqual(review.case_id, restored.pk)
        self.assertEqual(review.reviewed_by.historical_attribution.label, "editor")
        self.assertEqual(review.result.provenance, previous.result.provenance)
        page = self.client.get(url)
        self.assertEqual(page.context["rows"][0]["links"][0]["review"].pk, previous.pk)
        self.assertContains(page, "Unresolved")
        self.assertContains(
            self.client.get(page.context["review_history"][0].url), "editor"
        )
