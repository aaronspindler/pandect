"""Call history CSV review through the normal case evidence entry points."""

import csv
import io
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from cases.models import CaseMembership
from core.tests.testing import EvidenceViewTestMixin
from people.models import Person
from phone.call_history import CARRIER_HEADERS, HEADERS
from phone.call_history_jobs import process_call_history
from phone.models import CallHistoryImport, CallPersonLink, PhoneCallEvidence

NUMBER = "+17055550100"


def call_history_csv(*rows):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=HEADERS)
    writer.writeheader()
    for values in rows or ({},):
        writer.writerow(
            {
                "Call type": "Incoming",
                "Date": "2025-02-10 15:30:00",
                "Duration": "00:00:25",
                "Number": NUMBER,
                "Contact": "Synthetic caller",
                "Location": "",
                "Service": "Phone",
            }
            | values
        )
    return stream.getvalue().encode("utf-8")


def carrier_csv(*rows):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=CARRIER_HEADERS)
    writer.writeheader()
    for values in rows or ({},):
        writer.writerow(
            {
                "Source number": "+12025550100",
                "Calling number": "705-555-0100",
                "Called number": "(202) 555-0100",
                "Date": "2026-10-07 10:20:30",
                "Duration seconds": "90",
                "Direction": "Incoming",
                "Tower": "Cedar, West",
                "Cell": "",
                "IMEI": "000000000000001",
                "IMSI": "",
            }
            | values
        )
    return stream.getvalue().encode("utf-8")


