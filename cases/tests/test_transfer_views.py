"""Case transfer entry points, reviews, and private workflow pages."""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from cases.models import Case, CaseMembership
from cases.transfer_models import CaseTransfer, CaseTransferReceipt


class TransferViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        for name in ("owner", "editor", "viewer", "recipient", "unverified"):
            user = get_user_model().objects.create_user(username=name)
            setattr(cls, name, user)
            if name != "unverified":
                EmailAddress.objects.create(
                    user=user, email=f"{name}@example.com", verified=True
                )
        cls.case = Case.objects.create(owner=cls.owner, name="Synthetic investigation")
        for member in (cls.editor, cls.viewer):
            CaseMembership.objects.create(
                case=cls.case, user=member, role=member.username
            )

    def setUp(self):
        self.enabled = self.enterContext(
            patch("cases.transfer.enabled", return_value=True)
        )

    def make_job(self, **kwargs):
        values = {
            "actor": self.recipient,
            "direction": CaseTransfer.Direction.IMPORT,
            "status": CaseTransfer.Status.AWAITING_UPLOAD,
            "expires_at": timezone.now() + timedelta(hours=1),
        }
        return CaseTransfer.objects.create(**(values | kwargs))

    def test_disabled_transfer_has_no_actions_or_direct_access(self):
        self.enabled.return_value = False
        self.client.force_login(self.owner)
        self.assertNotContains(
            self.client.get(reverse("cases:case_list")), "Import case"
        )
        settings_url = reverse("cases:case_settings", args=[self.case.pk])
        self.assertNotContains(self.client.get(settings_url), "Export case")
        self.assertEqual(
            self.client.get(reverse("cases:transfer_import")).status_code, 404
        )
        response = self.client.get(
            reverse("cases:transfer_export", args=[self.case.pk])
        )
        self.assertEqual(response.status_code, 404)

    def test_import_is_visible_in_empty_and_filtered_case_lists(self):
        self.client.force_login(self.recipient)
        route = reverse("cases:transfer_import")
        self.assertContains(
            self.client.get(reverse("cases:case_list")), f'href="{route}"'
        )
        filtered = self.client.get(reverse("cases:case_list"), {"q": "example"})
        self.assertContains(filtered, f'href="{route}?q=example"')
        landing = self.client.get(route, {"q": "example"})
        self.assertContains(landing, "testserver")
        self.assertContains(landing, "Maximum package size")
        self.assertContains(landing, f'href="{reverse("cases:case_list")}?q=example"')

    def test_import_offers_and_admits_up_to_four_gibibytes(self):
        self.client.force_login(self.recipient)
        limit = 4 * 1024**3
        route = reverse("cases:transfer_import")
        self.assertEqual(self.client.get(route).context["max_package_bytes"], limit)
        upload = self.client.post(route, follow=True)
        self.assertContains(upload, f'data-max-package-bytes="{limit}"')
        self.assertEqual(upload.context["max_upload_chunk_bytes"], 32 * 1024**2)
        headers = {"X-Pandect-Upload-ID": str(uuid4())}
        for size, status in ((limit, 200), (limit + 1, 409)):
            with self.subTest(size=size):
                headers["X-Pandect-Upload-Size"] = str(size)
                response = self.client.get(
                    upload.context["upload_chunk_url"], headers=headers
                )
                self.assertEqual(response.status_code, status)
                if status == 409:
                    self.assertEqual(response.json()["code"], "limit")

    def test_export_owner_reviews_current_omissions_and_saves_code_once(self):
        route = reverse("cases:transfer_export", args=[self.case.pk])
        for user, result in (
            (self.editor, 403),
            (self.viewer, 403),
            (self.recipient, 404),
        ):
            self.client.force_login(user)
            self.assertEqual(self.client.get(route).status_code, result)
        self.client.force_login(self.owner)
        settings_url = reverse("cases:case_settings", args=[self.case.pk])
        self.assertContains(self.client.get(settings_url), f'href="{route}"')
        job = self.make_job(
            actor=self.owner,
            case=self.case,
            direction=CaseTransfer.Direction.EXPORT,
            status=CaseTransfer.Status.QUEUED,
        )
        code = "one-time-synthetic-code"
        summary = {"Archived records": 1}
        with (
            patch(
                "cases.transfer.export_preview",
                return_value={
                    "summary": summary,
                    "omissions": {"Unfinished drafts": 1},
                },
            ) as preview,
            patch("cases.transfer.start_export", return_value=(job, code)) as prepare,
        ):
            export = self.client.get(route)
            self.assertContains(export, "Unfinished drafts")
            self.assertContains(export, "Archived records")
            form = export.context["form"]
            token = form["inventory"].value()
            blocked = self.client.post(route, {"inventory": token})
            self.assertEqual(blocked.status_code, 400)
            preview.return_value = {
                "summary": summary,
                "omissions": {"Unfinished drafts": 2},
            }
            stale = self.client.post(route, {"inventory": token, "acknowledged": "on"})
            self.assertContains(stale, "export inventory changed", status_code=409)
            prepare.assert_not_called()
            current = stale.context["form"]["inventory"].value()
            prepared = self.client.post(
                route, {"inventory": current, "acknowledged": "on"}
            )
            self.assertContains(prepared, code)
            self.assertIn("no-store", prepared.headers["Cache-Control"])
            self.assertEqual(prepare.call_args.args[2], {"Unfinished drafts": 2})
        status_url = reverse("cases:transfer_status", args=[job.pk])
        self.assertNotContains(self.client.get(status_url), code)

    def test_verified_package_review_uses_private_current_import_attempt(self):
        self.client.force_login(self.recipient)
        job = self.make_job(
            status=CaseTransfer.Status.READY,
            digest="a" * 64,
            manifest={
                "name": "Synthetic imported case",
                "snapshot_at": timezone.now().isoformat(),
                "summary": {"Archived records": 2},
                "omissions": {"Draft uploads": 1},
            },
        )
        route = reverse("cases:transfer_status", args=[job.pk])
        status = self.client.get(route, headers={"X-Pandect-Live": "1"})
        self.assertEqual(status.headers["X-Pandect-Live"], "1")
        self.assertContains(status, "Archived records")
        self.assertContains(status, "Draft uploads")
        self.assertContains(status, "You will own this case")
        self.assertContains(status, f'value="{job.digest}"')
        self.assertContains(status, 'value="Synthetic imported case"')
        with patch("cases.transfer.confirm_import") as publish:
            confirmation = reverse("cases:transfer_confirm", args=[job.pk])
            result = self.client.post(
                confirmation, {"digest": job.digest, "name": "Renamed case"}
            )
            self.assertRedirects(result, route, fetch_redirect_response=False)
            publish.assert_called_once()
            self.assertEqual(publish.call_args.args[2:], (job.digest, "Renamed case"))
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(route).status_code, 404)
        self.client.force_login(self.unverified)
        self.assertEqual(
            self.client.get(route, headers={"Accept": "application/json"}).status_code,
            403,
        )

    def test_import_receipt_is_linked_from_case_tools_only_for_owner(self):
        CaseTransferReceipt.objects.create(
            actor=self.owner,
            case=self.case,
            digest="b" * 64,
            snapshot_at=timezone.now(),
            manifest={"summary": {"Archived records": 1}},
        )
        receipt = reverse("cases:transfer_receipt", args=[self.case.pk])
        tools = reverse("core:analysis:index", args=[self.case.pk])
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(tools), f'href="{receipt}"')
        self.assertContains(self.client.get(receipt), "Archived records")
        self.client.force_login(self.editor)
        self.assertNotContains(self.client.get(tools), f'href="{receipt}"')
        self.assertEqual(self.client.get(receipt).status_code, 403)

    def test_cancel_returns_to_transfer_entry_after_immediate_cleanup(self):
        for direction, actor, case, destination in (
            (
                CaseTransfer.Direction.EXPORT,
                self.owner,
                self.case,
                reverse("cases:transfer_export", args=[self.case.pk]),
            ),
            (
                CaseTransfer.Direction.IMPORT,
                self.recipient,
                None,
                reverse("cases:transfer_import", query={"q": "retained"}),
            ),
        ):
            with self.subTest(direction=direction):
                self.client.force_login(actor)
                job = self.make_job(
                    actor=actor,
                    case=case,
                    direction=direction,
                    status=CaseTransfer.Status.QUEUED
                    if case is not None
                    else CaseTransfer.Status.AWAITING_UPLOAD,
                )
                cancel = reverse(
                    "cases:transfer_cancel",
                    args=[job.pk],
                    query={"q": "retained"} if case is None else None,
                )

                def clean_attempt(job_id):
                    CaseTransfer.objects.filter(pk=job_id).delete()

                with patch("cases.transfer_tasks.clean_case_transfer") as cleanup:
                    cleanup.enqueue.side_effect = clean_attempt
                    response = self.client.post(cancel, follow=True)
                self.assertEqual(response.redirect_chain, [(destination, 302)])
                self.assertContains(response, f"Case {direction} cancelled.")
                self.assertFalse(CaseTransfer.objects.filter(pk=job.pk).exists())
