"""Manual handover controls and saved investigator decisions on synthetic evidence."""

from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from cases.transfer_graph import capture
from cases.transfer_large_records import DiskRecords
from cases.transfer_records import GraphError
from cases.transfer_validation import validate
from core.analysis.errors import AnalysisError
from core.evidence.deletion import execute_deletion, plan_deletion
from core.evidence.retention import set_evidence_archive
from core.tests.testing import EvidenceViewTestMixin
from image.assignments import classify, event_window, source_lines
from image.models import AssignmentReview, ImageEvidence
from image.tests.testing import jpeg_bytes
from text.models import TextEvidence

DAY = "2026-06-12 "


def reading(name, start, end, role="Driver"):
    return {"use": "assignment", "name": name, "role": role, "start": start, "end": end}


def handover(change):
    return [
        reading("Riley", DAY + "12:00", change),
        reading("Morgan", change, "open"),
    ]


class AssignmentTests(SimpleTestCase):
    def account(self, rows, at="18:03", until="", offset="+00:00"):
        event = event_window(DAY + at, DAY + until if until else "", "+00:00")
        return classify(rows, offset, event)

    def test_independent_accounts_and_exact_boundaries(self):
        roster = handover(DAY + "18:00")
        log = handover(DAY + "18:10")
        for at, scheduled, reported in (
            ("17:56", "Riley", "Riley"),
            ("17:59:59", "Riley", "Riley"),
            ("18:00", "Morgan", "Riley"),
            ("18:03", "Morgan", "Riley"),
            ("18:10", "Morgan", "Morgan"),
        ):
            self.assertEqual(
                self.account(roster, at)["answer"], scheduled + " · Driver"
            )
            self.assertEqual(self.account(log, at)["answer"], reported + " · Driver")

    def test_window_and_day_only_assignment_do_not_imply_a_unique_answer(self):
        rows = handover(DAY + "18:00")
        self.assertEqual(
            self.account(rows, "17:56", "18:00")["answer"], "Riley · Driver"
        )
        window = self.account(rows, "17:56", "18:10")
        self.assertEqual(window["matches"], ["Possible", "Possible"])
        self.assertEqual(window["answer"], "No single assignment")
        self.assertEqual(
            self.account(handover(DAY.strip()))["matches"], ["Possible", "Possible"]
        )
        whole_day = event_window(DAY.strip(), "", "+00:00")
        self.assertEqual(
            classify(rows, "+00:00", whole_day)["matches"], ["Possible", "Possible"]
        )
        self.assertEqual(
            self.account(handover(DAY + "18:03:30"))["answer"], "No single assignment"
        )

    def test_gaps_open_ends_joint_assignments_and_unknowns(self):
        rows = handover(DAY + "18:00")
        self.assertEqual(self.account(rows[:1])["answer"], "No covering assignment")
        self.assertEqual(self.account(rows[1:], "23:59")["answer"], "Morgan · Driver")
        joint = rows + [reading("Taylor", DAY + "17:00", "open", "Custodian")]
        shared = self.account(joint)
        self.assertEqual(shared["answer"], "Overlapping assignments")
        self.assertEqual(shared["matches"], ["Outside", "Covers", "Covers"])
        self.assertEqual(
            self.account(rows + [{"use": "unknown"}])["answer"], "Incomplete account"
        )
        self.assertEqual(
            self.account(rows + [{"use": "other"}])["answer"], "Morgan · Driver"
        )
        rows[1]["name"] = "?"
        self.assertEqual(self.account(rows)["answer"], "Assignee unknown")

    def test_clocks_are_independent_and_explicit(self):
        self.assertEqual(
            self.account(handover(DAY + "23:30"), offset="+05:30")["answer"],
            "Morgan · Driver",
        )
        self.assertEqual(
            self.account(handover(DAY + "14:10"), offset="-04:00")["answer"],
            "Riley · Driver",
        )
        for value in (
            "",
            "UTC",
            "-00:00",
            "+05:60",
            "+14:30",
            "+24:00",
            "01:00",
            "+01:00\n",
        ):
            with self.subTest(offset=value), self.assertRaises(ValidationError):
                event_window(DAY + "18:00", "", value)
        for value in (
            "2026-02-30",
            "2026-06-12 24:00",
            "2026-06-12 12:33Z",
            "9999-12-31",
            "June 2026",
            "18:03",
        ):
            with self.subTest(at=value), self.assertRaises(ValidationError):
                event_window(value, "", "+00:00")
        with self.assertRaises(ValidationError):
            self.account(handover(DAY + "18:00"), "18:00", "17:00")
        with self.assertRaises(ValidationError):
            self.account([reading("Riley", DAY + "18:00", DAY + "18:00")])

    def test_exact_lines_and_limits(self):
        body = "A quote\r\n\n第二条\n"
        lines = source_lines(body)
        self.assertEqual([row["number"] for row in lines], [1, 3])
        for line in lines:
            self.assertEqual(body[line["start"] : line["end"]], line["quote"])
        for bad in (" \n", "a\n" * 13, "a" * 501, " " * 8192 + "z"):
            with self.assertRaises(ValidationError):
                source_lines(bad)


