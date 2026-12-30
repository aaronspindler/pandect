"""Investigator review of already supplied Telegram channel documents."""

from datetime import timedelta
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from cases.permissions import get_case
from cases.transfer_graph import capture
from cases.transfer_large_records import DiskRecords
from cases.transfer_records import GraphError
from cases.transfer_validation import validate, validate_files
from core.analysis.errors import AnalysisError
from core.parsers import read_source
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from people.models import Person
from socialmedia.models import PublicCapture, SocialAccount, TelegramReview
from socialmedia.tests.telegram_fixtures import CHANNEL, ORIGIN, changed, export, notice


@override_settings(PANDECT_AIRGAP=True)
class ReviewTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("editor")
        self.raw = export(changed(), notice(23, "<script>untrusted()</script>"))
        self.item = self.retain(self.raw)
        self.page = self.list_url(self.item)
        self.detail = self.post_url(self.item, 1)

    def retain(self, raw, *, case=None, url=ORIGIN, name="result.json", archived=False):
        item = DocumentEvidence.objects.create(
            case=case or self.case,
            uploaded_by=self.users["owner"],
            title="Ferry export",
            file=SimpleUploadedFile(name, raw, content_type="application/json"),
            is_archived=archived,
        )
        PublicCapture.objects.create(
            case=item.case,
            document=item,
            source_url=url,
            collected_at=timezone.now(),
        )
        return item

    def list_url(self, doc):
        return reverse("core:evidence:telegram", args=[self.case.pk, doc.pk])

    def post_url(self, doc, row):
        return reverse("core:evidence:telegram_post", args=[self.case.pk, doc.pk, row])

    def choice(self, url=None, **data):
        form = self.client.get(url or self.detail).context["form"]
        return {
            "revision": form.initial["revision"],
            "person": str(self.person.pk),
            "reason": "Names the organizer, not necessarily the author.",
            "confirm": "on",
            **data,
        }

    def test_only_public_json_intake_is_offered_and_the_exact_original_is_inspectable(
        self,
    ):
        data = self.payload(
            "document",
            source_url=ORIGIN + "/21",
            collected_at="2026-01-03T12:30",
            permission="on",
            file=SimpleUploadedFile(
                "result.json",
                export(notice(21, "Café & quay")),
                content_type="application/json",
            ),
        )
        result = self.client.post(
            self.url("create") + "?kind=document&public_source=manual", data
        )
        self.assertEqual(result.status_code, 302)
        capture = PublicCapture.objects.get(source_url=ORIGIN + "/21")
        info = self.client.get(self.url("detail", capture.document, "document"))
        self.assertContains(info, self.list_url(capture.document))
        with patch(
            "socket.socket.connect", side_effect=AssertionError("unexpected socket")
        ):
            view = self.client.get(self.post_url(capture.document, 1))
        self.assertContains(view, "Café &amp; quay")
        self.assertContains(view, r"Caf\u00e9")
        self.assertContains(view, capture.document.sha256)
        self.assertContains(view, ORIGIN + "/21")
        self.assertNotContains(view, 'href="' + ORIGIN)
        self.assertContains(view, "/messages/0")
        self.assertEqual(view.context["capture"].collected_at, capture.collected_at)
        self.assertFalse(TelegramReview.objects.exists())
        for other in (
            self.retain(self.raw, url="https://example.org"),
            self.retain(self.raw, name="result.txt"),
        ):
            self.assertNotContains(
                self.client.get(self.url("detail", other, "document")),
                "Review Telegram channel",
            )
            self.assertEqual(self.client.get(self.list_url(other)).status_code, 404)

    def test_person_decision_is_separate_scoped_and_history_is_append_only(self):
        screen = self.client.get(self.detail)
        for part in (
            "Ferry office",
            "Duty clerk",
            "Day shift",
            "photos/pier.jpg",
            "(File not included.)",
            "Pier 4",
            "channel62",
            str(CHANNEL),
        ):
            self.assertContains(screen, part)
        data = self.choice()
        for invalid in (
            {"confirm": ""},
            {"reason": " "},
            {"revision": "x"},
            {"person": uuid4()},
            {
                "person": Person.objects.create(
                    case=self.other_case, first_name="Other"
                ).pk
            },
        ):
            self.assertGreaterEqual(
                self.client.post(self.detail, data | invalid).status_code, 400
            )
        self.assertEqual(
            self.client.post(self.post_url(self.item, 2), data).status_code, 409
        )
        self.assertFalse(TelegramReview.objects.exists())
        self.assertRedirects(self.client.post(self.detail, data), self.detail)
        first = TelegramReview.objects.get()
        self.assertEqual(
            (first.person, first.reviewed_by), (self.person, self.users["editor"])
        )
        self.assertEqual(
            (first.source_row, first.channel_id, first.post_id, first.revision),
            (1, CHANNEL, 21, 1),
        )
        self.assertFalse(SocialAccount.objects.exists())
        self.login("owner")
        newer = self.choice(person="", reason="Correction after a second reading")
        self.assertRedirects(self.client.post(self.detail, newer), self.detail)
        self.assertEqual(TelegramReview.objects.count(), 2)
        retry = self.client.post(self.detail, newer)
        self.assertContains(retry, "Review the latest decision", status_code=409)
        self.assertEqual(TelegramReview.objects.count(), 2)
        self.login("viewer")
        read = self.client.get(self.detail)
        self.assertContains(read, first.reason)
        self.assertContains(read, newer["reason"])
        self.assertNotContains(read, "Save decision")
        self.assertContains(
            self.client.get(
                reverse("people:detail", args=[self.case.pk, self.person.pk])
            ),
            self.detail,
        )
        self.assertEqual(self.client.post(self.detail, newer).status_code, 403)
        self.assertEqual(self.client.get(self.page).status_code, 200)
        first.pk = uuid4()
        with self.assertRaises(IntegrityError), transaction.atomic():
            first.save(force_insert=True)

    def test_saved_decision_returns_to_the_canonical_post_and_keeps_its_comparison(
        self,
    ):
        other = self.retain(export(notice()))
        alternate = self.detail.removesuffix("1/") + "01/"
        for query in ("", f"?compare={other.pk}"):
            with self.subTest(query=query):
                result = self.client.post(alternate + query, self.choice())
                self.assertRedirects(result, self.detail + query)

    def test_compared_captures_repeated_id_and_absent_post_keep_independent_anchors(
        self,
    ):
        second = self.retain(
            export(notice(), notice(27), name="Ferry updates"),
            url="https://t.me/OtherFerry",
        )
        url = self.page + "?compare=" + str(second.pk)
        view = self.client.get(url)
        for part in (
            "Different",
            "Only in this file",
            "Ferry updates",
            self.post_url(second, 1),
            "OtherFerry",
        ):
            self.assertContains(view, part)
        self.assertNotContains(view, "<script>untrusted")
        self.assertContains(
            self.client.get(self.post_url(self.item, 2)), "&lt;script&gt;untrusted"
        )
        another = self.retain(export(notice(), id=CHANNEL + 1))
        self.assertContains(
            self.client.get(self.page, {"compare": another.pk}),
            "same channel ID",
            status_code=400,
        )
        repeated = self.retain(export(notice(), notice()))
        self.assertContains(
            self.client.get(self.list_url(repeated)), "Repeated ID", count=2
        )
        for item, row in ((self.item, 1), (second, 1), (repeated, 2)):
            target = self.post_url(item, row)
            self.assertEqual(
                self.client.post(target, self.choice(target)).status_code, 302
            )
        self.assertEqual(TelegramReview.objects.count(), 3)
        self.assertContains(self.client.get(self.detail), self.post_url(second, 1))
        self.assertNotContains(
            self.client.get(self.post_url(repeated, 1)), "Names the organizer"
        )
        self.assertContains(
            self.client.get(self.list_url(self.retain(export()))), "No entries"
        )

    def test_access_loss_foreign_source_and_source_replacement(self):
        other = self.retain(export(notice()), case=self.other_case)
        self.assertEqual(self.client.get(self.list_url(other)).status_code, 404)
        self.assertEqual(
            self.client.get(self.page, {"compare": other.pk}).status_code, 404
        )
        self.assertEqual(self.client.get(self.post_url(self.item, 0)).status_code, 404)
        data = self.choice()
        CaseMembership.objects.filter(
            user=self.users["editor"], case=self.case
        ).delete()
        for url in (self.page, self.detail):
            self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(self.detail, data).status_code, 404)
        self.login("owner")
        data = self.choice()
        with self.item.file.open("wb") as file:
            file.write(export(notice()))
        self.assertContains(
            self.client.get(self.detail), "could not be verified", status_code=409
        )
        self.assertEqual(self.client.post(self.detail, data).status_code, 409)
        self.assertFalse(TelegramReview.objects.exists())

    def test_recheck_both_captures_and_error_pages_after_reading(self):
        other = self.retain(export(notice()))
        membership = CaseMembership.objects.filter(
            user=self.users["editor"], case=self.case
        )

        def revoke(source, **kwargs):
            result = read_source(source, **kwargs)
            if source.item.pk == other.pk:
                membership.delete()
            return result

        with patch("socialmedia.telegram_views.read_source", side_effect=revoke):
            response = self.client.get(self.page, {"compare": other.pk})
            self.assertEqual(response.status_code, 404)
        CaseMembership.objects.create(
            user=self.users["editor"], case=self.case, role="editor"
        )

        def fail(*args, **kwargs):
            membership.delete()
            raise AnalysisError("input_limit")

        with patch("socialmedia.telegram_views.read_source", side_effect=fail):
            self.assertEqual(self.client.get(self.detail).status_code, 404)

    def test_new_archive_and_disabled_reviewer_take_effect_during_read(self):
        def archive(*args, **kwargs):
            result = read_source(*args, **kwargs)
            DocumentEvidence.objects.filter(pk=self.item.pk).update(
                is_archived=True,
                archive_changed_at=timezone.now(),
                archive_changed_by=self.users["owner"],
            )
            return result

        with patch("socialmedia.telegram_views.read_source", side_effect=archive):
            page = self.client.get(self.detail)
        self.assertNotContains(page, "Save decision")
        self.assertContains(page, "Restore the archived original")
        other = self.retain(export(notice()))
        url = self.post_url(other, 1)
        payload = self.choice(url)

        def disable(*args, **kwargs):
            result = read_source(*args, **kwargs)
            EmailAddress.objects.filter(user=self.users["editor"]).update(
                verified=False
            )
            return result

        with patch("socialmedia.telegram_views.read_source", side_effect=disable):
            self.assertEqual(self.client.post(url, payload).status_code, 403)
        self.assertFalse(TelegramReview.objects.exists())

    def test_recheck_account_activation_after_waiting_for_the_write_lock(self):
        payload = self.choice()

        def deactivate(*args, **kwargs):
            case = get_case(*args, **kwargs)
            if kwargs.get("lock"):
                editor = self.users["editor"]
                editor.is_active = False
                editor.save(update_fields=["is_active"])
            return case

        with patch("socialmedia.telegram_views.get_case", side_effect=deactivate):
            self.assertEqual(self.client.post(self.detail, payload).status_code, 403)
        self.assertFalse(TelegramReview.objects.exists())

    def test_discard_the_comparison_if_its_original_disappears(self):
        other = self.retain(export(notice()))

        def remove(*args, **kwargs):
            result = read_source(*args, **kwargs)
            if args[0].item.pk == other.pk:
                PublicCapture.objects.filter(document=other).delete()
            return result

        with patch("socialmedia.telegram_views.read_source", side_effect=remove):
            result = self.client.get(self.page, {"compare": other.pk})
        self.assertEqual(result.status_code, 404)

    def test_sender_and_service_actor_have_independent_identifiers(self):
        service = notice(
            type="service",
            actor="Duty",
            actor_id="user8",
            action="edit_group_title",
            title="New",
        )
        del service["from_id"]
        doc = self.retain(export(service))
        detail = self.client.get(self.post_url(doc, 1))
        self.assertNotContains(detail, "Ferry office · user8")
        self.assertContains(detail, "Duty · user8")
        self.assertContains(self.client.get(self.list_url(doc)), "Duty")

    def test_unsupported_exports_and_service_entries_never_publish(self):
        for raw in (export(notice(), type="private_channel"), b"{", b"no"):
            item = self.retain(raw)
            self.assertEqual(self.client.get(self.list_url(item)).status_code, 400)
            self.assertEqual(
                self.client.post(self.post_url(item, 1), self.choice()).status_code, 400
            )
        item = self.retain(
            export(notice(type="service", action="edit_group_title", title="New title"))
        )
        self.assertContains(self.client.get(self.list_url(item)), "New title")
        self.assertNotContains(self.client.get(self.post_url(item, 1)), "Save decision")
        self.assertEqual(
            self.client.post(self.post_url(item, 1), self.choice()).status_code, 409
        )
        self.assertFalse(TelegramReview.objects.exists())

    def test_archive_and_deletion_retain_history_until_the_original_is_deleted(self):
        self.client.post(self.detail, self.choice())
        owner = self.users["owner"]
        owner.is_superuser = True
        owner.save(update_fields=["is_superuser"])
        self.login("owner")
        person_url = reverse("people:delete", args=[self.case.pk, self.person.pk])
        self.assertContains(self.client.get(person_url), self.detail)
        data = self.choice()
        archive = self.url("archive", self.item, "document")
        self.assertEqual(self.client.post(archive).status_code, 302)
        self.assertNotContains(self.client.get(self.detail), "Save decision")
        self.assertEqual(self.client.post(self.detail, data).status_code, 409)
        self.assertContains(self.client.get(person_url), "Cannot delete")
        delete = self.url("delete", self.item, "document")
        review = self.client.get(delete)
        self.assertContains(review, "Telegram review")
        self.assertEqual(
            self.client.post(
                delete,
                {"confirm": "on", "revision": review.context["deletion_revision"]},
            ).status_code,
            302,
        )
        self.assertFalse(TelegramReview.objects.exists())
        self.assertNotContains(self.client.get(person_url), "Cannot delete")

    def test_ahead_of_clock_import_cannot_produce_an_out_of_order_review(self):
        editor = self.users["editor"]
        future = timezone.now() + timedelta(days=1)
        self.assertEqual(self.client.post(self.detail, self.choice()).status_code, 302)
        previous = TelegramReview.objects.get()
        for item, field in (
            (self.item, "created_at"),
            (self.person, "created_at"),
            (previous, "reviewed_at"),
        ):
            with self.subTest(field=field, model=type(item).__name__):
                source = type(item).objects.filter(pk=item.pk)
                source.update(**{field: future})
                blocked = self.client.post(
                    self.detail, self.choice(reason="Keep this draft")
                )
                self.assertContains(blocked, "server clock", status_code=400)
                self.assertContains(blocked, "Keep this draft", status_code=400)
                self.assertEqual(TelegramReview.objects.count(), 1)
                self.assertEqual(source.values_list(field, flat=True).get(), future)
                source.update(**{field: getattr(item, field)})
        self.assertEqual(self.client.post(self.detail, self.choice()).status_code, 302)
        self.assertEqual(TelegramReview.objects.filter(reviewed_by=editor).count(), 2)
        graph, _ = capture(self.case)
        validate(graph)

    def test_record_decisions_only_with_the_latest_revision_visible(self):
        capture = PublicCapture.objects.get(document=self.item)
        for revision in range(1, 12):
            TelegramReview.objects.create(
                case=self.case,
                capture=capture,
                source_row=1,
                channel_id=CHANNEL,
                post_id=21,
                revision=revision,
                reviewed_by=self.users["editor"],
                reason=f"Review number {revision}.",
            )
        current = self.client.get(self.detail)
        self.assertContains(current, "Review number 11.")
        self.assertContains(current, "Save decision")
        old = self.detail + "?history_page=2"
        earlier = self.client.get(old)
        self.assertContains(earlier, "Review number 1.")
        self.assertNotContains(earlier, "Save decision")
        self.assertEqual(self.client.post(old, self.choice()).status_code, 409)
        self.assertEqual(TelegramReview.objects.count(), 11)

    def test_transfer_checks_actual_rows_and_repeated_reviews_in_both_formats(self):
        for i in range(2):
            self.client.post(
                self.detail, self.choice(person="" if i else str(self.person.pk))
            )
        graph, _ = capture(self.case)
        reviews = graph["records"]["socialmedia.telegramreview"]
        self.assertEqual(len(reviews), 2)
        with DiskRecords.open(1024**2) as records:
            large, _ = capture(self.case, records=records)
            for package in (graph, large):
                validate(package)
                validate_files(package, lambda _: BytesIO(self.raw))
                for raw in (
                    export(),
                    export(changed(), id=123),
                    export(changed(), type="private_channel"),
                    export(notice(91)),
                ):
                    with self.assertRaises(GraphError):
                        validate_files(package, lambda _, raw=raw: BytesIO(raw))
        first, last = sorted(reviews, key=lambda review: review["revision"])
        later = (timezone.now() + timedelta(days=1)).isoformat()
        for row, changes in (
            (graph["records"]["people.person"][0], {"created_at": later}),
            (graph["records"]["document.documentevidence"][0], {"created_at": later}),
            (first, {"reviewed_at": later}),
            (last, {"revision": 4}),
            (last, {"revision": first["revision"]}),
        ):
            with (
                self.subTest(changes=changes),
                patch.dict(row, changes),
                self.assertRaises(GraphError),
            ):
                validate(graph)

    def test_media_needs_exact_retained_post_url_filename_and_case(self):
        found = self.retain(b"fictional photo", name="pier.jpg", url=ORIGIN + "/21")
        others = (
            self.retain(b"other post", name="pier.jpg", url=ORIGIN + "/23"),
            self.retain(
                b"other case", case=self.other_case, name="pier.jpg", url=ORIGIN + "/21"
            ),
            self.retain(b"other file", name="other.jpg", url=ORIGIN + "/21"),
            self.retain(
                b"other channel", name="pier.jpg", url="https://t.me/OtherOffice/21"
            ),
        )
        with patch(
            "socket.socket.connect", side_effect=AssertionError("unexpected transfer")
        ):
            page = self.client.get(self.detail)
        self.assertContains(page, self.url("detail", found, "document"))
        for doc in others:
            self.assertNotContains(page, str(doc.pk))
        self.client.post(self.url("archive", found, "document"))
        self.assertNotContains(self.client.get(self.detail), str(found.pk))
        unsafe = self.retain(export(changed() | {"photo": "../other.jpg"}))
        self.assertNotContains(
            self.client.get(self.post_url(unsafe, 1)), str(others[2].pk)
        )

    def test_intake_rechecks_verification_after_waiting_for_the_write_lock(self):
        def revoke(*args, **kwargs):
            case = get_case(*args, **kwargs)
            if kwargs.get("lock"):
                EmailAddress.objects.filter(user=self.users["editor"]).update(
                    verified=False
                )
            return case

        upload = self.payload(
            "document",
            source_url=ORIGIN,
            collected_at="2026-01-05T10:00",
            permission="on",
            file=SimpleUploadedFile("result.json", export(notice())),
        )
        with patch("core.evidence.retention.get_case", side_effect=revoke):
            result = self.client.post(
                self.url("create") + "?kind=document&public_source=telegram", upload
            )
        self.assertEqual(result.status_code, 403)
        self.assertEqual(DocumentEvidence.objects.count(), 1)
        self.assertEqual(PublicCapture.objects.count(), 1)

    def test_intake_checks_content_rights_and_destinations_before_retention(self):
        url = self.url("create") + "?kind=document&public_source=telegram"
        self.assertContains(
            self.client.get(self.url("create")), "Telegram channel export"
        )
        entry = self.client.get(url)
        self.assertContains(entry, "Retain and review")
        self.assertContains(entry, "512 KiB and 500 entries")

        def upload(raw=None, **values):
            data = self.payload(
                "document",
                source_url=ORIGIN,
                collected_at="2026-01-05T10:00",
                permission="on",
                file=SimpleUploadedFile(
                    "result.json",
                    raw or export(notice()),
                    content_type="application/json",
                ),
            )
            return self.client.post(url, data | values)

        for fields in (
            {"raw": export(notice(), type="private_channel")},
            {"raw": export(notice(), type="personal_chat")},
            {"raw": b'{"chats":{"list":[]}}'},
            {"file": SimpleUploadedFile("result.txt", export(notice()))},
            {"permission": ""},
            {"source_url": "https://example.org/file/"},
            {"source_url": "https://t.me/+secret"},
        ):
            response = upload(**fields)
            self.assertEqual(response.status_code, 400)
            self.assertNotContains(response, "storage path", status_code=400)
        with patch(
            "core.storage._measure_file",
            side_effect=AssertionError("over-limit upload was hashed"),
        ) as measure:
            oversized = upload(raw=b"x" * (512 * 1024 + 1))
            measure.assert_not_called()
        self.assertContains(oversized, "512 KiB", status_code=413)
        with self.settings(PANDECT_MEDIA_BACKEND="r2"):
            self.assertContains(self.client.get(url), "local storage")
            self.assertEqual(upload().status_code, 400)
        with (
            self.settings(PANDECT_AIRGAP=False),
            patch(
                "core.analysis.reprocessing.analysis_scope",
                return_value={
                    "external_grants": {},
                    "search_revision": "configured",
                    "executions": {},
                },
            ),
        ):
            self.assertContains(self.client.get(url), "external services")
            self.assertEqual(upload().status_code, 400)
        self.assertEqual(DocumentEvidence.objects.count(), 1)
        with patch(
            "socket.socket.connect", side_effect=AssertionError("unexpected transfer")
        ):
            ok = upload()
        created = DocumentEvidence.objects.exclude(pk=self.item.pk).get()
        self.assertRedirects(ok, self.list_url(created))
        self.assertEqual(created.file.read(), export(notice()))
        self.assertFalse(TelegramReview.objects.exists())
        duplicate = upload()
        self.assertContains(
            duplicate, "Matching evidence already exists", status_code=409
        )
        self.assertEqual(
            upload(
                duplicate_confirmation=duplicate.context["duplicates"]["confirmation"]
            ).status_code,
            302,
        )
        self.assertEqual(PublicCapture.objects.count(), 3)
        self.assertEqual(
            self.client.get(
                self.url("create") + "?kind=text&public_source=telegram"
            ).status_code,
            404,
        )
        self.login("viewer")
        self.assertEqual(upload().status_code, 403)
