from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from uuid import UUID, uuid4

from django.core.files.base import ContentFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from cases.models import CaseMembership
from cases.transfer_attribution import import_actors
from core.evidence.source_clocks import messages_on_recorded_day, timestamp_records
from core.tests.testing import EvidenceViewTestMixin
from image.models import ImageEvidence
from people.models import Person
from phone.conversations import pair_messages
from phone.models import (
    ScreenshotMessageContext,
    ScreenshotMessageSource,
    TextMessageEvidence,
)


class ScreenshotTranscriptTests(EvidenceViewTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.correspondent = Person.objects.create(case=cls.case, first_name="Blair")
        cls.import_id = uuid4()

    def message(self, body, **fields):
        return TextMessageEvidence.objects.create(
            case=self.case,
            title=body,
            body=body,
            uploaded_by=self.users["owner"],
            sender=self.person,
            recipient=self.correspondent,
            **fields,
        )

    def provenance(self, message, *, position=0, **fields):
        fields.setdefault("time_set_by_id", self.users["editor"].pk)
        return ScreenshotMessageContext.objects.create(
            case=self.case,
            message=message,
            app="messenger",
            import_id=self.import_id,
            position=position,
            method_version="1",
            time_set_at=timezone.now(),
            **fields,
        )

    def screenshot(self, title, *, case=None):
        data = BytesIO()
        Image.new("RGB", (80, 160), "#233e40").save(data, format="PNG")
        return ImageEvidence.objects.create(
            case=case or self.case,
            uploaded_by=self.users["owner"],
            title=title,
            file=ContentFile(data.getvalue(), name="synthetic-chat.png"),
        )

    def screenshot_source(self, message, image, *, position=0):
        return ScreenshotMessageSource.objects.create(
            case=self.case,
            message=message,
            image=image,
            source_sha256=image.sha256,
            position=position,
            region=[0.125, 0.25, 0.625, 0.75],
            raw_text=message.body,
            side="right",
        )

    def reader_url(self, view="conversation_detail"):
        return reverse(
            f"phone:{view}",
            args=(self.case.pk, *sorted((self.person.pk, self.correspondent.pk))),
        )

    def test_restored_clock_uses_the_historical_label_in_both_readers(self):
        key = str(uuid4())
        actor_id = import_actors(self.case, [{"key": key, "label": "Time reviewer"}])[
            key
        ]
        message = self.message("Reviewed screenshot message")
        self.provenance(
            message,
            time_set_by_id=actor_id,
            estimated_date=date(2026, 1, 5),
        )
        self.login("viewer")

        for response in (
            self.client.get(self.reader_url(), {"message": message.pk}),
            self.client.get(self.url("detail", message, kind="text-message")),
        ):
            self.assertContains(response, "Time reviewer (imported)")
            self.assertNotContains(response, "case-history:")

    def test_estimated_times_share_display_order_across_pages_search_and_links(self):
        day = date(2026, 1, 5)
        before = datetime(2026, 1, 4, 10, tzinfo=UTC)
        for number in range(48):
            self.message(f"Earlier message {number}", occurred_at=before)
        early = self.message(
            "Morning recorded message", occurred_at=before + timedelta(days=1)
        )
        estimate = self.message("Matchword estimated datetime")
        self.provenance(estimate, estimated_at=early.occurred_at + timedelta(hours=2))
        late = self.message(
            "Afternoon recorded message",
            occurred_at=early.occurred_at + timedelta(hours=4),
        )
        first = self.message("Matchword first estimated day", id=UUID(int=2))
        self.provenance(first, estimated_date=day, position=1)
        second = self.message("Matchword second estimated day", id=UUID(int=1))
        self.provenance(second, estimated_date=day, position=2)
        undated = self.message("Legacy message without a recorded time")
        self.login("viewer")

        with timezone.override("UTC"):
            response = self.client.get(self.reader_url())
            self.assertEqual(list(response.context["page_obj"])[-2:], [early, estimate])
            self.assertContains(response, "Estimated sent time")
            self.assertContains(response, "12:00 UTC")

            selected = self.client.get(self.reader_url(), {"message": first.pk})
            self.assertEqual(selected.context["page_obj"].number, 2)
            self.assertEqual(
                list(selected.context["page_obj"]), [late, first, second, undated]
            )
            self.assertContains(
                selected, '<time datetime="2026-01-05">5 Jan 2026</time>'
            )
            self.assertNotContains(selected, 'datetime="2026-01-05T00:00')
            self.assertContains(selected, "Facebook Messenger · Screenshot")

            search = self.client.get(self.reader_url(), {"q": "Matchword", "match": 2})
            self.assertEqual(search.context["page_obj"].number, 2)
            self.assertEqual(search.context["match_message"].pk, first.pk)
            self.assertContains(search, 'id="conversation-search-result"')

            jump = self.client.get(self.reader_url(), {"day": day.isoformat()})
            self.assertEqual(jump.context["day_message"].pk, early.pk)
            self.assertEqual(jump.context["page_obj"].number, 1)

        recorded = pair_messages(self.case, self.person, self.correspondent)
        self.assertEqual(
            set(timestamp_records(recorded, self.case, "text-message", "occurred_at")),
            set(recorded.filter(occurred_at__isnull=False)),
        )
        self.assertFalse(
            messages_on_recorded_day(recorded, self.case, day)
            .filter(pk=estimate.pk)
            .exists()
        )

    def test_comparison_manual_date_jump_can_open_an_estimate_without_clock_alignment(
        self,
    ):
        message = self.message("Only an estimate on this day")
        when = datetime(2026, 1, 5, 13, tzinfo=UTC)
        self.provenance(message, estimated_at=when)
        self.login("viewer")
        with timezone.override("UTC"):
            jump = self.client.get(self.reader_url(), {"day": "2026-01-05"})
            self.assertEqual(jump.context["day_message"].pk, message.pk)
            self.assertContains(
                jump, '<option value="2026-01-05" selected>5 Jan 2026</option>'
            )
            compare = self.reader_url("conversation_compare_pane")
            manual = self.client.get(compare, {"day": "2026-01-05"})
            self.assertEqual(manual.context["match_id"], message.pk)
            self.assertNotContains(manual, " data-at=")
            self.assertNotContains(manual, " data-day=")
            automatic = self.client.get(compare, {"day": "2026-01-05", "recorded": 1})
            self.assertIsNone(automatic.context["match_id"])
            nearest = self.client.get(compare, {"at": when.isoformat()})
            self.assertIsNone(nearest.context["match_id"])

    def test_reviewed_message_opens_each_exact_region_and_its_time_citation(self):
        primary = self.screenshot("First screenshot")
        secondary = self.screenshot("Second screenshot")
        foreign = self.screenshot("Other case screenshot", case=self.other_case)
        message = self.message(
            "Message seen in both screenshots",
            occurred_at=datetime(2026, 1, 5, 13, tzinfo=UTC),
        )
        provenance = self.provenance(
            message,
            time_source_kind="image",
            time_source_id=secondary.pk,
            time_source_sha256=secondary.sha256,
            time_label="Jan 5, 1:00 PM",
            time_zone="UTC",
            time_region=[0.25, 0.125, 0.75, 0.25],
        )
        first = self.screenshot_source(message, primary)
        second = self.screenshot_source(message, secondary, position=1)
        self.login("viewer")

        details = self.client.get(self.reader_url(), {"message": message.pk})
        for screenshot, source in ((primary, first), (secondary, second)):
            url = reverse(
                "core:evidence:detail",
                args=(self.case.pk, "image", screenshot.pk),
                query={"message_region": source.pk},
                fragment="message-region",
            )
            self.assertContains(details, url)
            reader = self.client.get(url)
            self.assertContains(
                reader, '<rect x="12.5" y="25.0" width="50.0" height="50.0"'
            )
            self.assertContains(reader, 'id="message-region"')

        time_url = reverse(
            "core:evidence:detail",
            args=(self.case.pk, "image", secondary.pk),
            query={"message_time_region": provenance.pk},
            fragment="message-region",
        )
        self.assertContains(details, time_url)
        time_reader = self.client.get(time_url)
        self.assertContains(time_reader, "Sent time region")
        self.assertContains(
            time_reader, '<rect x="25.0" y="12.5" width="50.0" height="12.5"'
        )

        swapped = self.client.get(
            self.url("detail", primary, kind="image"), {"message_region": second.pk}
        )
        self.assertNotContains(swapped, 'id="message-region"')
        self.assertEqual(
            self.client.get(
                reverse(
                    "core:evidence:detail", args=(self.case.pk, "image", foreign.pk)
                )
            ).status_code,
            404,
        )
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        self.assertEqual(self.client.get(time_url).status_code, 404)
