from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.analysis.retries import retry_run
from core.models import AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from people.models import Person
from phone.models import CommunicationContext, TextMessageEvidence


class ContactWritingSearchViewTests(EvidenceViewTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.peer = Person.objects.create(case=cls.case, first_name="Recipient")
        cls.third = Person.objects.create(case=cls.case, first_name="Elsewhere")
        cls.foreign = Person.objects.create(
            case=cls.other_case, first_name="Other case"
        )
        cls.incoming = cls.message(cls.peer, cls.person, "Their reply")
        cls.first = cls.message(cls.person, cls.peer, "Morning")
        cls.second = cls.message(cls.person, cls.peer, "Afternoon")
        cls.other = cls.message(cls.person, cls.third, "Other conversation")
        cls.image = cls.message(
            cls.person, cls.peer, "Image only", image_source_anchor=uuid4(), body=""
        )
        cls.outside = cls.message(
            cls.foreign, cls.foreign, "Private other case", case=cls.other_case
        )

    @classmethod
    def message(cls, sender, recipient, title, *, case=None, **extra):
        case = case or cls.case
        message = TextMessageEvidence(
            case=case,
            uploaded_by=case.owner,
            title=title,
            sender=sender,
            recipient=recipient,
            **({"body": f"Synthetic text for {title}."} | extra),
        )
        if message.image_source_anchor:
            # The HTML importer prepares and bulk-inserts attachment-only rows.
            message._prepare_original()
            TextMessageEvidence.objects.bulk_create([message])
        else:
            message.save()
        return message

    def setUp(self):
        super().setUp()
        self.login("editor")
        args = [self.case.pk, self.person.pk, self.peer.pk]
        self.address = reverse("phone:conversation_writing_search", args=args)
        self.side = reverse(
            "phone:conversation_writing_search",
            args=args,
            query={"sender": self.person.pk},
        )
        self.person_url = reverse("people:contact_writing_search", args=args[:2])
        self.payload = {
            "mode": "all",
            "action": "analyze",
            "submission_id": str(uuid4()),
        }

    def test_conversation_side_is_explicit_and_counts_only_eligible_outgoing_writing(
        self,
    ):
        with patch("text.contact_search_views.start_full_writing_search") as start:
            response = self.client.get(self.address)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                {
                    row["person"].pk: (row["count"], row["total"])
                    for row in response.context["contacts"]
                },
                {self.person.pk: (2, 3), self.peer.pk: (1, 1)},
            )
            self.assertEqual(
                self.client.post(self.address, self.payload).status_code, 400
            )
            response = self.client.get(self.side)
            self.assertEqual(response.context["sample_count"], 2)
            self.assertEqual(response.context["unavailable_count"], 1)
            self.assertCountEqual(
                [row.pk for row in response.context["page"]],
                [self.first.pk, self.second.pk],
            )
            start.assert_not_called()

    def test_all_includes_the_entire_side_even_after_search_or_pagination(self):
        queued = SimpleNamespace(pk=uuid4())
        with patch(
            "text.contact_search_views.start_full_writing_search",
            return_value=(queued, True),
        ) as start:
            response = self.client.post(
                self.side, self.payload | {"q": "Morning", "page": 2}
            )
            self.assertRedirects(
                response,
                reverse("core:analysis:detail", args=[self.case.pk, queued.pk]),
                fetch_redirect_response=False,
            )
            self.assertIsNone(start.call_args.kwargs["message_ids"])
            self.assertEqual(start.call_args.kwargs["contact_id"], self.person.pk)
            self.assertEqual(start.call_args.kwargs["peer_id"], self.peer.pk)

    def test_count_preview_spreads_in_order_and_queues_the_exact_originals(self):
        start = timezone.now() - timedelta(days=4)
        dated = [
            self.message(
                self.person,
                self.peer,
                f"Message {i}",
                occurred_at=start + timedelta(days=i),
            )
            for i in range(4)
        ]
        expected = {dated[0].pk, dated[2].pk, max(self.first.pk, self.second.pk)}
        preview = self.client.post(
            self.side,
            self.payload
            | {
                "action": "preview_count",
                "message_count": 3,
                "q": "Outside the search results",
                "rule_out": [self.third.pk],
            },
        )
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.context["form"]["mode"].value(), "selected")
        self.assertEqual(preview.context["form"]["message_count"].value(), "")
        self.assertIn(str(self.third.pk), preview.context["form"]["rule_out"].value())
        self.assertEqual(
            {row.pk for row in preview.context["page"] if row.chosen}, expected
        )
        self.assertFalse(AnalysisRun.objects.exists())

        self.message(
            self.person, self.peer, "Imported after preview", occurred_at=start
        )
        submitted = {
            "mode": preview.context["form"]["mode"].value(),
            "selected": [row.pk for row in preview.context["page"] if row.chosen],
            "retained": preview.context["retained"],
            "reviewing": "1",
            "rule_out": [self.third.pk],
        }
        self.assertEqual(
            self.client.post(self.side, self.payload | submitted).status_code, 302
        )
        run = AnalysisRun.objects.get(submission_id=self.payload["submission_id"])
        scope = run.parameters["writing_scope"]
        self.assertEqual(scope["sample_count"], 3)
        self.assertEqual(scope["ruled_out_ids"], [str(self.third.pk)])
        self.assertEqual(
            {row["evidence_id"] for row in run.inputs[:3]}, {str(pk) for pk in expected}
        )

    def test_count_preview_validates_bounds_and_requires_preview_before_run(self):
        for value in ("", "0", "three", "3", "10001"):
            with self.subTest(count=value):
                preview = self.client.post(
                    self.side,
                    self.payload | {"action": "preview_count", "message_count": value},
                )
                self.assertEqual(preview.status_code, 400)
                self.assertIn("message_count", preview.context["form"].errors)
        forced = self.client.post(self.side, self.payload | {"message_count": 1})
        self.assertContains(
            forced, "Preview or clear the count before running.", status_code=400
        )
        self.assertFalse(AnalysisRun.objects.exists())

    def test_person_count_preview_uses_middle_original_and_checks_current_access(self):
        expected = sorted((self.first.pk, self.second.pk, self.other.pk))[1]
        payload = self.payload | {"action": "preview_count", "message_count": 1}
        preview = self.client.post(self.person_url, payload)
        self.assertEqual(preview.status_code, 200)
        self.assertEqual([row.pk for row in preview.context["page"]], [expected])
        self.login("viewer")
        self.assertEqual(self.client.post(self.person_url, payload).status_code, 403)
        self.assertFalse(AnalysisRun.objects.exists())

    def test_unavailable_preview_original_is_never_replaced_on_submit(self):
        preview = self.client.post(
            self.side, self.payload | {"action": "preview_count", "message_count": 2}
        )
        self.assertEqual(preview.status_code, 200)
        selected = [row.pk for row in preview.context["page"]]
        self.message(self.person, self.peer, "Potential replacement")
        TextMessageEvidence.objects.filter(pk=self.first.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.case.owner,
        )
        response = self.client.post(
            self.side,
            self.payload | {"mode": "selected", "selected": selected, "reviewing": "1"},
        )
        self.assertContains(
            response, "Unavailable messages were removed.", status_code=400
        )
        self.assertEqual([row.pk for row in response.context["page"]], [self.second.pk])
        self.assertFalse(AnalysisRun.objects.exists())

    def test_rule_out_records_investigator_choice_and_reuses_only_the_chosen_sample(
        self,
    ):
        self.message(self.third, self.peer, "Exclude my reference")
        reference = self.message(self.peer, self.third, "Keep my reference")
        form = self.client.get(self.side + f"&rule_out={self.third.pk}").context["form"]
        self.assertEqual(form.initial["rule_out"], [self.third.pk])
        self.assertFalse(AnalysisRun.objects.exists())
        payload = self.payload | {
            "mode": "selected",
            "selected": [self.first.pk],
            "rule_out": [self.third.pk],
        }
        self.assertEqual(self.client.post(self.side, payload).status_code, 302)
        run = AnalysisRun.objects.get(submission_id=self.payload["submission_id"])
        scope = run.parameters["writing_scope"]
        self.assertEqual(scope["ruled_out_ids"], [str(self.third.pk)])
        self.assertNotIn(str(self.third.pk), scope["candidates"])
        self.assertEqual(
            {row["evidence_id"] for row in run.inputs},
            {str(self.first.pk), str(reference.pk)},
        )
        retry, created = retry_run(
            self.users["editor"], self.case, run, submission_id=uuid4()
        )
        self.assertTrue(created)
        self.assertEqual(retry.parameters, run.parameters)
        self.assertEqual(retry.inputs, run.inputs)
        self.assertEqual(self.client.post(self.side, payload).status_code, 302)
        self.assertEqual(
            self.client.post(self.side, payload | {"rule_out": []}).status_code, 400
        )
        setup = self.side + f"&from_run={run.pk}"
        restored = self.client.get(setup)
        self.assertEqual(restored.status_code, 200)
        self.assertEqual(restored.context["form"].initial["rule_out"], [self.third.pk])
        self.assertEqual(
            [(row.pk, row.chosen) for row in restored.context["page"]],
            [(self.first.pk, True)],
        )
        # A new search can include people the investigator previously ruled out.
        fresh = payload | {"submission_id": str(uuid4()), "rule_out": []}
        self.assertEqual(self.client.post(setup, fresh).status_code, 302)
        updated = AnalysisRun.objects.get(submission_id=fresh["submission_id"])
        self.assertEqual(updated.parameters["writing_scope"]["ruled_out_ids"], [])
        self.assertIn(
            str(self.third.pk), updated.parameters["writing_scope"]["candidates"]
        )
        # A receipt generated without exclusions has the same shape as an older report.
        legacy = self.client.get(self.side + f"&from_run={updated.pk}")
        self.assertEqual(legacy.context["form"].initial["rule_out"], [])
        self.assertEqual(
            self.client.get(self.person_url, {"from_run": run.pk}).status_code, 404
        )

    def test_edit_whole_search_keeps_original_sample_after_new_messages_arrive(self):
        self.assertEqual(self.client.post(self.side, self.payload).status_code, 302)
        original = AnalysisRun.objects.get(submission_id=self.payload["submission_id"])
        later = self.message(self.person, self.peer, "Newly imported")
        setup = self.side + f"&from_run={original.pk}&rule_out={self.third.pk}"
        response = self.client.get(setup)
        form = response.context["form"]
        self.assertEqual(form["mode"].value(), "selected")
        self.assertEqual(form.initial["rule_out"], [self.third.pk])
        selected = [row.pk for row in response.context["page"] if row.chosen]
        self.assertCountEqual(selected, [self.first.pk, self.second.pk])
        self.assertNotContains(response, later.title)
        for mode, expected in (("selected", 2), ("all", 3)):
            with self.subTest(mode=mode):
                payload = self.payload | {
                    "mode": mode,
                    "selected": selected,
                    "rule_out": [self.third.pk],
                    "submission_id": uuid4(),
                }
                self.assertEqual(self.client.post(setup, payload).status_code, 302)
                run = AnalysisRun.objects.get(submission_id=payload["submission_id"])
                self.assertEqual(
                    run.parameters["writing_scope"]["sample_count"], expected
                )
                sample = {row["evidence_id"] for row in run.inputs[:expected]}
                self.assertEqual(str(later.pk) in sample, mode == "all")

    def test_rule_out_is_case_scoped_for_prefill_and_submission(self):
        for value in [self.foreign.pk, self.person.pk, "bad-id", uuid4()]:
            with self.subTest(value=value):
                self.assertEqual(
                    self.client.get(self.side + f"&rule_out={value}").status_code, 404
                )
                self.assertEqual(
                    self.client.post(
                        self.side, self.payload | {"rule_out": [value]}
                    ).status_code,
                    400,
                )
        self.assertFalse(AnalysisRun.objects.exists())

    def test_reopen_after_previously_ruled_out_person_was_removed(self):
        former = Person.objects.create(case=self.case, first_name="Former contact")
        former_id = str(former.pk)
        payload = self.payload | {"rule_out": [former_id, self.third.pk]}
        self.assertEqual(self.client.post(self.side, payload).status_code, 302)
        run = AnalysisRun.objects.get(submission_id=payload["submission_id"])
        former.delete()
        again = self.side + f"&from_run={run.pk}"
        response = self.client.get(again)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].initial["rule_out"], [self.third.pk])
        self.assertEqual(
            self.client.get(again + f"&rule_out={former_id}").status_code, 404
        )
        run.refresh_from_db()
        self.assertIn(former_id, run.parameters["writing_scope"]["ruled_out_ids"])

    def test_original_entry_preselects_only_that_message_and_remains_editable(self):
        collection = {"type": "text-message", "q": "Morning", "page": 2}
        url = reverse(
            "people:contact_writing_search",
            args=[self.case.pk, self.person.pk],
            query={
                "message": self.first.pk,
                "return_collection": urlencode(collection),
            },
        )
        with patch(
            "text.contact_search_views.start_full_writing_search",
            return_value=(SimpleNamespace(pk=uuid4()), True),
        ) as start:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["form"]["mode"].value(), "selected")
            self.assertEqual(
                [(row.pk, row.chosen) for row in response.context["page"]],
                [(self.first.pk, True)],
            )
            self.assertEqual(
                response.context["back_url"],
                reverse(
                    "core:evidence:detail",
                    args=[self.case.pk, "text-message", self.first.pk],
                    query=collection,
                ),
            )
            for invalid in (
                self.outside.pk,
                self.incoming.pk,
                self.image.pk,
                "not-a-uuid",
            ):
                rejected = self.client.get(self.person_url, {"message": invalid})
                self.assertEqual(rejected.status_code, 404)
                self.assertNotContains(rejected, self.outside.title, status_code=404)
            start.assert_not_called()
            # A user can remove the initial message and choose a different example.
            self.assertEqual(
                self.client.post(
                    url,
                    self.payload | {"mode": "selected", "selected": [self.second.pk]},
                ).status_code,
                302,
            )
            self.assertEqual(start.call_args.kwargs["message_ids"], [self.second.pk])

    def test_reader_action_requires_edit_access_and_an_active_original(self):
        TextMessageEvidence.objects.filter(pk=self.second.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.case.owner,
        )
        for role, message in (
            ("editor", self.image),
            ("editor", self.second),
            ("viewer", self.first),
        ):
            with self.subTest(role=role, message=message.pk):
                self.login(role)
                reader = reverse(
                    "core:evidence:detail",
                    args=[self.case.pk, "text-message", message.pk],
                )
                self.assertNotContains(self.client.get(reader), "Find similar writers")
                rejected = self.client.get(self.person_url, {"message": message.pk})
                self.assertEqual(rejected.status_code, 403 if role == "viewer" else 404)

    def test_selected_messages_remain_editable_across_filters(self):
        select = self.payload | {
            "mode": "selected",
            "selected": [self.first.pk],
            "q": "Afternoon",
            "action": "search",
        }
        with patch(
            "text.contact_search_views.start_full_writing_search",
            return_value=(SimpleNamespace(pk=uuid4()), True),
        ) as start:
            found = self.client.post(self.side, select)
            self.assertEqual(found.status_code, 200)
            self.assertEqual(found.context["retained"], str(self.first.pk))
            self.assertEqual([m.pk for m in found.context["page"]], [self.second.pk])
            review = self.client.post(
                self.side,
                select
                | {
                    "action": "review",
                    "retained": found.context["retained"],
                    "selected": [self.second.pk],
                },
            )
            self.assertCountEqual(
                [m.pk for m in review.context["page"] if m.chosen],
                [self.first.pk, self.second.pk],
            )
            start.assert_not_called()
            response = self.client.post(
                self.side,
                self.payload | {"mode": "selected", "selected": [self.second.pk]},
            )
            self.assertEqual(response.status_code, 302)
            self.assertEqual(start.call_args.kwargs["message_ids"], [self.second.pk])

    def test_case_contact_route_supports_selected_group_and_direct_originals(self):
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Group source",
            file=SimpleUploadedFile("group.csv", b"synthetic"),
        )
        group = self.message(self.person, None, "Group message", group_source=document)
        CommunicationContext.objects.create(
            case=self.case,
            message=group,
            source_document=document,
            source_sha256=document.sha256,
            source_row=1,
            source_start=0,
            source_end=9,
            parser_version="imessage-csv-v1",
            timezone="UTC",
            raw_sender="Synthetic contact",
            native_thread_id="group",
        )
        with patch(
            "text.contact_search_views.start_full_writing_search",
            return_value=(SimpleNamespace(pk=uuid4()), True),
        ) as start:
            request = self.client.get(self.person_url)
            self.assertEqual(request.context["sample_count"], 4)
            response = self.client.post(
                self.person_url,
                self.payload
                | {"mode": "selected", "selected": [group.pk, self.other.pk]},
            )
            self.assertEqual(response.status_code, 302)
            self.assertIsNone(start.call_args.kwargs["peer_id"])
            self.assertCountEqual(
                start.call_args.kwargs["message_ids"], [group.pk, self.other.pk]
            )

    def test_forged_unavailable_and_missing_selection_do_not_start_runs(self):
        TextMessageEvidence.objects.filter(pk=self.second.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.case.owner,
        )
        with patch("text.contact_search_views.start_full_writing_search") as start:
            for invalid in [
                self.outside.pk,
                self.incoming.pk,
                self.other.pk,
                self.second.pk,
                "bad-id",
            ]:
                with self.subTest(invalid=invalid):
                    response = self.client.post(
                        self.side,
                        self.payload
                        | {
                            "mode": "selected",
                            "retained": str(invalid),
                            "selected": [self.first.pk],
                        },
                    )
                    self.assertEqual(response.status_code, 400)
                    self.assertNotContains(
                        response, self.outside.title, status_code=400
                    )
            self.assertEqual(
                self.client.post(
                    self.side, self.payload | {"mode": "selected"}
                ).status_code,
                400,
            )
            start.assert_not_called()

    def test_access_and_entry_points_are_scoped_to_current_case(self):
        for sender in [self.foreign.pk, self.third.pk, "bad-id"]:
            self.assertEqual(
                self.client.get(self.address, {"sender": sender}).status_code, 404
            )
        url = reverse(
            "people:contact_writing_search", args=[self.case.pk, self.foreign.pk]
        )
        self.assertEqual(self.client.get(url).status_code, 404)
        for role, code in [("viewer", 403), ("outsider", 404)]:
            self.login(role)
            self.assertEqual(self.client.get(self.side).status_code, code)
            self.assertEqual(
                self.client.post(self.side, self.payload).status_code, code
            )
