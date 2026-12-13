"""Synthetic call and vehicle records for report calculations and readers."""

from datetime import UTC, datetime

from django.core.files.uploadedfile import SimpleUploadedFile

from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from geo.models import VehicleLocationEvidence, VehicleLocationImport
from phone.models import PhoneCallEvidence

INSTANT = datetime(2026, 10, 27, 12, tzinfo=UTC)


class ReportTestMixin(EvidenceViewTestMixin):
    def _record(self, model, defaults, values):
        if values.get("is_archived"):
            values |= {
                "archive_changed_at": INSTANT,
                "archive_changed_by": self.users["owner"],
            }
        return model.objects.create(
            **(
                {"case": self.case, "uploaded_by": self.users["owner"]}
                | defaults
                | values
            )
        )

    def call(self, model=PhoneCallEvidence, **values):
        return self._record(
            model,
            {
                "title": "Synthetic call",
                "sender": self.person,
                "recipient": self.person,
            },
            values,
        )

    def observation(self, **values):
        return self._record(
            VehicleLocationEvidence,
            {
                "title": "Synthetic observation",
                "vehicle": self.vehicle,
                "address": "10 Example Street",
            },
            values,
        )

    def batch(self):
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic CSV",
            file=SimpleUploadedFile("synthetic.csv", b"retained csv bytes"),
        )
        return VehicleLocationImport.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            document=document,
            timezone="UTC",
        )