class CallHistoryViewTests(EvidenceViewTestMixin, TestCase):
    def upload_url(self):
        return reverse("phone:call_history_upload", args=[self.case.pk])

    def test_source_review_retains_its_filtered_intake_return(self):
        self.login("editor")
        response = self.client.post(
            self.upload_url() + "?type=text&page=2&from=intake",
            {
                "submission_id": uuid4(),
                "file": SimpleUploadedFile("calls.csv", call_history_csv(), "text/csv"),
            },
        )
        self.assertEqual(response.status_code, 302)
        source_review = self.client.get(response.url)
        back = reverse(
            "core:evidence:create",
            args=[self.case.pk],
            query={"type": "text", "page": "2"},
            fragment="import-records-heading",
        )
        self.assertEqual(source_review.context["back_url"], back)
        self.assertContains(source_review, "Back to Add evidence")
        prepared = self.client.post(
            response.url,
            {"submission_id": uuid4(), "source_label": "Synthetic line"},
        )
        self.assertEqual(self.client.get(prepared.url).context["back_url"], back)
        batch = CallHistoryImport.objects.get()
        process_call_history.call(str(batch.pk), str(batch.attempt_id))
        batch.refresh_from_db()
        review = self.client.get(prepared.url)
        self.assertEqual(review.context["page_obj"].number, 1)
        saved = self.client.post(
            prepared.url,
            {"action": "save", "reviewed_attempt": str(batch.attempt_id)},
        )
        self.assertEqual(self.client.get(saved.url).context["back_url"], back)

    def review_url(self, batch, query=""):
        return (
            reverse("phone:call_history_review", args=[self.case.pk, batch.pk]) + query
        )

    def upload(self, content):
        data = {
            "submission_id": str(uuid4()),
            "file": SimpleUploadedFile("synthetic-calls.csv", content, "text/csv"),
        }
        response = self.client.post(self.upload_url(), data)
        self.assertEqual(response.status_code, 302)
        return response.url

    def prepare(self, content, **choices):
        source_url = self.upload(content)
        data = {
            "submission_id": str(uuid4()),
            "source_label": "Synthetic line",
        }
        response = self.client.post(source_url, data | choices)
        self.assertEqual(response.status_code, 302)
        batch = CallHistoryImport.objects.latest("created_at")
        self.assertRedirects(
            response, self.review_url(batch), fetch_redirect_response=False
        )
        self.assertEqual(
            process_call_history.call(str(batch.pk), str(batch.attempt_id)), "review"
        )
        batch.refresh_from_db()
        return batch

    def choose(self, batch, query="", **choices):
        response = self.client.post(
            self.review_url(batch, query),
            {
                "action": "save",
                "reviewed_attempt": str(batch.attempt_id),
            }
            | choices,
        )
        self.assertEqual(response.status_code, 302)
        batch.refresh_from_db()

    def publish(self, batch, query="", **choices):
        self.choose(batch, query, action="publish", **choices)
        self.choose(batch, "?view=confirm", action="confirm")
        self.assertEqual(
            process_call_history.call(str(batch.pk), str(batch.attempt_id)), "completed"
        )
        batch.refresh_from_db()

    def test_cedar_carrier_roles_raw_values_and_reviewed_links(self):
        self.login("editor")
        self.case.name = "Cedar"
        self.case.save(update_fields=["name"])
        person = Person.objects.create(
            case=self.case, first_name="Cedar caller", phone_number=NUMBER
        )
        batch = self.prepare(
            carrier_csv(
                {},
                {
                    "Date": "2026-10-07 11:20:30",
                    "Calling number": "+12025550100",
                    "Called number": NUMBER,
                    "Direction": "Outgoing",
                },
                {"Date": "2026-10-07 12:20:30", "Direction": "Unknown"},
                {
                    "Date": "2026-10-07 13:20:30",
                    "Calling number": "",
                    "Duration seconds": "0",
                    "IMEI": "",
                },
            )
        )
        review = self.client.get(self.review_url(batch))
        self.assertContains(review, f"View 3 rows for {NUMBER}")
        self.assertEqual(review.context["form"]["group_2"].value(), str(person.pk))
        self.assertFalse(CallPersonLink.objects.exists())
        self.choose(batch, action="publish", group_2=person.pk)
        confirmation = self.client.get(self.review_url(batch, "?view=confirm"))
        self.assertContains(confirmation, "3 with the other party linked")
        self.assertContains(confirmation, "1 with the other party unlinked")
        self.assertContains(confirmation, "The source line is unlinked")
        self.choose(batch, "?view=confirm", action="confirm")
        for _ in range(2):
            self.assertEqual(
                process_call_history.call(str(batch.pk), str(batch.attempt_id)),
                "completed",
            )
        calls = list(PhoneCallEvidence.objects.order_by("import_row__number"))
        self.assertEqual(
            [(c.sender_id, c.recipient_id) for c in calls],
            [(person.pk, None), (None, person.pk), (person.pk, None), (None, None)],
        )
        self.assertEqual(
            [c.import_row.direction for c in calls],
            ["incoming", "outgoing", "unknown", "incoming"],
        )
        self.assertEqual(calls[3].duration.total_seconds(), 0)
        self.assertEqual(calls[3].import_row.raw["IMEI"], "")
        row = calls[0].import_row
        self.assertEqual(row.person_links.get().linked_by, self.users["editor"])
        self.assertEqual(row.raw["Cell"], "")
        self.assertEqual(row.raw["IMSI"], "")
        self.assertEqual(row.identifier, NUMBER)
        self.assertEqual(row.duration.total_seconds(), 90)
        detail = self.client.get(self.url("detail", calls[0], "phone-call"))
        for value in (
            "705-555-0100",
            NUMBER,
            "Duration seconds as supplied",
            "000000000000001",
            "Cedar, West",
            "Investigator links",
            "Cell as supplied",
            "Not recorded",
        ):
            self.assertContains(detail, value)
        self.login("outsider")
        self.assertEqual(self.client.get(self.review_url(batch)).status_code, 404)
        self.assertEqual(
            self.client.get(self.url("detail", calls[0], "phone-call")).status_code, 404
        )

    def test_carrier_unknown_direction_never_reverses_the_reported_parties(self):
        self.login("owner")
        source = Person.objects.create(
            case=self.case, first_name="Line holder", phone_number="+12025550100"
        )
        for name in ("Alex", "Sam"):
            Person.objects.create(case=self.case, first_name=name, phone_number=NUMBER)
        batch = self.prepare(
            carrier_csv(
                {
                    "Calling number": "2025550100",
                    "Called number": NUMBER,
                    "Direction": "Unknown",
                }
            )
        )
        review = self.client.get(self.review_url(batch))
        self.assertContains(review, "Check the unique phone match")
        self.assertContains(review, "Multiple people have this number.")
        self.assertEqual(review.context["form"]["source_person"].value(), "")
        self.publish(batch, source_person=source.pk)
        call = PhoneCallEvidence.objects.get()
        self.assertEqual(call.sender, source)
        self.assertIsNone(call.recipient)
        link = reverse(
            "phone:link_imported_person", args=[self.case.pk, "phone-call", call.pk]
        )
        self.assertContains(self.client.get(link), f"Recipient · {NUMBER}")

    def test_carrier_repeats_require_review_and_keep_the_source_row(self):
        self.login("owner")
        batch = self.prepare(carrier_csv({}, {"Calling number": NUMBER}))
        overlaps = self.client.get(self.review_url(batch, "?view=overlaps"))
        self.assertContains(overlaps, "2 matching rows in this export")
        self.assertContains(overlaps, "synthetic-calls.csv · Row 2")
        blocked = self.client.post(
            self.review_url(batch, "?view=confirm"),
            {
                "action": "confirm",
                "reviewed_attempt": batch.attempt_id,
            },
        )
        self.assertEqual(blocked.status_code, 400)
        self.publish(batch, "?view=overlaps", overlap_keep="skip")
        self.assertEqual(
            list(batch.rows.values_list("disposition", flat=True)),
            ["published", "skipped"],
        )
        later = self.prepare(
            carrier_csv({"Tower": "Another wording"}),
            source_label="",
            source=batch.source_id,
        )
        self.assertEqual(
            later.rows.get().overlap_candidates, [str(batch.rows.first().pk)]
        )
        self.publish(later, "?view=overlaps", overlap_keep="skip")
        self.assertEqual(PhoneCallEvidence.objects.count(), 1)

    def test_carrier_hold_preserves_other_errors_and_checks_each_valid_device(self):
        self.login("owner")
        batch = self.prepare(
            carrier_csv(
                {},
                {"Duration seconds": "-1", "IMEI": "002"},
                {"Date": "2026-10-07 10:25:00", "IMSI": "111"},
                {"Date": "2026-10-07 10:25:00", "IMSI": "222", "Direction": "Outgoing"},
                {"Date": "2026-10-07 10:30:00"},
                {"Date": "2026-10-07 10:30:00", "IMEI": "invalid"},
            )
        )
        rows = list(batch.rows.all())
        for row, reason in zip(
            rows[:4],
            ("Conflicting", "seconds", "Conflicting", "direction"),
            strict=True,
        ):
            self.assertEqual(row.disposition, "held")
            self.assertIn(reason, row.issue)
        self.assertFalse(rows[4].issue)
        self.assertIn("digit", rows[5].issue)
        self.publish(batch)
        self.assertEqual(PhoneCallEvidence.objects.get().import_row_id, rows[4].pk)

    def test_withheld_number_uses_the_reported_carrier_role(self):
        self.login("owner")
        outgoing = {"Calling number": "2025550100", "Called number": ""}
        batch = self.prepare(
            carrier_csv(
                {"Calling number": ""},
                outgoing | {"Direction": "Outgoing"},
                outgoing | {"Date": "2026-10-07 10:30:00", "Direction": "Unknown"},
            )
        )
        self.publish(batch)
        calls = PhoneCallEvidence.objects.order_by("import_row__number")
        self.assertEqual(
            list(calls.values_list("title", flat=True)),
            [
                "Phone call · Unknown caller",
                "Phone call · Unknown recipient",
                "Phone call · Unknown recipient",
            ],
        )

    def test_carrier_conflicts_and_ambiguous_times_hold_both_sides(self):
        self.login("owner")
        batch = self.prepare(
            carrier_csv(
                {},
                {"IMEI": "000000000000002"},
                {"Date": "2026-10-07 10:25:00", "IMSI": "111"},
                {"Date": "2026-10-07 10:25:00", "IMSI": "222"},
                {"Date": "2026-11-01 01:30:00"},
                {"Date": "2026-03-08 02:30:00"},
                {"Direction": "Outgoing"},
                {"Called number": "2025550199"},
                {"IMEI": "unreported"},
                {"Duration seconds": "-1"},
                {"Date": "2026-10-07 10:45:00", "Cell": "Unknown"},
            )
        )
        reasons = list(batch.rows.values_list("issue", flat=True))
        for reason in reasons[:4]:
            self.assertIn("Conflicting", reason)
        for reason, expected in zip(
            reasons[4:],
            (
                "twice",
                "does not exist",
                "direction",
                "exactly one",
                "digit",
                "seconds",
                "",
            ),
            strict=True,
        ):
            self.assertIn(expected, reason)
        self.publish(batch)
        self.assertEqual(
            PhoneCallEvidence.objects.get().import_row.raw["Cell"], "Unknown"
        )
        self.assertEqual(batch.rows.filter(disposition="held").count(), 10)
        mixed = self.prepare(
            carrier_csv({}, {"Source number": NUMBER, "Direction": "Outgoing"}),
            source_label="Mixed lines",
        )
        self.assertEqual(
            mixed.rows.filter(issue__contains="more than one source").count(), 2
        )

    def test_unmatched_calls_publish_and_owner_can_add_an_attributed_link(self):
        self.login("owner")
        self.assertContains(self.client.get(self.url("create")), self.upload_url())
        batch = self.prepare(
            call_history_csv(
                {"Number": ""},
                {"Date": "2025-11-02 01:30:00", "Contact": "Held for ambiguous clock"},
            )
        )
        review = self.client.get(self.review_url(batch, "?view=held"))
        self.assertContains(review, "Held for ambiguous clock")
        self.assertContains(review, "This date occurs twice in the export timezone.")
        self.assertContains(review, "Publish calls")
        self.assertNotContains(review, "Save choices")

        self.login("viewer")
        self.assertEqual(self.client.get(self.upload_url()).status_code, 403)
        response = self.client.get(self.review_url(batch))
        self.assertContains(response, "An owner or editor can choose matches")
        self.assertNotContains(response, "Publish calls")
        self.assertEqual(self.client.post(self.review_url(batch)).status_code, 403)
        self.login("outsider")
        self.assertEqual(self.client.get(self.review_url(batch)).status_code, 404)

        self.login("owner")
        self.publish(batch)
        self.assertContains(
            self.client.get(self.review_url(batch)),
            "1 published · 0 skipped · 1 held for review",
        )
        call = PhoneCallEvidence.objects.get()
        self.assertIsNone(call.sender_id)
        self.assertIsNone(call.recipient_id)
        link = reverse(
            "phone:link_imported_person", args=[self.case.pk, "phone-call", call.pk]
        )
        self.assertContains(self.client.get(link), "Link a person to the call")
        previous_sha256 = call.sha256
        outsider = Person.objects.create(
            case=self.other_case, first_name="Other person"
        )
        self.assertEqual(
            self.client.post(
                link, {"role": "sender", "person": outsider.pk}
            ).status_code,
            400,
        )
        response = self.client.post(link, {"role": "sender", "person": self.person.pk})
        self.assertRedirects(
            response,
            self.url("detail", call, "phone-call"),
            fetch_redirect_response=False,
        )
        call.refresh_from_db()
        self.assertEqual(call.sender_id, self.person.pk)
        self.assertEqual(call.sha256, previous_sha256)
        self.assertEqual(
            CallPersonLink.objects.get(row=call.import_row).linked_by,
            self.users["owner"],
        )

    def test_same_name_choices_use_contact_details_for_this_case_only(self):
        self.login("editor")
        person = self.person
        other = Person.objects.create(
            case=self.case, first_name=person.first_name, email="name@example.com"
        )
        Person.objects.create(
            case=self.other_case,
            first_name=person.first_name,
            email="foreign@example.com",
        )
        batch = self.prepare(call_history_csv())
        response = self.client.get(self.review_url(batch))
        labels = dict(response.context["form"].fields["source_person"].choices)
        self.assertNotEqual(labels[str(person.pk)], labels[str(other.pk)])
        self.assertIn("name@example.com", labels[str(other.pk)])
        self.assertNotContains(response, "foreign@example.com")
        self.assertContains(
            response, "Publishing includes 1 eligible row across all pages"
        )

    def test_review_suggests_unique_case_phone_and_keeps_unlinked_choice(self):
        self.login("editor")
        saved_number = "(705) 555-0100"
        self.person.phone_number = saved_number
        self.person.save(update_fields=("phone_number",))
        CaseMembership.objects.create(case=self.other_case, user=self.users["editor"])
        Person.objects.create(case=self.other_case, phone_number=NUMBER)
        for phone_number in (
            "705-555-0101",
            "1 (705) 555-0101",
            "705-555-0102 ext. 99",
        ):
            Person.objects.create(case=self.case, phone_number=phone_number)

        alternate = "1 705.555.0100"
        unmatched = ("+17055550101", "+17055550102", "+447055550100")
        batch = self.prepare(
            call_history_csv(
                *({"Number": number} for number in (NUMBER, alternate, *unmatched))
            )
        )
        response = self.client.get(self.review_url(batch))
        fields = {
            group["identifier"]: field
            for group, field in (
                response.context["automatic_groups"]
                + response.context["unmatched_groups"]
            )
        }
        person_id = str(self.person.pk)
        self.assertEqual(fields[NUMBER].value(), person_id)
        self.assertEqual(fields[alternate].value(), person_id)
        for number in unmatched:
            with self.subTest(number=number):
                self.assertFalse(fields[number].value())

        self.choose(
            batch, **{fields[NUMBER].name: person_id, fields[alternate].name: ""}
        )
        response = self.client.get(self.review_url(batch))
        self.assertFalse(response.context["form"][fields[alternate].name].value())
        self.publish(batch, "?view=rows")

        calls = PhoneCallEvidence.objects.filter(
            import_row__batch=batch
        ).select_related("import_row")
        self.assertEqual(
            {call.import_row.raw["Number"]: call.sender_id for call in calls},
            {NUMBER: self.person.pk, alternate: None, **dict.fromkeys(unmatched)},
        )
        self.person.refresh_from_db()
        self.assertEqual(self.person.phone_number, saved_number)

    def test_remaining_suggestions_preserve_corrections_unlinked_and_row_exceptions(
        self,
    ):
        self.login("editor")
        numbers = [f"+1705555{line:04d}" for line in range(100, 126)]
        for number in numbers:
            Person.objects.create(case=self.case, phone_number=number)
        batch = self.prepare(call_history_csv(*({"Number": n} for n in numbers)))
        url = self.review_url(batch)
        first = self.client.get(url)
        self.assertContains(first, "26 unique suggestions")
        fields = {
            field.name: field.value() for _, field in first.context["automatic_groups"]
        }
        self.choose(batch, action="publish", **fields)
        preview = self.client.get(url + "?view=confirm")
        self.assertContains(preview, "25 with the other party linked")
        self.assertContains(preview, "1 with the other party unlinked")
        self.assertFalse(PhoneCallEvidence.objects.exists())
        self.choose(batch, group_2=self.person.pk, group_3="")
        self.choose(batch, "?view=rows", person_4="")
        second = self.client.get(url + "?page=2")
        self.assertContains(second, "1 unique suggestion")
        revision = second.context["match_summary"]["revision"]
        self.choose(batch, "?page=2", action="apply", matches_revision=revision)
        preview = self.client.get(url + "?view=confirm")
        self.assertContains(preview, "24 with the other party linked")
        self.assertContains(preview, "2 with the other party unlinked")
        self.publish(batch)
        calls = PhoneCallEvidence.objects.filter(import_row__batch=batch)
        self.assertEqual(calls.filter(sender__isnull=False).count(), 24)
        self.assertEqual(calls.get(import_row__number=2).sender, self.person)
        self.assertEqual(
            calls.get(import_row__number=27).sender.phone_number, numbers[-1]
        )

    def test_remaining_matches_reject_changed_phone_mapping(self):
        self.login("editor")
        self.person.phone_number = NUMBER
        self.person.save(update_fields=("phone_number",))
        batch = self.prepare(call_history_csv())
        url = self.review_url(batch)
        review = self.client.get(url)
        revision = review.context["match_summary"]["revision"]
        self.assertContains(review, f'name="matches_revision" value="{revision}"')
        _, field = review.context["automatic_groups"][0]
        self.assertEqual(field.value(), str(self.person.pk))
        Person.objects.create(case=self.case, phone_number=NUMBER)
        for action in ("save", "publish", "apply"):
            with self.subTest(action=action):
                rejected = self.client.post(
                    url,
                    {
                        "action": action,
                        "matches_revision": revision,
                        "reviewed_attempt": batch.attempt_id,
                        field.name: field.value(),
                    },
                )
                self.assertContains(rejected, "Phone matches changed", status_code=400)
                self.assertContains(rejected, "1 ambiguous", status_code=400)
                self.assertFalse(rejected.context["form"][field.name].value())
                batch.refresh_from_db()
                self.assertNotIn("group_people", batch.selection)
                self.assertEqual(batch.status, "review")

    def test_pending_blank_is_not_saved_when_a_new_suggestion_appears(self):
        self.login("editor")
        batch = self.prepare(call_history_csv())
        url = self.review_url(batch)
        review = self.client.get(url)
        revision = review.context["match_summary"]["revision"]
        self.assertContains(review, f'name="matches_revision" value="{revision}"')
        _, field = review.context["unmatched_groups"][0]
        self.assertFalse(field.value())
        person = Person.objects.create(case=self.case, phone_number=NUMBER)
        for action in ("save", "publish"):
            with self.subTest(action=action):
                rejected = self.client.post(
                    url,
                    {
                        "action": action,
                        "matches_revision": revision,
                        "reviewed_attempt": batch.attempt_id,
                        field.name: "",
                    },
                )
                self.assertContains(rejected, "Phone matches changed", status_code=400)
                self.assertEqual(
                    rejected.context["form"][field.name].value(), str(person.pk)
                )
                batch.refresh_from_db()
                self.assertNotIn("group_people", batch.selection)
                self.assertEqual(batch.status, "review")

    def test_changed_suggestion_requires_fresh_review_before_and_after_queueing(self):
        self.login("editor")
        self.person.phone_number = NUMBER
        self.person.save(update_fields=["phone_number"])
        batch = self.prepare(call_history_csv())
        url = self.review_url(batch)
        for queued in (False, True):
            revision = self.client.get(url).context["match_summary"]["revision"]
            self.choose(batch, action="apply", matches_revision=revision)
            self.choose(batch, action="publish")
            if queued:
                self.choose(batch, "?view=confirm", action="confirm")
            extra = Person.objects.create(case=self.case, phone_number=NUMBER)
            if queued:
                self.assertEqual(
                    process_call_history.call(str(batch.pk), str(batch.attempt_id)),
                    "review",
                )
                batch.refresh_from_db()
            else:
                self.choose(batch, "?view=confirm", action="confirm")
            self.assertEqual(batch.status, "review")
            self.assertEqual(batch.error, "matches_changed")
            self.assertNotIn(NUMBER, batch.selection["group_people"])
            self.assertFalse(PhoneCallEvidence.objects.exists())
            extra.delete()

    def test_review_prioritizes_automatic_matches_and_ranks_remaining_groups(self):
        self.login("editor")
        matched = "+17055550199"
        unmatched = [f"+1705555{line:04d}" for line in range(100, 126)]
        most_common = unmatched[-1]
        Person.objects.create(case=self.case, phone_number=matched)
        batch = self.prepare(
            call_history_csv(
                *(
                    {"Number": number}
                    for number in (*unmatched, matched, most_common, most_common)
                )
            )
        )

        first_page = self.client.get(self.review_url(batch))
        automatic_groups = first_page.context["automatic_groups"]
        unmatched_groups = first_page.context["unmatched_groups"]
        self.assertEqual(
            [group["identifier"] for group, _ in automatic_groups], [matched]
        )
        self.assertEqual(unmatched_groups[0][0]["call_count"], 3)
        expected_unmatched_order = [most_common, *unmatched[:-1]]
        self.assertEqual(
            [group["identifier"] for group, _ in unmatched_groups],
            expected_unmatched_order[:24],
        )
        second_page = self.client.get(self.review_url(batch, "?page=2"))
        self.assertEqual(second_page.context["automatic_groups"], [])
        self.assertEqual(
            [
                group["identifier"]
                for group, _ in second_page.context["unmatched_groups"]
            ],
            expected_unmatched_order[24:],
        )

        Person.objects.create(case=self.case, phone_number=expected_unmatched_order[24])
        moved_group, moved_field = unmatched_groups[-1]
        self.assertNotIn(
            moved_field.name,
            self.client.get(self.review_url(batch)).context["form"].fields,
        )
        self.choose(batch, **{moved_field.name: self.person.pk})
        self.assertEqual(
            batch.selection["group_people"],
            {moved_group["identifier"]: str(self.person.pk)},
        )

    def test_review_refuses_unknown_or_over_limit_groups_and_restores_suggestions(self):
        self.login("editor")
        self.person.phone_number = NUMBER
        self.person.save(update_fields=("phone_number",))
        extra_numbers = [f"+1705555{line:04d}" for line in range(101, 126)]
        batch = self.prepare(
            call_history_csv(
                *({"Number": number} for number in (NUMBER, *extra_numbers))
            )
        )
        url = self.review_url(batch)
        first = self.client.get(url)
        second = self.client.get(self.review_url(batch, "?page=2"))
        match = first.context["automatic_groups"][0][1]
        all_names = [
            name
            for response in (first, second)
            for name in response.context["form"].fields
            if name.startswith("group_")
        ]
        previous_selection = batch.selection
        previous_attempt = batch.attempt_id
        for names in ([match.name, "group_9999"], all_names):
            with self.subTest(groups=len(names)):
                rejected = self.client.post(
                    url,
                    {
                        "action": "publish",
                        "reviewed_attempt": previous_attempt,
                        **dict.fromkeys(names, ""),
                    },
                )
                self.assertContains(rejected, "Person matches changed", status_code=400)
                refreshed = rejected.context["form"]
                self.assertFalse(refreshed.is_bound)
                self.assertEqual(refreshed[match.name].value(), str(self.person.pk))
                batch.refresh_from_db()
                self.assertEqual(batch.selection, previous_selection)
                self.assertEqual(batch.attempt_id, previous_attempt)

    def test_group_choices_and_overlaps_allow_individual_exceptions(self):
        self.login("editor")
        prior = self.prepare(call_history_csv())
        self.publish(prior)
        batch = self.prepare(
            call_history_csv({}, {"Date": "2025-02-10 15:31:00"}),
            source_label="",
            source=prior.source_id,
        )
        grouped = self.client.get(self.review_url(batch))
        self.assertContains(grouped, "?view=rows&amp;group=2")
        self.assertNotContains(grouped, "identifier=")
        self.assertContains(grouped, "Review possible overlaps before publishing")
        self.assertNotContains(grouped, ">Publish calls</button>")
        attempted = self.client.post(
            self.review_url(batch),
            {"action": "publish", "reviewed_attempt": str(batch.attempt_id)},
        )
        self.assertContains(
            attempted, "Choose how to handle possible overlaps", status_code=400
        )
        overlap_url = self.review_url(batch, "?view=overlaps")
        overlaps = self.client.get(overlap_url)
        self.assertContains(
            overlaps, '<option value="" selected>Choose how to handle overlaps</option>'
        )
        self.assertContains(
            overlaps, "1 matching row in this export and 1 in earlier exports."
        )
        self.assertContains(overlaps, f"{self.review_url(prior)}?view=rows")

        _, match_field = grouped.context["unmatched_groups"][0]
        self.choose(batch, **{match_field.name: self.person.pk})
        self.choose(batch, "?view=rows&group=2", person_2="")
        self.publish(batch, "?view=overlaps", overlap_keep="skip", overlap_2="keep")
        calls = PhoneCallEvidence.objects.filter(import_row__batch=batch).order_by(
            "import_row__number"
        )
        self.assertEqual(
            list(calls.values_list("sender_id", flat=True)), [None, self.person.pk]
        )

    def test_retained_document_route_is_scoped_and_can_continue_the_review(self):
        self.login("owner")
        batch = self.prepare(call_history_csv())
        source_url = self.url("detail", batch.document, "document")
        source = self.client.get(source_url)
        self.assertContains(source, self.review_url(batch))
        self.assertContains(source, f"{self.upload_url()}?document={batch.document_id}")
        setup_url = f"{self.upload_url()}?document={batch.document_id}"
        setup = self.client.get(setup_url)
        self.assertContains(setup, "Review call history source")
        self.assertContains(setup, batch.document.original_filename)
        self.assertNotContains(setup, 'type="file"')
        processing = self.client.get(
            reverse("core:analysis:processing", args=[self.case.pk])
        )
        self.assertContains(processing, "Review call import")
        self.assertEqual(
            [item.pk for item in processing.context["call_reviews"]], [batch.pk]
        )
        self.assertContains(processing, self.review_url(batch))
        self.login("outsider")
        self.assertEqual(self.client.get(setup_url).status_code, 404)

    def test_new_upload_has_only_csv_and_uses_account_timezone_by_default(self):
        owner = self.users["owner"]
        owner.timezone = "America/Vancouver"
        owner.save(update_fields=("timezone",))
        self.login("owner")
        upload = self.client.get(self.upload_url())
        self.assertContains(upload, 'type="file"', count=1)
        for field in (
            "document",
            "timezone",
            "confirm_timezone",
            "source",
            "source_label",
        ):
            self.assertNotContains(upload, f'name="{field}"')

        source_url = self.upload(call_history_csv())
        self.assertFalse(CallHistoryImport.objects.exists())
        self.assertContains(self.client.get(source_url), "America/Vancouver")
        response = self.client.post(
            source_url, {"submission_id": str(uuid4()), "source_label": "Work phone"}
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CallHistoryImport.objects.get().timezone, "America/Vancouver")

    def test_source_review_can_confirm_a_different_export_timezone(self):
        self.login("owner")
        batch = self.prepare(call_history_csv(), timezone="America/Halifax")
        self.assertEqual(batch.timezone, "America/Halifax")

    def test_header_only_export_shows_review_without_a_publish_action(self):
        self.login("owner")
        batch = self.prepare((",".join(HEADERS) + "\n").encode())
        review = self.client.get(self.review_url(batch, "?view=overlaps"))
        self.assertContains(review, "No calls are ready to publish.")
        self.assertNotContains(review, "Publish calls")
