from unittest.mock import patch

from django.db import transaction
from django.test import TestCase
from django.urls import reverse

from cases.models import Case
from core.evidence.deletion import execute_deletion, plan_deletion
from core.tests.testing import EvidenceViewTestMixin
from text.models import TextEvidence


class InvestigatorLoggingTests(EvidenceViewTestMixin, TestCase):
    def test_case_and_invitation_logs_keep_private_values_out(self):
        self.login("owner")
        case_name = "Private synthetic investigation"
        recipient = "private-recipient@example.test"
        with (
            self.assertLogs("pandect.cases") as logs,
            self.captureOnCommitCallbacks(execute=True),
            patch(
                "cases.invitations.EmailMessage.send",
                side_effect=OSError("private SMTP failure detail"),
            ),
        ):
            response = self.client.post(
                reverse("cases:case_create"), {"name": case_name}
            )
            self.assertEqual(response.status_code, 302)
            case = Case.objects.get(name=case_name)
            response = self.client.post(
                reverse("cases:invitation_create", args=(case.pk,)),
                {"email": recipient, "role": "viewer"},
            )
            self.assertEqual(response.status_code, 302)

        invitation = case.invitations.get()
        self.assertTrue(invitation.delivery_failed)
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            [
                f"event=case_created target=Case/{case.pk}",
                f"event=case_invitation_send_failed case_id={case.pk} "
                f"target=CaseInvitation/{invitation.pk}",
            ],
        )

    def test_evidence_logs_report_only_committed_lifecycle_changes(self):
        actor = self.users["owner"]
        actor.is_superuser = True
        actor.save(update_fields=["is_superuser"])
        self.login("owner")
        data = self.payload()
        with (
            self.assertNoLogs("pandect.evidence"),
            self.captureOnCommitCallbacks(execute=True),
            self.assertRaises(RuntimeError),
            transaction.atomic(),
        ):
            response = self.client.post(
                self.url("create"), data, HTTP_ACCEPT="application/json"
            )
            self.assertEqual(response.status_code, 201)
            raise RuntimeError("Roll back the synthetic intake.")
        self.assertFalse(TextEvidence.objects.filter(case=self.case).exists())

        with self.assertLogs("pandect.evidence") as logs:
            for _ in range(2):
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.client.post(
                        self.url("create"), data, HTTP_ACCEPT="application/json"
                    )
                    item = TextEvidence.objects.get(pk=response.json()["id"])
            item_id = item.pk
            for action in ("archive", "archive", "restore"):
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.client.post(self.url(action, item))
                    self.assertEqual(response.status_code, 302)
            item.refresh_from_db()
            with self.captureOnCommitCallbacks(execute=True):
                execute_deletion(plan_deletion(item, "text"), actor)

        reference = f"case_id={self.case.pk} target=TextEvidence/{item_id}"
        messages = [record.getMessage() for record in logs.records]
        self.assertEqual(
            messages[:-1],
            [
                f"event=evidence_retained {reference}",
                f"event=evidence_archived {reference}",
                f"event=evidence_restored {reference}",
            ],
        )
        self.assertTrue(
            messages[-1].startswith(
                f"event=evidence_deleted {reference} selected_count=1 deleted_count="
            )
        )
        self.assertFalse(TextEvidence.objects.filter(pk=item_id).exists())
