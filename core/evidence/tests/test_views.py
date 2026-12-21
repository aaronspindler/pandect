import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections, connection
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from cases.models import Case, CaseMembership
from core.case_search.tests.fixtures import indexed
from core.evidence.citation_navigation import citation_link
from core.evidence.responses import DownloadBusy
from core.evidence.types import FILE_KINDS, KIND_LABELS, KINDS, LOCATION_KINDS
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from geo.models import VehicleLocationEvidence
from people.models import Person
from phone.models import (
    CallEvidenceAttachment,
    CommunicationContext,
    PhoneCallEvidence,
    TextMessageEvidence,
)
from text.models import TextEvidence
from vehicle.models import Vehicle


class EvidenceViewTests(EvidenceViewTestMixin, TestCase):
    def test_document_reader_suggests_only_matching_message_imports(self):
        self.login("owner")
        for filename, expected in (
            ("messages.CSV", "CSV"),
            ("export.htm", "HTML"),
            ("report.pdf", ""),
            ("movie.mp4", ""),
        ):
            with self.subTest(filename=filename):
                document = DocumentEvidence.objects.create(
                    case=self.case,
                    uploaded_by=self.case.owner,
                    title=filename,
                    file=ContentFile(b"synthetic", name=filename),
                )
                response = self.client.get(self.url("detail", document, "document"))
                self.assertContains(response, "<summary>Other imports</summary>")
                before, after = response.content.decode().split(
                    "<summary>Other imports</summary>"
                )
                for extension in ("CSV", "HTML"):
                    label = f"Import message {extension}"
                    self.assertEqual(label in before, expected == extension)
                    self.assertEqual(label in after, expected != extension)

    def test_busy_download_offers_the_original_route_and_reader(self):
        self.login("viewer")
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Private source",
            file=ContentFile(b"synthetic", name="export.csv"),
        )
        url = self.url("download", document, "document")
        with patch("core.evidence.responses.private_file", side_effect=DownloadBusy):
            response = self.client.get(url)
            self.assertContains(response, "Downloads are busy", status_code=429)
            self.assertContains(response, f'href="{url}"', status_code=429)
            self.assertContains(
                response, self.url("detail", document, "document"), status_code=429
            )
            self.assertNotContains(response, "could not be saved", status_code=429)
            self.assertEqual(response["Retry-After"], "60")
            json = self.client.get(url, headers={"Accept": "application/json"})
            self.assertEqual(json.status_code, 429)
            self.assertEqual(json.json()["code"], "download_busy")

    def test_vehicle_location_preselection_uses_only_current_case_choices(self):
        foreign = Vehicle.objects.create(
            case=self.other_case, model="Private foreign vehicle"
        )
        self.login("editor")
        for value in (str(self.vehicle.pk), str(foreign.pk), "invalid"):
            with self.subTest(vehicle=value):
                response = self.client.get(
                    self.url("create"),
                    {"kind": "vehicle-location", "vehicle": value},
                )
                self.assertEqual(response.status_code, 200)
                widget = str(response.context["form"]["vehicle"])
                if value == str(self.vehicle.pk):
                    self.assertIn(f'<option value="{value}" selected>', widget)
                else:
                    self.assertNotIn(f'value="{value}"', widget)
                self.assertNotIn("Private foreign vehicle", widget)

    def test_message_rows_show_excerpt_sender_and_local_time_in_separate_fields(self):
        message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Imported message · row 12",
            sender=self.person,
            recipient=self.person,
            body="  Meet at the harbour.\r\nBring the file.  ",
            occurred_at=datetime(2026, 11, 16, 14, 30, tzinfo=UTC),
        )
        original = (message.title, message.body, message.sha256, message.edited_at)
        snippet = "Meet at the harbour. Bring the file."
        local_time = "16 Nov 2026, 09:30:00 EST"
        reader_label = f"{snippet} · Synthetic person · {local_time}"
        self.client.cookies["pandect_timezone"] = "America/Toronto"
        for role in ("owner", "editor", "viewer"):
            self.login(role)
            with self.subTest(role=role):
                response = self.client.get(self.url("list"))
                row = response.context["rows"][0]
                self.assertEqual(row["title"], snippet)
                self.assertEqual(row["details_label"], "Sender")
                self.assertEqual(row["details_value"], "Synthetic person")
                self.assertContains(response, snippet)
                self.assertContains(response, local_time)
                self.assertNotContains(response, reader_label)
                detail = self.client.get(
                    self.url("detail", message, kind="text-message")
                )
                self.assertContains(
                    detail, f'<h1 id="original-title">{reader_label}</h1>', html=True
                )
                self.assertContains(detail, "Saved title")
                self.assertContains(detail, message.title)
        message.refresh_from_db()
        self.assertEqual(
            (message.title, message.body, message.sha256, message.edited_at), original
        )

    def test_message_excerpts_are_bounded_and_escaped(self):
        body = "<script>untrusted</script>\n" + "x" * 120 + " original ending"
        message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Individually retained message",
            sender=self.person,
            recipient=self.person,
            body=body,
        )
        self.login("viewer")
        response = self.client.get(self.url("list"))
        snippet = " ".join(body[:80].split()) + "…"
        self.assertEqual(response.context["rows"][0]["title"], snippet)
        self.assertContains(response, "Time not recorded")
        self.assertNotContains(response, "<script>untrusted</script>")
        self.assertNotContains(response, "original ending")
        detail = self.client.get(self.url("detail", message, kind="text-message"))
        self.assertEqual(
            detail.context["display_title"],
            f"{snippet} · Synthetic person · Time not recorded",
        )
        self.assertContains(detail, "original ending")
        self.assertNotContains(detail, "<script>untrusted</script>")

    def test_message_labels_load_only_the_current_page_with_one_bounded_query(self):
        for number in range(27):
            TextMessageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                title=f"Imported message · row {number}",
                sender=self.person,
                recipient=self.person,
                body=f"Message {number} " + "x" * 1000,
            )
        foreign_person = Person.objects.create(
            case=self.other_case, first_name="Private sender"
        )
        TextMessageEvidence.objects.create(
            case=self.other_case,
            uploaded_by=self.users["outsider"],
            title="Private message title",
            sender=foreign_person,
            recipient=foreign_person,
            body="Private body",
        )
        self.login("viewer")
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.url("list"))
        self.assertEqual(len(response.context["rows"]), 25)
        self.assertEqual(response.context["page_obj"].paginator.count, 27)
        self.assertNotContains(response, "Private sender")
        self.assertNotContains(response, "Private body")
        label_queries = [
            query["sql"] for query in queries if 'AS "label_body"' in query["sql"]
        ]
        self.assertEqual(len(label_queries), 1)
        self.assertIn("SUBSTRING", label_queries[0])
        self.assertIn(", 1, 81)", label_queries[0])
        self.assertEqual(label_queries[0].count('"body"'), 1)
        second = self.client.get(self.url("list"), {"page": 2})
        self.assertEqual(len(second.context["rows"]), 2)

    def test_mixed_evidence_table_shows_type_details_and_source_time_roles(self):
        event = datetime(2026, 11, 18, 14, 24, 40, tzinfo=UTC)
        collected = event + timedelta(days=1)
        parties = {"sender": self.person, "recipient": self.person}
        call = parties | {"occurred_at": event}
        recipient = Person.objects.create(case=self.case, first_name="Sample recipient")
        place = {"address": "8 Alder Lane", "observed_at": event}
        fixtures = {
            "text-message": (
                call | {"body": "A retained message."},
                "Sender",
                "Synthetic person",
                "Message time",
            ),
            "phone-call": (
                call | {"recipient": recipient},
                "Participants",
                "Synthetic person, Sample recipient",
                "Call time",
            ),
            "facetime": (
                parties,
                "Participants",
                "Synthetic person",
                "Call time",
            ),
            "location": (place, "Address", "8 Alder Lane", "Observed"),
            "person-location": (
                place | {"person": self.person},
                "Linked person",
                "Synthetic person",
                "Observed",
            ),
            "vehicle-location": (
                place | {"vehicle": self.vehicle},
                "Vehicle",
                str(self.vehicle),
                "Observed",
            ),
            "image": (
                {"file": ContentFile(b"Image", name="entrance.png")},
                "Original file",
                "entrance.png",
                "Collected",
            ),
            "document": (
                {"file": ContentFile(b"Document", name="receipt.pdf")},
                "Original file",
                "receipt.pdf",
                "Collected",
            ),
            "audio": (
                {
                    "file": ContentFile(b"Audio", name="call.wav"),
                    "duration": timedelta(),
                },
                "Duration",
                "0:00:00",
                "Collected",
            ),
            "text": (
                {"body": "Interview material.", "source": "Gatehouse interview"},
                "Source",
                "Gatehouse interview",
                "Collected",
            ),
        }
        self.assertEqual(fixtures.keys(), KINDS.keys())
        for kind, (fields, _, _, _) in fixtures.items():
            KINDS[kind].objects.create(
                case=self.case,
                uploaded_by=self.case.owner,
                title=f"Sample {kind}",
                collected_at=collected,
                **fields,
            )
        self.login("viewer")
        response = self.client.get(self.url("list"))
        for header in ("Evidence", "Type", "Details", "Date and time"):
            self.assertContains(
                response,
                f'<th scope="col" role="columnheader">{header}</th>',
                html=True,
            )
        self.assertContains(response, "Time not recorded", count=1)
        rows = {row["kind"]: row for row in response.context["rows"]}
        self.assertEqual(rows.keys(), fixtures.keys())
        for kind, (_, details_label, details_value, time_label) in fixtures.items():
            with self.subTest(kind=kind):
                row = rows[kind]
                self.assertEqual(row["details_label"], details_label)
                self.assertEqual(row["details_value"], details_value)
                self.assertEqual(row["time_label"], time_label)
                expected_time = collected if time_label == "Collected" else event
                if kind == "facetime":
                    expected_time = None
                self.assertEqual(row["time_value"], expected_time)

    def test_bulk_page_requires_current_case_edit_access(self):
        self.assertEqual(self.client.get(self.url("bulk_create")).status_code, 302)
        self.assertEqual(self.client.get(self.url("create")).status_code, 302)
        for role, status in (
            ("owner", 200),
            ("editor", 200),
            ("viewer", 403),
            ("outsider", 404),
        ):
            self.login(role)
            with self.subTest(role=role):
                response = self.client.get(self.url("bulk_create"))
                if status == 200:
                    self.assertRedirects(response, self.url("create"))
                else:
                    self.assertEqual(response.status_code, status)
                intake = self.client.get(self.url("create"))
                self.assertEqual(intake.status_code, status)
                collection = self.client.get(self.url("list"))
                if status == 200:
                    self.assertContains(collection, self.url("create"))
                    self.assertTemplateUsed(intake, "core/evidence/bulk_form.html")
                    self.assertContains(intake, "data-bulk-upload")
                    self.assertContains(intake, "Shared source details")
                    self.assertContains(intake, self.url("create"))
                    directives = intake["Cache-Control"].split(", ")
                    self.assertIn("private", directives)
                    self.assertIn("no-store", directives)
                elif role == "viewer":
                    self.assertNotContains(collection, self.url("bulk_create"))
        self.login("editor")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        self.assertEqual(self.client.get(self.url("bulk_create")).status_code, 404)
        self.assertEqual(self.client.get(self.url("create")).status_code, 404)
        self.users["outsider"].is_superuser = True
        self.users["outsider"].save()
        self.login("outsider")
        self.assertEqual(self.client.get(self.url("bulk_create")).status_code, 404)
        self.assertEqual(self.client.get(self.url("create")).status_code, 404)

    def test_bulk_page_rejects_unverified_users_and_writes(self):
        self.login("owner")
        self.assertEqual(
            self.client.post(self.url("bulk_create"), self.payload()).status_code, 405
        )
        EmailAddress.objects.filter(user=self.users["owner"]).update(verified=False)
        self.assertEqual(self.client.get(self.url("bulk_create")).status_code, 302)
        self.assertEqual(self.client.get(self.url("create")).status_code, 302)
        self.assertEqual(TextEvidence.objects.count(), 0)

    @override_settings(PANDECT_MAX_BATCH_FILES=3, PANDECT_MAX_FILE_BYTES=4096)
    def test_bulk_page_displays_configured_limits_and_single_file_fallback(self):
        self.login("editor")
        response = self.client.get(self.url("create"))
        self.assertContains(response, 'data-max-batch-files="3"')
        self.assertContains(response, 'data-max-file-bytes="4096"')
        self.assertContains(
            response,
            f'href="{self.url("create")}?kind=document">Upload one file',
        )
        self.assertContains(response, f'href="{self.url("create")}?kind=text"')
        self.assertCountEqual(
            [kind for kind, _ in response.context["manual_kinds"]],
            set(KINDS) - set(FILE_KINDS) - {"text"},
        )
        fallback = self.client.get(self.url("create"), {"kind": "document"})
        self.assertTemplateUsed(fallback, "core/evidence/form.html")
        self.assertEqual(fallback.context["kind"], "document")
        self.assertContains(fallback, 'id="id_file"')
        self.assertNotContains(fallback, "data-bulk-upload")

    def test_create_all_types_for_owner_and_editor_preserves_originals(self):
        for role in ("owner", "editor"):
            self.login(role)
            for kind, model in KINDS.items():
                with self.subTest(role=role, kind=kind):
                    data = self.payload(kind)
                    if kind in FILE_KINDS:
                        data["file"] = SimpleUploadedFile(
                            "original.bin", f"{role}-{kind} original\x00\r\n".encode()
                        )
                    elif kind == "text":
                        data["body"] += role
                    original = (
                        data["body"].encode()
                        if kind == "text"
                        else bytes(data["file"].read())
                        if kind in FILE_KINDS
                        else None
                    )
                    if kind in FILE_KINDS:
                        data["file"].seek(0)
                    response = self.client.post(
                        self.url("create"), data, HTTP_ACCEPT="application/json"
                    )
                    self.assertEqual(response.status_code, 201, response.content)
                    item = model.objects.get(pk=response.json()["id"])
                    self.assertEqual(item.uploaded_by, self.users[role])
                    self.assertEqual(item.case, self.case)
                    self.assertEqual(item.description, "")
                    self.assertEqual(item.source, "Synthetic witness")
                    self.assertEqual(item.source_description, "Synthetic source")
                    if original is not None:
                        self.assertEqual(
                            item.sha256, hashlib.sha256(original).hexdigest()
                        )
                    if kind == "text":
                        self.assertEqual(item.body, data["body"])
                    elif kind in FILE_KINDS:
                        self.assertEqual(item.file.read(), original)
                    elif kind in LOCATION_KINDS:
                        self.assertEqual(item.address, data["address"])
                    else:
                        self.assertEqual(item.sender_id, self.person.pk)
                        self.assertEqual(item.recipient_id, self.person.pk)

    def test_ordinary_html_forms_and_download_work_for_every_type(self):
        self.login("owner")
        for kind in KINDS:
            with self.subTest(kind=kind):
                form = self.client.get(self.url("create") + f"?kind={kind}")
                self.assertTemplateUsed(form, "core/evidence/form.html")
                self.assertEqual(form.context["kind"], kind)
                self.assertContains(form, "submission_id")
                response = self.client.post(self.url("create"), self.payload(kind))
                self.assertEqual(response.status_code, 302)
                detail = self.client.get(response["Location"])
                self.assertEqual(detail.status_code, 200)
                item = detail.context["item"]
                self.assertContains(detail, "New source")
                self.assertContains(detail, 'id="evidence-findings-heading"')
                self.assertContains(detail, 'id="evidence-details-heading"')
                self.assertNotContains(detail, 'aria-label="Evidence sections"')
                self.assertContains(detail, "Synthetic witness")
                self.assertContains(detail, "Synthetic source")
                self.assertContains(detail, item.sha256)
                if kind == "text":
                    self.assertContains(detail, "Original café")
                elif kind in FILE_KINDS:
                    self.assertContains(detail, "original.bin")
                elif kind in LOCATION_KINDS:
                    self.assertContains(detail, "Synthetic harbour office")
                else:
                    self.assertContains(detail, "Synthetic person")
                cache_directives = detail["Cache-Control"].split(", ")
                self.assertIn("private", cache_directives)
                self.assertIn("no-store", cache_directives)

    def test_intake_returns_to_the_same_case_collection_and_selection(self):
        self.login("editor")
        original = self.text()
        source = self.url("detail", original)
        filters = {"type": "text", "page": "2"}
        origin = {
            **filters,
            "from_kind": "text",
            "from_evidence": str(original.pk),
            "next": "https://example.com/",
        }
        intake = self.client.get(self.url("create"), origin)
        cancel = f"{source}?type=text&page=2#evidence-reader"
        self.assertEqual(intake.context["cancel_url"], cancel)
        self.assertNotIn("next", intake.context["intake_url"])
        manual = self.client.get(self.url("create"), {**origin, "kind": "text"})
        self.assertEqual(manual.context["cancel_url"], cancel)
        alternate = reverse(
            "core:evidence:create",
            args=[self.case.pk],
            query={
                **filters,
                "from_kind": "text",
                "from_evidence": original.pk,
                "kind": "document",
            },
        )
        self.assertContains(manual, alternate.replace("&", "&amp;"))
        self.assertEqual(self.client.get(alternate).context["cancel_url"], cancel)
        intake_parameters = {
            key: value for key, value in origin.items() if key != "next"
        }
        return_to_intake = reverse(
            "core:evidence:create",
            args=[self.case.pk],
            query=intake_parameters,
            fragment="import-records-heading",
        )
        for route in (
            "geo:vehicle_import_upload",
            "phone:imessage_upload",
            "phone:imessage_html_upload",
            "phone:screenshot_upload",
            "phone:call_history_upload",
        ):
            with self.subTest(route=route):
                upload = reverse(
                    route,
                    args=[self.case.pk],
                    query=intake_parameters | {"from": "intake"},
                )
                self.assertContains(intake, f'href="{upload.replace("&", "&amp;")}"')
                self.assertEqual(
                    self.client.get(upload).context["back_url"], return_to_intake
                )
        self.assertEqual(
            self.client.get(return_to_intake).context["cancel_url"], cancel
        )
        query = "type=text&page=2"
        saved = self.client.post(f"{self.url('create')}?{query}", self.payload("text"))
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(urlsplit(saved["Location"]).query, query)
        reader = self.client.get(saved["Location"])
        self.assertEqual(reader.context["list_url"], f"{self.url('list')}?{query}")

    def test_viewer_and_unrelated_users_cannot_mutate(self):
        item = self.text()
        for role, status in (("viewer", 403), ("outsider", 404)):
            self.login(role)
            with self.subTest(role=role):
                self.assertEqual(
                    self.client.post(
                        self.url("create"),
                        self.payload(),
                        HTTP_ACCEPT="application/json",
                    ).status_code,
                    status,
                )
                self.assertEqual(
                    self.client.post(self.url("edit", item), {}).status_code, status
                )
                self.assertEqual(
                    self.client.post(self.url("archive", item)).status_code, status
                )
        self.assertEqual(TextEvidence.objects.count(), 1)

    def test_viewer_reads_archived_original_and_text_is_escaped(self):
        item = self.text()
        item.body = "<script>alert('untrusted')</script>"
        # A separate original records changed content, never replacement.
        item = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Untrusted text",
            body=item.body,
        )
        self.login("editor")
        self.client.post(self.url("archive", item))
        self.login("viewer")
        response = self.client.get(self.url("detail", item))
        self.assertContains(response, "&lt;script&gt;")
        self.assertNotContains(response, "<script>alert")
        download = self.client.get(self.url("download", item))
        self.assertEqual(download.content, item.body.encode())
        self.assertEqual(download["Content-Type"], "application/octet-stream")
        self.assertEqual(
            download["Content-Disposition"],
            f'attachment; filename="evidence-{item.pk}.txt"',
        )
        self.assertEqual(download["X-Content-Type-Options"], "nosniff")

    def test_direct_object_download_and_search_are_case_scoped(self):
        item = self.text()
        self.login("outsider")
        for name in ("detail", "download", "edit"):
            self.assertEqual(self.client.get(self.url(name, item)).status_code, 404)
            self.assertEqual(
                self.client.get(self.url(name, item, case=self.other_case)).status_code,
                404,
            )
        self.login("owner")
        with indexed(self.case, [("original", "text", item.pk)]):
            response = self.client.get(self.url("list"), {"q": "Interview"})
        self.assertContains(response, "Interview notes")
        self.assertNotContains(response, "Other case")
        self.users["outsider"].is_superuser = True
        self.users["outsider"].save()
        self.login("outsider")
        self.assertEqual(self.client.get(self.url("detail", item)).status_code, 404)

    def test_idempotent_retry_after_success_and_archive_returns_same_record(self):
        self.login("editor")
        data = self.payload()
        first = self.client.post(
            self.url("create"), data, HTTP_ACCEPT="application/json"
        )
        item = TextEvidence.objects.get(pk=first.json()["id"])
        self.client.post(self.url("archive", item))
        retry = self.client.post(
            self.url("create"), data, HTTP_ACCEPT="application/json"
        )
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json()["id"], first.json()["id"])
        self.assertEqual(TextEvidence.objects.count(), 1)
        item.refresh_from_db()
        self.assertTrue(item.is_archived)

    def test_retry_rejects_changed_original(self):
        self.login("editor")
        data = self.payload()
        first = self.client.post(
            self.url("create"), data, HTTP_ACCEPT="application/json"
        )
        self.assertEqual(first.status_code, 201)
        changed = self.client.post(
            self.url("create"),
            data | {"body": "Different synthetic material"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(changed.json()["code"], "submission_conflict")
        item = TextEvidence.objects.get(pk=first.json()["id"])
        self.assertEqual(item.body, data["body"])
        self.assertEqual(changed.json()["detail_url"], self.url("detail", item))

    def test_retry_discloses_changed_details_and_preserves_the_draft_and_original(self):
        self.login("editor")
        url = self.url("create")
        data = self.payload(language="en")
        first = self.client.post(url, data, HTTP_ACCEPT="application/json").json()
        for field, value in (
            ("title", "Corrected title"),
            ("source", "Another person"),
            ("source_description", "Other statement"),
            ("source_url", "https://example.test/another"),
            ("language", "fr"),
            ("collected_at", "2026-03-21T14:30"),
        ):
            with self.subTest(field=field):
                draft = data | {field: value}
                conflict = self.client.post(url, draft, HTTP_ACCEPT="application/json")
                self.assertEqual(conflict.status_code, 409)
                self.assertEqual(conflict.json()["code"], "submission_conflict")
                self.assertEqual(conflict.json()["id"], first["id"])
                self.assertEqual(conflict.json()["detail_url"], first["detail_url"])
                page = self.client.post(url, draft)
                self.assertContains(page, "The saved details differ", status_code=409)
                self.assertContains(
                    page, f'href="{first["detail_url"]}"', status_code=409
                )
                self.assertEqual(page.context["form"][field].value(), value)
                self.assertEqual(page.context["form"]["body"].value(), data["body"])
        item = TextEvidence.objects.get()
        self.assertEqual(
            (item.title, item.source, item.language),
            (data["title"], data["source"], "en"),
        )
        self.assertRedirects(self.client.post(url, data), first["detail_url"])

    def test_retry_respects_independent_correction_and_archive(self):
        self.login("editor")
        url = self.url("create")
        data = self.payload()
        self.client.post(url, data)
        item = TextEvidence.objects.get()
        self.login("owner")
        self.client.post(
            self.url("edit", item),
            {
                **data,
                "source": "Correction by owner",
                "expected_edited_at": item.edited_at.isoformat(),
            },
        )
        self.client.post(self.url("archive", item))
        self.login("editor")
        conflict = self.client.post(url, data, HTTP_ACCEPT="application/json")
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["detail_url"], self.url("detail", item))
        item.refresh_from_db()
        self.assertEqual(item.source, "Correction by owner")
        self.assertTrue(item.is_archived)

    def test_file_retry_checks_declared_metadata_and_filename(self):
        self.login("owner")
        submission_id = str(uuid4())

        def send(**fields):
            return self.client.post(
                self.url("create"),
                self.payload("document", submission_id=submission_id, **fields),
                HTTP_ACCEPT="application/json",
            )

        self.assertEqual(send(page_count="2").status_code, 201)
        self.assertEqual(send(page_count="02").status_code, 200)
        changed = send(page_count="3")
        self.assertEqual(changed.status_code, 409)
        self.assertIn("page count", changed.json()["message"])
        renamed = send(
            page_count="2",
            file=SimpleUploadedFile(
                "different.bin",
                b"Original document\x00\r\n",
                content_type="application/octet-stream",
            ),
        )
        self.assertEqual(renamed.status_code, 409)
        self.assertEqual(
            DocumentEvidence.objects.get().original_filename, "original.bin"
        )

    def test_identical_original_requires_review_then_retains_a_separate_record(self):
        self.login("owner")
        first = self.client.post(
            self.url("create"), self.payload(), HTTP_ACCEPT="application/json"
        )
        data = self.payload()
        warning = self.client.post(
            self.url("create"), data, HTTP_ACCEPT="application/json"
        )
        self.assertEqual(warning.status_code, 409)
        self.assertEqual(warning.json()["code"], "duplicate_evidence")
        self.assertEqual(TextEvidence.objects.count(), 1)
        data["duplicate_confirmation"] = warning.json()["confirmation"]
        confirmed = self.client.post(
            self.url("create"), data, HTTP_ACCEPT="application/json"
        )
        self.assertEqual(confirmed.status_code, 201)
        self.assertNotEqual(first.json()["id"], confirmed.json()["id"])
        self.assertEqual(TextEvidence.objects.count(), 2)
        retry = self.client.post(
            self.url("create"), data, HTTP_ACCEPT="application/json"
        )
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json()["id"], confirmed.json()["id"])
        self.assertEqual(TextEvidence.objects.count(), 2)

    def test_submission_tokens_are_independent_across_users_and_cases(self):
        self.login("owner")
        data = self.payload()
        first = self.client.post(
            self.url("create"), data, HTTP_ACCEPT="application/json"
        )
        self.assertEqual(first.status_code, 201)
        self.login("editor")
        editor_data = data | {"body": "A different retained original."}
        response = self.client.post(
            self.url("create"), editor_data, HTTP_ACCEPT="application/json"
        )
        self.assertEqual(response.status_code, 201)
        self.assertNotEqual(response.json()["id"], first.json()["id"])
        repeated = self.client.post(
            self.url("create"), editor_data, HTTP_ACCEPT="application/json"
        )
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(repeated.json()["id"], response.json()["id"])
        CaseMembership.objects.create(
            case=self.other_case, user=self.users["editor"], role="editor"
        )
        foreign = self.client.post(
            self.url("create", case=self.other_case),
            editor_data,
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(foreign.status_code, 201)
        self.assertNotEqual(foreign.json()["id"], response.json()["id"])
        self.assertEqual(TextEvidence.objects.count(), 3)

    def test_revocation_and_downgrade_affect_following_requests(self):
        self.login("editor")
        data = self.payload()
        first = self.client.post(
            self.url("create"), data, HTTP_ACCEPT="application/json"
        )
        item = TextEvidence.objects.get(pk=first.json()["id"])
        membership = CaseMembership.objects.get(
            case=self.case, user=self.users["editor"]
        )
        membership.role = "viewer"
        membership.save()
        response = self.client.post(
            self.url("create"), data, HTTP_ACCEPT="application/json"
        )
        self.assertEqual(response.status_code, 403)
        membership.delete()
        self.assertEqual(self.client.get(self.url("download", item)).status_code, 404)
        self.assertEqual(
            self.client.post(
                self.url("create"), data, HTTP_ACCEPT="application/json"
            ).status_code,
            404,
        )

    def test_info_and_record_actions_follow_case_roles_and_keep_collection_context(
        self,
    ):
        item = self.text()
        for role in ("owner", "editor", "viewer"):
            self.login(role)
            for params, info_open in (
                ({}, False),
                ({"info": "0"}, False),
                ({"info": "1"}, True),
                ({"section": "details"}, True),
                ({"results_page": "1"}, False),
            ):
                with self.subTest(role=role, params=params):
                    response = self.client.get(self.url("detail", item), params)
                    self.assertEqual(response.context["info_open"], info_open)
                    self.assertContains(response, "Original café")
                    self.assertContains(response, 'id="evidence-findings-heading"')
                    self.assertContains(response, 'id="evidence-details-heading"')
                    self.assertContains(response, item.sha256)
                    if role == "viewer":
                        self.assertNotContains(response, "Edit details")
                        self.assertNotContains(response, self.url("archive", item))
                    else:
                        self.assertContains(response, "Edit details")
                        self.assertContains(response, self.url("archive", item))
            self.assertEqual(
                self.client.post(self.url("detail", item), {}).status_code, 405
            )
        self.login("editor")
        for action in ("archive", "restore"):
            response = self.client.post(
                self.url(action, item) + "?q=notes&state=all&section=details"
            )
            self.assertRedirects(
                response,
                self.url("detail", item)
                + "?q=notes&state=all&info=1#evidence-details-heading",
            )

    def test_combined_reader_retains_call_attachments_and_message_import_context(self):
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Retained call",
            sender=self.person,
            recipient=self.person,
        )
        attachment = CallEvidenceAttachment.objects.create(
            case=self.case,
            phone_call=call,
            uploaded_by=self.users["owner"],
            transcript="Complete retained call transcript.",
        )
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Retained message export",
            file=SimpleUploadedFile("messages.txt", b"Synthetic export"),
        )
        message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Imported message",
            sender=self.person,
            recipient=self.person,
            body="Complete imported message.",
        )
        CommunicationContext.objects.create(
            case=self.case,
            message=message,
            source_document=document,
            source_sha256=document.sha256,
            source_row=1,
            source_start=0,
            source_end=1,
            parser_version="synthetic-1",
            timezone="UTC",
            raw_sender="Retained account label",
        )
        self.login("viewer")
        for params in ({}, {"section": "details"}):
            with self.subTest(params=params):
                response = self.client.get(
                    self.url("detail", call, kind="phone-call"), params
                )
                self.assertContains(response, "Complete retained call transcript.")
                self.assertContains(response, f'id="attachment-{attachment.pk}"')
                self.assertContains(response, call.sha256)
                self.assertNotContains(response, "Add transcript or audio")
                response = self.client.get(
                    self.url("detail", message, kind="text-message"), params
                )
                self.assertContains(response, "Complete imported message.")
                self.assertContains(response, "Imported source context")
                self.assertContains(response, "Retained account label")
                self.assertContains(
                    response, self.url("detail", document, kind="document")
                )

    def test_document_page_survives_mark_notes_edit_and_citation(self):
        self.login("owner")
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Document",
            file=ContentFile(b"synthetic", name="document.pdf"),
        )
        detail = self.url("detail", document, kind="document")
        origin = reverse("core:analysis:browse", args=[self.case.pk], query={"page": 2})
        cited = citation_link(
            detail + "?document_page=3", origin, self.case.pk, "Back to findings"
        )
        token = parse_qs(urlsplit(cited).query)["source_return"][0]
        params = {"document_page": "8", "source_return": token, "type": "document"}
        response = self.client.get(detail, params)
        marked = self.client.post(
            response.context["important_action_url"],
            {
                "action": "mark",
                "reader_return": response.context["important_reader_return"],
            },
        )
        self.assertEqual(urlsplit(marked.url).fragment, "document-preview")
        self.assertEqual(parse_qs(urlsplit(marked.url).query)["document_page"], ["8"])
        reader = self.client.get(marked.url)
        self.assertEqual(reader.context["citation_back_url"], origin)
        notes = self.client.get(reader.context["important_notes_url"])
        self.assertURLEqual(notes.context["source_url"], marked.url)
        self.assertContains(notes, "data-unsaved-form")
        edit = self.client.get(
            self.url("edit", document, kind="document") + reader.context["edit_suffix"]
        )
        self.assertIn("document_page=8", edit.context["cancel_url"])
        self.assertNotIn("document_page", reader.context["list_url"])
        self.assertNotIn(
            "document_page",
            self.client.get(detail, {"document_page": "101"}).context["edit_suffix"],
        )

    def test_archived_keyword_search_never_queries_active_index(self):
        self.login("viewer")
        with patch("core.evidence.collection.discover") as search:
            response = self.client.get(
                self.url("list"),
                {"q": "archive", "state": "archived", "type": "document"},
            )
        search.assert_not_called()
        self.assertContains(response, "Keyword search covers active evidence only")
        self.assertContains(response, 'href="?state=archived&amp;type=document"')
        self.assertNotContains(response, "No matching evidence")

    @override_settings(PANDECT_AIRGAP=True)
    def test_intake_distinguishes_local_checks_from_external_destinations(self):
        self.login("editor")
        for params in ({}, {"kind": "audio"}, {"kind": "text"}):
            response = self.client.get(self.url("create"), params)
            self.assertContains(response, "External services are off.")
            self.assertNotContains(
                response, "Eligible material may be sent for processing."
            )

    def test_important_actions_restore_current_call_attachment_and_citation(self):
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Retained call",
            sender=self.person,
            recipient=self.person,
        )
        attachments = [
            CallEvidenceAttachment.objects.create(
                case=self.case,
                phone_call=call,
                uploaded_by=self.users["owner"],
                transcript=f"Retained synthetic transcript {index}.",
            )
            for index in range(11)
        ]
        detail = self.url("detail", call, kind="phone-call")
        origin = reverse("core:analysis:detail", args=[self.case.pk, uuid4()])
        cited = citation_link(
            f"{detail}#attachment-{attachments[0].pk}",
            origin,
            self.case.pk,
            "Back to analysis",
        )
        token = parse_qs(urlsplit(cited).query)["source_return"][0]
        self.login("owner")
        response = self.client.get(cited)
        self.assertEqual(response.context["attachments"], [attachments[0]])

        last = attachments[-1]
        selections = (
            ({"attachment_page": "2"}, "call-content-heading"),
            (
                {"attachment_page": "2", "audio_attachment": str(last.pk)},
                f"attachment-{last.pk}",
            ),
        )
        for query, fragment in selections:
            with self.subTest(query=query):
                params = query | {"source_return": token}
                expected = reverse(
                    "core:evidence:detail",
                    args=[self.case.pk, "phone-call", call.pk],
                    query=params,
                    fragment=fragment,
                )
                response = self.client.get(detail, params)
                self.assertEqual(list(response.context["attachments"]), [last])
                edit = self.client.get(
                    self.url("edit", call, kind="phone-call")
                    + response.context["edit_suffix"]
                )
                self.assertEqual(
                    parse_qs(urlsplit(edit.context["cancel_url"]).query),
                    {key: [value] for key, value in (params | {"info": "1"}).items()},
                )
                marked = self.client.post(
                    response.context["important_action_url"],
                    {
                        "action": "mark",
                        "reader_return": response.context["important_reader_return"],
                    },
                )
                self.assertRedirects(marked, expected, fetch_redirect_response=False)
                reader = self.client.get(marked.url)
                self.assertEqual(reader.context["citation_back_url"], origin)
                notes = self.client.get(reader.context["important_notes_url"])
                self.assertURLEqual(notes.context["source_url"], expected)

    def test_vehicle_receipt_time_is_retained_without_an_import(self):
        observation = VehicleLocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            vehicle=self.vehicle,
            title="Reported vehicle observation",
            address="Reported depot",
            received_at=datetime(2026, 11, 13, 12, 34, 56, tzinfo=UTC),
        )
        self.login("viewer")
        response = self.client.get(
            self.url("detail", observation, kind="vehicle-location")
        )
        self.assertContains(response, "Reported depot")
        self.assertContains(response, "13 Nov 2026, 12:34:56 UTC")
        self.assertContains(response, 'id="evidence-findings-heading"')

    def test_archive_restore_is_idempotent_and_preserves_original(self):
        item = self.text()
        original = (item.body, item.sha256, item.created_at, item.uploaded_by_id)
        self.login("editor")
        self.assertEqual(self.client.get(self.url("archive", item)).status_code, 405)
        self.client.post(self.url("archive", item))
        item.refresh_from_db()
        first_change = item.archive_changed_at
        self.client.post(self.url("archive", item))
        item.refresh_from_db()
        self.assertTrue(item.is_archived)
        self.assertEqual(item.archive_changed_at, first_change)
        self.assertEqual(item.archive_changed_by, self.users["editor"])
        self.assertNotContains(self.client.get(self.url("list")), "Interview notes")
        self.assertContains(
            self.client.get(self.url("list"), {"state": "archived"}), "Interview notes"
        )
        reader = self.client.get(self.url("detail", item), {"state": "archived"})
        self.assertContains(reader, "Restore")
        self.assertNotContains(reader, "Edit details")
        self.assertNotContains(reader, "Analyze evidence")
        self.assertEqual(self.client.get(self.url("edit", item)).status_code, 404)
        self.assertEqual(self.client.post(self.url("edit", item)).status_code, 404)
        self.client.post(self.url("restore", item))
        item.refresh_from_db()
        self.assertFalse(item.is_archived)
        self.assertEqual(
            (item.body, item.sha256, item.created_at, item.uploaded_by_id), original
        )
        self.assertContains(self.client.get(self.url("detail", item)), "Edit details")

    def test_edit_source_details_rejects_stale_data_and_preserves_original(self):
        item = self.text(description="Earlier investigator context")
        self.login("editor")
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.url("edit", item))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(any("FOR UPDATE" in query["sql"] for query in queries))
        stale = item.edited_at.isoformat()
        item.source_description = "A collaborator's latest source details"
        item.save(update_fields=["source_description"])
        data = {
            "kind": "text",
            "title": item.title,
            "body": "Replacement attempt",
            "description": "Forged description",
            "source_description": "My proposed source correction",
            "expected_edited_at": stale,
        }
        conflict = self.client.post(self.url("edit", item), data)
        self.assertEqual(conflict.status_code, 409)
        self.assertContains(conflict, "My proposed source correction", status_code=409)
        self.assertContains(
            conflict, "A collaborator&#x27;s latest source details", status_code=409
        )
        self.assertContains(conflict, "Save reviewed changes", status_code=409)
        item.refresh_from_db()
        self.assertEqual(
            item.source_description, "A collaborator's latest source details"
        )
        self.assertNotIn("description", conflict.context["form"].fields)
        data["expected_edited_at"] = conflict.context["form"][
            "expected_edited_at"
        ].value()
        response = self.client.post(self.url("edit", item), data)
        self.assertEqual(response.status_code, 302)
        item.refresh_from_db()
        self.assertEqual(item.source_description, "My proposed source correction")
        self.assertEqual(item.description, "Earlier investigator context")
        self.assertNotEqual(item.body, "Replacement attempt")

        self.login("viewer")
        details_url = self.url("detail", item) + "?section=details"
        self.assertContains(
            self.client.get(details_url), "Earlier investigator context"
        )
        with indexed(self.case, [("original", "text", item.pk)]):
            self.assertContains(
                self.client.get(
                    self.url("list"), {"q": "Earlier investigator context"}
                ),
                item.title,
            )
        self.login("outsider")
        self.assertEqual(self.client.get(details_url).status_code, 404)

    def test_metadata_edit_returns_to_info_with_collection_context(self):
        item = self.text()
        original = (item.body, item.sha256)
        self.login("editor")
        suffix = "?q=notes&type=text&state=all&page=2&passage=1-4"
        reader = self.client.get(self.url("detail", item) + suffix)
        self.assertEqual(reader.context["edit_suffix"], suffix)
        return_url = (
            self.url("detail", item) + suffix + "&info=1#evidence-details-heading"
        )
        response = self.client.get(self.url("edit", item) + suffix)
        self.assertEqual(response.context["cancel_url"], return_url)
        self.assertContains(response, return_url.replace("&", "&amp;"))
        response = self.client.post(
            self.url("edit", item) + suffix,
            {
                "kind": "text",
                "title": "Revised interview title",
                "source": "Corrected source citation",
                "expected_edited_at": item.edited_at.isoformat(),
            },
        )
        self.assertRedirects(response, return_url)
        item.refresh_from_db()
        self.assertEqual(item.title, "Revised interview title")
        self.assertEqual(item.source, "Corrected source citation")
        self.assertEqual((item.body, item.sha256), original)

    def test_metadata_and_empty_original_validation_keeps_entered_values(self):
        self.login("owner")
        response = self.client.post(
            self.url("create"), self.payload(body="", title="Keep this title")
        )
        self.assertEqual(response.status_code, 400)
        self.assertTemplateUsed(response, "core/evidence/form.html")
        self.assertEqual(response.context["kind"], "text")
        self.assertTrue(response.context["form"].is_bound)
        self.assertContains(response, "Keep this title", status_code=400)
        self.assertFalse(TextEvidence.objects.exists())
        response = self.client.post(
            self.url("create"),
            self.payload("image", width=-1),
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("width", response.json()["errors"])

    def test_untrusted_declared_type_and_download_filename_are_bounded(self):
        self.login("owner")
        response = self.client.post(
            self.url("create"),
            self.payload(
                "document",
                file=SimpleUploadedFile(
                    "source.bin", b"original", content_type="x" * 300
                ),
            ),
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("file", response.json()["errors"])
        self.assertFalse(DocumentEvidence.objects.exists())
        item = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Untrusted name",
            file=SimpleUploadedFile("original\nsource.txt", b"original"),
        )
        response = self.client.get(self.url("download", item, kind="document"))
        self.assertEqual(response.status_code, 200)
        self.assertIn('filename="originalsource.txt"', response["Content-Disposition"])
        self.assertEqual(b"".join(response.streaming_content), b"original")

    @override_settings(PANDECT_MAX_TEXT_BYTES=5)
    def test_utf8_text_limit_counts_bytes_not_characters(self):
        self.login("owner")
        response = self.client.post(
            self.url("create"), self.payload(body="ééé"), HTTP_ACCEPT="application/json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("body", response.json()["errors"])
        self.assertFalse(TextEvidence.objects.exists())

    @override_settings(PANDECT_MAX_FILE_BYTES=5)
    def test_streaming_file_limit_stops_oversized_original(self):
        self.login("owner")
        response = self.client.post(
            self.url("create"), self.payload("document"), HTTP_ACCEPT="application/json"
        )
        self.assertEqual(response.status_code, 413)
        self.assertFalse(DocumentEvidence.objects.exists())
        self.assertFalse(list(self.media_root.rglob("*")))

    def test_retained_file_budget_covers_multiple_types_and_denies_before_save(self):
        self.login("owner")
        self.assertEqual(
            self.client.post(self.url("create"), self.payload("document")).status_code,
            302,
        )
        before = tuple(self.media_root.rglob("*"))
        payload = self.payload("audio") | {
            "file": SimpleUploadedFile("different.bin", b"more bytes")
        }
        with patch(
            "core.evidence.capacity.MEDIA_LIMITS", ((500, 1), (500, 10), (500, 10))
        ):
            response = self.client.post(
                self.url("create"), payload, HTTP_ACCEPT="application/json"
            )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "evidence_capacity")
        self.assertEqual(tuple(self.media_root.rglob("*")), before)

    def test_retained_text_budget_counts_archived_utf8_bytes_and_releases_on_delete(
        self,
    ):
        self.login("owner")
        earlier = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Archived source",
            body="éé",
            is_archived=True,
            archive_changed_at=datetime.now(UTC),
            archive_changed_by=self.users["owner"],
        )
        payload = self.payload("text", body="ééé")
        with patch(
            "core.evidence.capacity.TEXT_LIMITS", ((8, 10), (100, 10), (100, 10))
        ):
            response = self.client.post(
                self.url("create"), payload, HTTP_ACCEPT="application/json"
            )
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["code"], "evidence_capacity")
            earlier.delete()
            response = self.client.post(
                self.url("create"), payload, HTTP_ACCEPT="application/json"
            )
        self.assertEqual(response.status_code, 201)

    def test_unavailable_storage_returns_safe_error_and_retains_record(self):
        self.login("owner")
        with patch.object(
            DocumentEvidence, "save", side_effect=OSError("private backend detail")
        ):
            response = self.client.post(
                self.url("create"),
                self.payload("document"),
                HTTP_ACCEPT="application/json",
            )
        self.assertEqual(response.status_code, 503)
        self.assertNotContains(response, "private backend detail", status_code=503)
        self.assertFalse(DocumentEvidence.objects.exists())
        with patch.object(DocumentEvidence, "save", side_effect=OSError("unavailable")):
            response = self.client.post(self.url("create"), self.payload("document"))
        self.assertContains(response, "New source", status_code=503)
        self.assertContains(response, "Synthetic source", status_code=503)
        item = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Missing original",
            file=SimpleUploadedFile("missing.txt", b"original"),
        )
        item.file.storage.delete(item.file.name)
        response = self.client.get(self.url("download", item, kind="document"))
        self.assertEqual(response.status_code, 503)
        self.assertTrue(DocumentEvidence.objects.filter(pk=item.pk).exists())
        self.assertNotContains(response, item.file.name, status_code=503)

    def test_uploads_require_verified_session_and_csrf(self):
        response = self.client.post(
            self.url("create"), self.payload(), HTTP_ACCEPT="application/json"
        )
        self.assertEqual(response.status_code, 401)
        self.login("owner")
        EmailAddress.objects.filter(user=self.users["owner"]).update(verified=False)
        self.assertEqual(self.client.get(self.url("list")).status_code, 302)
        self.assertEqual(
            self.client.post(
                self.url("create"), self.payload(), HTTP_ACCEPT="application/json"
            ).status_code,
            403,
        )
        EmailAddress.objects.filter(user=self.users["owner"]).update(verified=True)
        protected = Client(enforce_csrf_checks=True)
        protected.force_login(self.users["owner"])
        self.assertEqual(
            protected.post(self.url("create"), self.payload()).status_code, 403
        )

    def test_list_is_paginated_metadata_only_without_cross_case_results(self):
        for number in range(28):
            TextEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                title=f"Source {number}",
                body="original-not-for-list-query",
            )
        TextEvidence.objects.create(
            case=self.other_case,
            uploaded_by=self.users["outsider"],
            title="Private other material",
            body="other",
        )
        self.login("viewer")
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.url("list"))
        self.assertEqual(response.context["page_obj"].paginator.count, 28)
        self.assertEqual(len(response.context["rows"]), 25)
        self.assertNotContains(response, "Private other material")
        self.assertContains(response, "Active evidence by type")
        self.assertEqual(
            {
                item["label"]: item["count"]
                for item in response.context["evidence_summary"]
            },
            dict.fromkeys(KIND_LABELS.values(), 0) | {"Text": 28},
        )
        self.assertFalse(
            any('"body"' in query["sql"] for query in queries.captured_queries)
        )
        self.assertLess(len(queries), 20)
        second = self.client.get(self.url("list"), {"page": 2})
        self.assertEqual(len(second.context["rows"]), 3)
        self.assertEqual(
            second.context["evidence_summary"], response.context["evidence_summary"]
        )

    def test_mixed_evidence_pages_keep_kind_and_id_tiebreakers(self):
        texts = [self.text().pk for _ in range(26)]
        messages = [
            TextMessageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                sender=self.person,
                recipient=self.person,
                title="Synthetic message",
                body="Synthetic context",
            ).pk
            for _ in range(2)
        ]
        created_at = datetime(2026, 11, 30, 12, tzinfo=UTC)
        TextEvidence.objects.filter(pk__in=texts).update(created_at=created_at)
        TextMessageEvidence.objects.filter(pk__in=messages).update(
            created_at=created_at
        )
        ordered = sorted(texts) + sorted(messages)

        self.login("viewer")
        for number, expected in ((1, ordered[:25]), (2, ordered[25:])):
            with self.subTest(page=number):
                response = self.client.get(self.url("list"), {"page": number})
                self.assertEqual(response.context["page_obj"].paginator.count, 28)
                self.assertEqual(
                    [row["id"] for row in response.context["rows"]], expected
                )

    def test_evidence_summary_follows_archive_state_across_list_filters(self):
        self.text()
        archived = self.text()
        message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Retained message",
            sender=self.person,
            recipient=self.person,
            body="Synthetic context",
        )
        other_person = Person.objects.create(case=self.other_case, first_name="Other")
        inconsistent = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Inconsistent message",
            sender=self.person,
            recipient=self.person,
            body="Synthetic context",
        )
        TextMessageEvidence.objects.filter(pk=inconsistent.pk).update(
            sender=other_person
        )
        self.login("editor")
        self.client.post(self.url("archive", archived))
        self.login("viewer")

        for state, heading, text_count, message_count in (
            ("active", "Active evidence by type", 1, 1),
            ("archived", "Archived evidence by type", 1, 0),
            ("all", "All evidence by type", 2, 1),
        ):
            with self.subTest(state=state):
                response = self.client.get(
                    self.url("list"),
                    {
                        "q": "No matching text",
                        "person": self.person.pk,
                        "type": "text-message",
                        "state": state,
                    },
                    headers={"X-Pandect-Live": "collection"},
                )
                self.assertEqual(
                    [row["id"] for row in response.context["rows"]],
                    [],
                )
                self.assertEqual(response["X-Pandect-Live"], "collection")
                self.assertContains(response, heading)
                self.assertEqual(
                    {
                        item["label"]: item["count"]
                        for item in response.context["evidence_summary"]
                    },
                    dict.fromkeys(KIND_LABELS.values(), 0)
                    | {"Text": text_count, "Text message": message_count},
                )

        detail = self.client.get(self.url("detail", message, kind="text-message"))
        self.assertNotContains(detail, "evidence-summary")
        self.login("outsider")
        self.assertEqual(self.client.get(self.url("list")).status_code, 404)

    def test_pagination_and_detail_links_share_bounded_search_parameters(self):
        for number in range(26):
            TextEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                title=f"Source {number}",
                body="x" * 250,
            )
        self.login("viewer")
        with indexed(
            self.case,
            [
                ("original", "text", pk)
                for pk in TextEvidence.objects.filter(case=self.case).values_list(
                    "pk", flat=True
                )
            ],
        ):
            response = self.client.get(
                self.url("list"), {"q": "x" * 250, "unexpected": "discard"}
            )
        urls = [
            response.context["pagination"]["next"],
            response.context["rows"][0]["url"],
        ]
        for url in urls:
            parameters = parse_qs(urlsplit(url).query)
            self.assertEqual(parameters["q"], ["x" * 200])
            self.assertNotIn("unexpected", parameters)

    def test_invalid_uuid_kind_and_missing_parent_cannot_leak_records(self):
        self.login("owner")
        for kind in ("unsupported", ""):
            response = self.client.get(self.url("create"), {"kind": kind})
            self.assertEqual(response.status_code, 400)
        item = self.text()
        response = self.client.get(self.url("detail", item, kind="unsupported"))
        self.assertEqual(response.status_code, 404)
        response = self.client.post(
            self.url("create"),
            self.payload(kind="unsupported"),
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertNotContains(response, "Interview notes", status_code=400)
        self.assertEqual(
            self.client.get(
                f"/cases/{self.case.pk}/evidence/text/not-a-uuid/"
            ).status_code,
            404,
        )

    def test_submission_id_cannot_be_changed_after_creation(self):
        item = self.text(submission_id=uuid4())
        item.submission_id = uuid4()
        with self.assertRaises(ValidationError):
            item.save()

    def test_submitted_ownership_and_case_values_are_ignored(self):
        self.login("owner")
        data = self.payload(
            case=str(self.other_case.pk),
            uploaded_by=str(self.users["outsider"].pk),
            sha256="f" * 64,
        )
        response = self.client.post(
            self.url("create"), data, HTTP_ACCEPT="application/json"
        )
        self.assertEqual(response.status_code, 201)
        item = TextEvidence.objects.get(pk=response.json()["id"])
        self.assertEqual(item.case_id, self.case.pk)
        self.assertEqual(item.uploaded_by, self.users["owner"])
        self.assertNotEqual(item.sha256, "f" * 64)

    def test_ordinary_users_cannot_delete_individual_evidence(self):
        self.login("owner")
        item = self.text()
        self.assertEqual(
            self.client.post(self.url("delete", item), {"confirm": "on"}).status_code,
            403,
        )
        self.assertTrue(TextEvidence.objects.filter(pk=item.pk).exists())


class ConcurrentSubmissionTests(TransactionTestCase):
    def test_concurrent_retries_create_one_retained_original(self):
        self.check_concurrent_submissions(same_submission=True)

    def test_concurrent_new_copies_require_duplicate_review(self):
        self.check_concurrent_submissions(same_submission=False)

    def check_concurrent_submissions(self, *, same_submission):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        owner = get_user_model().objects.create_user(
            username="parallel-owner", email="parallel@example.test"
        )
        EmailAddress.objects.create(
            user=owner, email=owner.email, verified=True, primary=True
        )
        case = Case.objects.create(owner=owner, name="Concurrent sources")
        url = reverse("core:evidence:create", kwargs={"case_id": case.pk})
        submission = str(uuid4())
        ready = Barrier(2)

        def submit():
            close_old_connections()
            try:
                client = Client()
                client.force_login(owner)
                ready.wait(timeout=10)
                response = client.post(
                    url,
                    {
                        "kind": "document",
                        "title": "One source",
                        "submission_id": submission
                        if same_submission
                        else str(uuid4()),
                        "file": SimpleUploadedFile("original.txt", b"one original"),
                    },
                    HTTP_ACCEPT="application/json",
                )
                return response.status_code, response.json()
            finally:
                connection.close()

        with (
            self.settings(MEDIA_ROOT=directory.name),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            results = list(pool.map(lambda _: submit(), range(2)))
        self.assertEqual(
            sorted(status for status, _ in results),
            [200, 201] if same_submission else [201, 409],
        )
        saved_id = str(DocumentEvidence.objects.get().pk)
        for status, result in results:
            if status == 409:
                self.assertEqual(result["code"], "duplicate_evidence")
                self.assertEqual(result["matches"][0]["id"], saved_id)
            else:
                self.assertEqual(result["id"], saved_id)
        self.assertEqual(DocumentEvidence.objects.count(), 1)
        self.assertEqual(
            len([path for path in Path(directory.name).rglob("*") if path.is_file()]), 1
        )