def account_body(
    change="18:00", label="Van 7", first="Riley", second="Morgan", role="Driver"
):
    return (
        f"{label} | {first} | {role} | {DAY}12:00 | {DAY}{change}\n"
        f"{label} | {second} | {role} | {DAY}{change} | open"
    )


def submission():
    data = {
        "kind": "vehicle",
        "resource": "Van 7",
        "at": DAY + "18:03",
        "event_offset": "+00:00",
        "schedule_offset": "+00:00",
        "report_offset": "+00:00",
    }
    for key, change in (("schedule", "18:00"), ("report", "18:10")):
        for i, row in enumerate(handover(DAY + change), 1):
            data.update({f"{key}-{i}-{field}": value for field, value in row.items()})
    return data


class SavedAssignmentTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("editor")
        self.event = ImageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Depot camera",
            file=SimpleUploadedFile("depot.jpg", jpeg_bytes()),
        )
        self.schedule = self.original("Dispatch roster", account_body())
        self.report = self.original("Handover log", account_body("18:10"))
        self.url_base = reverse(
            "core:evidence:assignments", args=[self.case.pk, self.event.pk]
        )
        self.selection = self.choose(self.schedule, self.report)

    def original(self, title, body, case=None):
        return TextEvidence.objects.create(
            case=case or self.case,
            uploaded_by=(case or self.case).owner,
            title=title,
            body=body,
        )

    def choose(self, schedule, report):
        return f"{self.url_base}?schedule={schedule.pk}&report={report.pk}"

    def preview(self, data=None, url=None):
        response = self.client.post(url or self.selection, data or submission())
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["revision"])
        return response

    def save(self, data=None, url=None):
        response = self.preview(data, url)
        saved = self.client.post(
            url or self.selection,
            (data or submission()) | {"save": response.context["revision"]},
        )
        self.assertEqual(saved.status_code, 302)
        return saved.url

    def test_operator_answers_citations_and_current_roles(self):
        self.assertContains(
            self.client.get(self.url("detail", self.event, "image")), self.url_base
        )
        self.assertContains(self.client.get(self.url_base), "Dispatch roster")
        form = self.client.get(self.selection)
        self.assertContains(form, 'value="Van 7"')
        self.assertContains(form, 'value="Morgan"')
        response = self.preview()
        self.assertFalse(AssignmentReview.objects.exists())
        for account in response.context["accounts"]:
            for line in account["lines"]:
                self.assertNotIn("source_return=", line["url"])
        self.assertEqual(
            [account["answer"] for account in response.context["accounts"]],
            ["Morgan · Driver", "Riley · Driver"],
        )
        url = self.save()
        saved = AssignmentReview.objects.get()
        self.assertEqual(saved.reviewed_by, self.users["editor"])
        self.login("viewer")
        detail = self.client.get(url)
        self.assertContains(detail, "Morgan · Driver")
        self.assertContains(detail, "Riley · Driver")
        self.assertNotContains(detail, "Save review")
        for account in detail.context["accounts"]:
            for line in account["lines"]:
                original = self.client.get(line["url"])
                self.assertContains(original, 'id="cited-passage"')
                self.assertContains(original, line["quote"])
                self.assertContains(original, "Back to assignments")
        self.assertEqual(
            self.client.post(self.selection, submission()).status_code, 403
        )
        self.assertContains(self.client.get(self.url_base), url)
        self.login("outsider")
        for target in (self.url_base, self.selection, url):
            self.assertEqual(self.client.get(target).status_code, 404)

    def test_interpretation_and_later_correction_never_replace_prior_names(self):
        original = self.save()
        self.login("owner")
        self.person.first_name = "New name"
        self.person.save()
        patch = self.original(
            "Corrected handover", account_body("18:01", second="Taylor")
        )
        selected = self.choose(self.schedule, patch)
        update = submission() | {
            "report-1-end": DAY + "18:01",
            "report-2-start": DAY + "18:01",
            "report-2-name": "Taylor",
        }
        latest = self.save(update, selected)
        old = self.client.get(original)
        self.assertContains(old, "Earlier review")
        self.assertContains(old, "Riley · Driver")
        self.assertNotContains(old, "Taylor")
        self.assertContains(self.client.get(latest), "Taylor · Driver")
        self.assertEqual(AssignmentReview.objects.count(), 2)
        self.assertEqual(
            AssignmentReview.objects.get(current=True).reviewed_by, self.case.owner
        )
        self.vehicle.refresh_from_db()
        self.assertEqual(self.vehicle.model, "Synthetic van")

    def test_rejects_blind_or_stale_confirmation(self):
        data = submission()
        prior = self.preview().context["revision"]
        for changes in (
            {"save": ""},
            {"save": prior, "at": DAY + "17:56"},
            {"save": prior, "schedule-2-role": "Guard"},
        ):
            self.assertEqual(
                self.client.post(self.selection, data | changes).status_code, 409
            )
        self.assertFalse(AssignmentReview.objects.exists())
        self.login("owner")
        self.assertEqual(
            self.client.post(self.selection, data | {"save": prior}).status_code, 409
        )
        self.save()
        self.login("editor")
        self.assertEqual(
            self.client.post(self.selection, data | {"save": prior}).status_code, 409
        )
        self.assertEqual(AssignmentReview.objects.count(), 1)

    def test_two_accounts_are_qualified_separately_for_other_resources(self):
        # Hand-read expectations. Neither an identical name nor a repeated
        # identifier becomes a link to an investigator's case record.
        for kind, label, role, change, expected in (
            ("phone", "+1 202 555 0181", "Subscriber", "18:03", "Morgan · Subscriber"),
            ("account", "depot.desk", "User", "18:10", "Riley · User"),
            ("badge", "B-102", "Holder", "18:02", "Morgan · Holder"),
            ("address", "7 Fictional Lane", "Tenant", "18:10", "Riley · Tenant"),
        ):
            with self.subTest(kind=kind):
                joint = kind in ("account", "address")
                body = account_body("18:00", label, role=role)
                if joint:
                    body = body.replace(DAY + "18:00", "open", 1)
                scheduled = self.original("Register", body)
                actual = self.original("Log", account_body(change, label, role=role))
                data = submission() | {
                    "kind": kind,
                    "resource": label,
                    "report-1-end": DAY + change,
                    "report-2-start": DAY + change,
                }
                for section in ("schedule", "report"):
                    data.update({f"{section}-{i}-role": role for i in (1, 2)})
                if joint:
                    data["schedule-1-end"] = "open"
                result = self.client.get(
                    self.save(data, self.choose(scheduled, actual))
                )
                roster, log = result.context["accounts"]
                self.assertEqual(
                    roster["answer"],
                    "Overlapping assignments" if joint else "Morgan · " + role,
                )
                self.assertEqual(log["answer"], expected)
                if joint:
                    self.assertEqual(
                        [row["status"] for row in roster["lines"]], ["Covers", "Covers"]
                    )
        self.assertEqual(AssignmentReview.objects.filter(current=True).count(), 4)

    def test_same_resource_in_another_case_and_wrong_pairs_are_unavailable(self):
        elsewhere = self.original("Private schedule", account_body(), self.other_case)
        self.assertNotContains(self.client.get(self.url_base), "Private schedule")
        saved = self.save()
        for record in (elsewhere, self.report):
            target = self.choose(record, self.report)
            self.assertEqual(self.client.get(target).status_code, 404)
            self.assertEqual(self.client.post(target, submission()).status_code, 404)
        review = AssignmentReview.objects.get()
        review.schedule = elsewhere
        with self.assertRaises(ValidationError):
            review.clean()
        with self.assertRaises(ValidationError):
            review.save()
        self.login("outsider")
        self.assertEqual(
            self.client.get(
                saved.replace(str(self.case.pk), str(self.other_case.pk))
            ).status_code,
            404,
        )

    def test_eligible_records_and_review_times_stay_separate(self):
        at = timezone.now().replace(microsecond=0) - timedelta(days=1)
        through = at.strftime("%Y-%m-%d %H:%M:%S")
        data = submission() | {"through": through}
        for item in (self.event, self.schedule):
            type(item).objects.filter(pk=item.pk).update(created_at=at)
        self.assertContains(
            self.client.post(self.selection, data), "added after", status_code=400
        )
        TextEvidence.objects.filter(pk=self.report.pk).update(
            created_at=at.replace(microsecond=999999)
        )
        original = self.save(data)
        self.assertContains(self.client.get(original), through)
        for archived in (True, False):
            set_evidence_archive(
                self.case.owner, self.case.pk, "text", self.report.pk, archived=archived
            )
            if archived:
                self.assertEqual(self.client.get(original).status_code, 404)
                self.assertNotContains(self.client.get(self.url_base), "Van 7")
        self.assertNotContains(self.client.get(original), "Riley", status_code=409)
        self.assertContains(
            self.client.post(self.selection, data), "later restoration", status_code=400
        )
        self.assertContains(self.preview(), "Riley · Driver")
        self.assertEqual(AssignmentReview.objects.count(), 1)

    def test_storage_and_text_changes_never_disclose_saved_answers(self):
        url = self.save()
        with patch(
            "image.assignment_views.verify_file_contents",
            side_effect=AnalysisError("source_changed"),
        ):
            self.assertNotContains(self.client.get(url), "Riley", status_code=409)
        TextEvidence.objects.filter(pk=self.report.pk).update(body="Replacement")
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(
            self.client.post(self.selection, submission()).status_code, 404
        )
        with self.assertRaises(GraphError):
            capture(self.case)

    def test_removal_during_verification_prevents_review_or_save(self):
        url = self.save()
        token = self.preview().context["revision"]
        for method in ("read", "save"):
            for fail in (False, True):

                def remove(*args, fail=fail, **kwargs):
                    CaseMembership.objects.filter(
                        case=self.case, user=self.users["editor"]
                    ).delete()
                    if fail:
                        raise AnalysisError("source_unavailable")

                with (
                    self.subTest(method=method, fail=fail),
                    patch(
                        "image.assignment_views.verify_file_contents",
                        side_effect=remove,
                    ),
                ):
                    response = (
                        self.client.get(url)
                        if method == "read"
                        else self.client.post(
                            self.selection, submission() | {"save": token}
                        )
                    )
                    self.assertNotContains(response, "Morgan", status_code=404)
                    self.assertEqual(AssignmentReview.objects.count(), 1)
                CaseMembership.objects.create(
                    case=self.case, user=self.users["editor"], role="editor"
                )

    def test_image_or_roster_archived_during_confirmation(self):
        revision = self.preview().context["revision"]
        for item in (self.schedule, self.event):

            def archive(*args, item=item, **kwargs):
                type(item).objects.filter(pk=item.pk).update(
                    is_archived=True,
                    archive_changed_at=timezone.now(),
                    archive_changed_by=self.case.owner,
                )

            with patch(
                "image.assignment_views.verify_file_contents", side_effect=archive
            ):
                self.assertEqual(
                    self.client.post(
                        self.selection, submission() | {"save": revision}
                    ).status_code,
                    404,
                )
            type(item).objects.filter(pk=item.pk).update(is_archived=False)
        self.assertFalse(AssignmentReview.objects.exists())

    def test_transfer_checks_each_line_and_current_and_historical_sources(self):
        self.save()
        self.save(submission() | {"at": DAY + "17:56"})
        graph, _ = capture(self.case)
        with DiskRecords.open(1024**2) as records:
            large, _ = capture(self.case, records=records)
            validate(large)
        for row in graph["records"]["image.assignmentreview"]:
            original = deepcopy(row)
            for key, value in (
                ("report_id", str(self.schedule.pk)),
                ("schedule_id", str(self.report.pk)),
                ("kind", "other"),
            ):
                with self.subTest(key=key), self.assertRaises(GraphError):
                    row[key] = value
                    validate(graph)
                row.update(deepcopy(original))
            for key, value in (
                ("method", "other"),
                ("sources", []),
                ("report", []),
                ("schedule", [{}, {}]),
                ("clock", None),
            ):
                with self.subTest(key=key), self.assertRaises(GraphError):
                    row["snapshot"][key] = value
                    validate(graph)
                row.update(deepcopy(original))
            row["snapshot"]["report"][0]["end"] = "invalid"
            with self.assertRaises(GraphError):
                validate(graph)
            row.update(original)
        validate(graph)

    def test_erasing_corrected_source_does_not_reinstate_prior_assignment(self):
        prior = self.save()
        correction = self.original("Correction", account_body("18:10"))
        self.save(url=self.choose(self.schedule, correction))
        current = AssignmentReview.objects.get(current=True)
        plan = plan_deletion(correction, "text")
        self.assertFalse(plan.blocker)
        self.assertIn(str(current.pk), [row["id"] for row in plan.entries])
        actor = self.users["owner"]
        actor.is_superuser = True
        execute_deletion(plan, actor)
        self.assertFalse(AssignmentReview.objects.get().current)
        self.assertContains(self.client.get(prior), "Earlier review")

    def test_bounds_invalid_lines_and_explicit_uncertainty(self):
        for key, value in (
            ("schedule-1-start", "not a date"),
            ("report-1-end", ""),
            ("schedule-1-use", "skip"),
            ("through", "2100-01-01 00:00:00"),
            ("at", ""),
            ("report_offset", ""),
        ):
            with self.subTest(key=key):
                result = self.client.post(self.selection, submission() | {key: value})
                self.assertEqual(result.status_code, 400)
                self.assertNotContains(result, "Save review", status_code=400)
        unknown = submission() | {"report-1-use": "unknown", "schedule-1-use": "other"}
        result = self.client.get(self.save(unknown))
        self.assertContains(result, "Incomplete account")
        self.assertContains(result, "Excluded")
        self.assertContains(result, "Unclear")
        many = self.original("Many", "Shift\n" * 13)
        self.assertContains(
            self.client.get(self.choose(many, self.report)),
            "12 nonblank",
            status_code=400,
        )

    def test_ordinary_wording_and_filter_preserve_reviewable_source_lines(self):
        prose = self.original(
            "Handwritten report",
            "Assignments\r\n\nRiley until six.\r\nTaylor then takes over.",
        )
        for n in range(12):
            self.original(f"Unrelated note {n}", "Other content")
        pick = self.client.get(
            f"{self.url_base}?schedule={self.schedule.pk}&q=Handwritten"
        )
        self.assertContains(pick, "Handwritten report")
        self.assertContains(pick, str(self.schedule.pk))
        self.assertNotContains(pick, "Unrelated note")
        selected = self.choose(self.schedule, prose)
        form = self.client.get(selected)
        self.assertContains(form, "Line 3")
        self.assertContains(form, "Riley until six.")
        self.assertNotContains(form, 'value="Van 7"')
        data = submission() | {"report-1-use": "other"}
        for number, line in enumerate(handover(DAY + "18:00"), 3):
            if number == 4:
                line["name"] = "Taylor"
            data.update({f"report-{number}-{k}": v for k, v in line.items()})
        response = self.client.get(self.save(data, selected))
        report = response.context["accounts"][1]
        self.assertEqual(report["answer"], "Taylor · Driver")
        self.assertEqual(report["covering"][0]["number"], 4)
        self.assertContains(response, "?q=Van%207")
        self.assertContains(response, "?view=day&amp;day=2026-06-12")
        original = self.client.get(report["covering"][0]["url"])
        self.assertContains(
            original, 'id="cited-passage" tabindex="-1">Taylor then takes over.'
        )

    def test_limit_and_changed_sources_do_not_disclose_a_comparison(self):
        url = self.save()
        with (
            patch("image.assignment_views.reserve_request", return_value=False),
            patch("image.assignment_views.verify_file_contents") as read,
        ):
            self.assertContains(
                self.client.get(url), "Try again in a minute", status_code=409
            )
            read.assert_not_called()
        with patch(
            "image.assignment_views.verify_file_contents",
            side_effect=AnalysisError("preview_busy"),
        ):
            self.assertContains(self.client.get(url), "busy", status_code=409)
            draft = self.client.post(
                self.selection, submission() | {"at": DAY + "16:12", "save": "expired"}
            )
            self.assertContains(draft, 'value="2026-06-12 16:12"', status_code=409)
            self.assertNotContains(draft, "Save review", status_code=409)
            self.assertEqual(AssignmentReview.objects.count(), 1)
        with patch("image.assignment_views.verify_file_contents") as read:
            elsewhere = self.original("Different case", account_body(), self.other_case)
            self.assertEqual(
                self.client.post(
                    self.choose(elsewhere, self.report), submission()
                ).status_code,
                404,
            )
            read.assert_not_called()
        stamp = self.preview().context["revision"]
        TextEvidence.objects.filter(pk=self.report.pk).update(
            title="Revised title", edited_at=timezone.now()
        )
        response = self.client.post(self.selection, submission() | {"save": stamp})
        self.assertContains(response, "Revised title", status_code=409)
        self.assertEqual(AssignmentReview.objects.count(), 1)

    def test_revocation_and_source_changes_during_storage_read(self):
        url = self.save()
        actor = self.users["editor"]

        def disable(*args, **kwargs):
            type(actor).objects.filter(pk=actor.pk).update(is_active=False)

        with patch("image.assignment_views.verify_file_contents", side_effect=disable):
            self.assertNotContains(self.client.get(url), "Riley", status_code=403)
        self.login("owner")

        def change(*args, **kwargs):
            ImageEvidence.objects.filter(pk=self.event.pk).update(sha256="1" * 64)

        with patch("image.assignment_views.verify_file_contents", side_effect=change):
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_interrupted_revision_rolls_back_the_prior_decision(self):
        original = self.save()
        verified = self.preview()
        with (
            patch.object(AssignmentReview, "save", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            self.client.post(
                self.selection, submission() | {"save": verified.context["revision"]}
            )
        self.assertContains(self.client.get(original), "Current review")
        self.assertEqual(AssignmentReview.objects.count(), 1)

    def test_a_later_original_cannot_produce_an_unreadable_review(self):
        later = timezone.now() + timedelta(days=1)
        TextEvidence.objects.filter(pk=self.schedule.pk).update(created_at=later)
        for data in (submission(), submission() | {"save": "expired"}):
            response = self.client.post(self.selection, data)
            self.assertContains(response, "added after", status_code=400)
        self.assertFalse(AssignmentReview.objects.exists())

    def test_review_cannot_precede_its_predecessor(self):
        self.save()
        AssignmentReview.objects.update(created_at=timezone.now() + timedelta(days=1))
        self.assertContains(
            self.client.post(self.selection, submission()), "clock", status_code=400
        )
        self.assertTrue(AssignmentReview.objects.get().current)

    def test_import_rejects_reinstating_an_earlier_answer_in_either_order(self):
        self.save()
        self.save(submission() | {"at": DAY + "17:56"})
        graph, _ = capture(self.case)
        rows = graph["records"]["image.assignmentreview"]
        for row in rows:
            row["current"] = not row["current"]
        for direction in ("forward", "reverse"):
            with self.subTest(direction=direction), self.assertRaises(GraphError):
                validate(graph)
            rows.reverse()
        for row in rows:
            row["current"] = False
        validate(graph)
        for row in rows:
            row["current"] = True
        with self.assertRaises(GraphError):
            validate(graph)

    def test_invalid_correction_cannot_retire_a_current_review(self):
        self.save()
        original = AssignmentReview.objects.get()
        stamp = self.preview().context["revision"]
        with patch.object(
            AssignmentReview, "save", side_effect=ValidationError("Recheck the source.")
        ):
            response = self.client.post(self.selection, submission() | {"save": stamp})
        self.assertContains(response, "Recheck the source.", status_code=400)
        self.assertEqual(AssignmentReview.objects.get(current=True), original)
