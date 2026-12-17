"""Opt-in synthetic passage qualification. No network, account or real case required."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.test import TestCase

from core.case_search import cloudflare, conversations, lifecycle, material
from core.models import HostedSearchIndex, HostedSearchItem, HostedSearchSource
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from people.models import Person
from phone.models import CommunicationContext, TextMessageEvidence

# Each question has two labelled sources in an otherwise repetitive exchange.
# Preserve the questions and the expected replies across candidate group sizes.
EXCHANGES = (
    (
        "Where was the airport pickup?",
        "The flight just landed.",
        "I'll meet you at arrivals.",
    ),
    ("Who was taking the train?", "The platform changed.", "I boarded the express."),
    (
        "Which vehicle needed fuel?",
        "The gauge is on empty.",
        "Take the blue van to the pumps.",
    ),
    (
        "What time was dinner reserved?",
        "I called the restaurant.",
        "They have a table at seven.",
    ),
    (
        "Where did the parcel go?",
        "The courier knocked.",
        "I left the box on the porch.",
    ),
    (
        "What caused the traffic delay?",
        "We're barely moving.",
        "Two lanes are closed for repairs.",
    ),
    (
        "Where was the missing key found?",
        "Can we unlock the car?",
        "The spare was under the seat.",
    ),
    (
        "Why did the outdoor plans change?",
        "Did you see the forecast?",
        "Rain moved the picnic inside.",
    ),
    (
        "What was borrowed from the library?",
        "I renewed the loan.",
        "The atlas is due next Tuesday.",
    ),
    (
        "What was wrong with the bicycle?",
        "Can you ride home?",
        "The rear tire went flat.",
    ),
    (
        "How did the meeting move online?",
        "The office is closed.",
        "I sent a video link.",
    ),
    (
        "Where was the money withdrawn?",
        "We need cash.",
        "I used the machine by the pharmacy.",
    ),
    (
        "Which entrance was accessible?",
        "We have a wheelchair.",
        "Use the ramp on the west side.",
    ),
    (
        "When did the shop close?",
        "Can we still buy milk?",
        "They locked the doors at nine.",
    ),
    (
        "What did the mechanic replace?",
        "The engine wouldn't start.",
        "It needed a new battery.",
    ),
    (
        "Where was the dog walked?",
        "Did you bring the leash?",
        "We went around the pond.",
    ),
    ("How was the bill paid?", "The invoice arrived.", "I used a bank transfer."),
    (
        "What did the visitor forget?",
        "Did she leave something?",
        "Her scarf is on the sofa.",
    ),
    (
        "Which ferry trip was cancelled?",
        "The water is too rough.",
        "The noon sailing is off.",
    ),
    (
        "When could the room be occupied?",
        "The hotel called.",
        "Check-in begins at three.",
    ),
    (
        "What delayed the delivery?",
        "It should have been here.",
        "The driver had the wrong address.",
    ),
    (
        "How was the suitcase identified?",
        "Which one is yours?",
        "Look for the orange ribbon.",
    ),
    (
        "Who took the pictures?",
        "Those snapshots look great.",
        "Our neighbor held the camera.",
    ),
    (
        "Which way did the hikers go?",
        "The trail forks ahead.",
        "We headed north toward the lake.",
    ),
    (
        "Where was the umbrella left?",
        "I can't find my rain gear.",
        "Check the stand by reception.",
    ),
    (
        "When was the appointment changed to?",
        "The clinic rescheduled.",
        "They can see me Friday morning.",
    ),
    (
        "What stopped the computer working?",
        "The screen went dark.",
        "The power cord came loose.",
    ),
    (
        "Where was lunch collected?",
        "Your sandwich is ready.",
        "Pick it up at the counter.",
    ),
    (
        "Who watered the plants?",
        "The pots are still damp.",
        "My brother used the garden hose.",
    ),
    (
        "Why was the concert postponed?",
        "The tickets are still valid.",
        "The singer lost her voice.",
    ),
    (
        "What was used to send the documents?",
        "Did you get the forms?",
        "I mailed the envelope yesterday.",
    ),
    (
        "How many guests attended?",
        "Was everyone there?",
        "Eight people signed the book.",
    ),
    (
        "Where was the phone charging?",
        "Its battery is almost dead.",
        "I plugged it in by the bed.",
    ),
    (
        "When did the bus arrive?",
        "Are you still waiting at the stop?",
        "It pulled up at half past six.",
    ),
    (
        "What color was the building?",
        "Which house should I look for?",
        "It's the green one on the corner.",
    ),
    (
        "Which sport did they play?",
        "Do you have the rackets?",
        "We booked a tennis court.",
    ),
    ("Where did they park?", "The street is full.", "We found a space underground."),
    (
        "Why was the route different?",
        "You usually cross the river.",
        "The bridge was shut.",
    ),
    (
        "Where did the package originate?",
        "Can you read the postmark?",
        "It was stamped in Montreal.",
    ),
    (
        "Who had the boarding pass?",
        "They're calling our row.",
        "I gave the ticket to my sister.",
    ),
)
AMBIGUOUS = ("Which one?", "Where did they meet?")
UNSUPPORTED = ("What was the passport number?", "Who owned the helicopter?")


class PassageQualification(EvidenceViewTestMixin, TestCase):
    def retain_messages(self):
        peer = Person.objects.create(case=self.case, first_name="Sam")
        messages, labels, data = [], {}, bytearray()
        base = datetime(2025, 1, 1, tzinfo=UTC)
        for thread, (question, prompt, answer) in enumerate(EXCHANGES):
            first = len(messages)
            at = 1 + thread % 14
            for position in range(30):
                sender, recipient = (
                    (self.person, peer) if position % 2 else (peer, self.person)
                )
                body = {at: prompt, at + 1: answer}.get(
                    position, ("All right.", "OK.", "Thanks.")[position % 3]
                )
                row = TextMessageEvidence(
                    case=self.case,
                    uploaded_by=self.users["owner"],
                    sender=sender,
                    recipient=recipient,
                    occurred_at=base + timedelta(hours=thread, minutes=position),
                    title="Message",
                    body=body,
                )
                row.sha256 = sha256(row.original_bytes()).hexdigest()
                messages.append(row)
                data.extend((body + "\n").encode())
            labels[question] = tuple(
                m.pk for m in messages[first + at : first + at + 2]
            )
        self.assertEqual(len(labels), 40)
        self.assertEqual(len(messages), 1200)
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic dialogue",
            file=ContentFile(bytes(data), name="dialogue.txt"),
        )
        TextMessageEvidence.objects.bulk_create(messages, batch_size=250)
        offset, contexts = 0, []
        for i, row in enumerate(messages):
            end = offset + len(row.body.encode())
            contexts.append(
                CommunicationContext(
                    case=self.case,
                    message=row,
                    primary_message=row,
                    source_document=document,
                    source_sha256=document.sha256,
                    source_row=i + 1,
                    source_start=offset,
                    source_end=end,
                    parser_version="qualification",
                    timezone="UTC",
                    raw_sender=str(row.sender),
                    raw_recipient=str(row.recipient),
                    native_thread_id=f"t{i // 30}",
                )
            )
            offset = end + 1
        CommunicationContext.objects.bulk_create(contexts, batch_size=250)
        return {str(m.pk): m for m in messages}, labels

    def test_context_and_source_attribution(self):
        self.enterContext(
            patch.object(
                cloudflare, "exchange", side_effect=AssertionError("External transfer")
            )
        )
        messages, labels = self.retain_messages()
        for limit in (4, 8, 16):
            with (
                self.subTest(limit=limit),
                patch.object(conversations, "MAX_MESSAGES", limit),
            ):
                index = HostedSearchIndex.objects.create(
                    case_key=self.case.pk,
                    revision=self.case.external_ai_revision,
                    account="a" * 32,
                    namespace="synthetic",
                )
                lifecycle.insert_sources(
                    index, *conversations.MESSAGE, messages, refresh=False
                )
                sources = HostedSearchSource.objects.filter(index=index)
                for _ in range(len(messages)):
                    if not lifecycle.prepare_passages(self.case, sources):
                        break
                self.assertFalse(sources.filter(dirty=True).exists())
                receipts = (
                    HostedSearchItem.objects.filter(source__index=index)
                    .exclude(status="delete")
                    .select_related("source")
                )
                file_map, byte_count = {}, 0
                for item in receipts:
                    found = material.read(self.case, item.source, item.start)
                    self.assertIsNotNone(found)
                    self.assertEqual(
                        item.digest, sha256(found.text.encode()).hexdigest()
                    )
                    byte_count += len(found.text.encode())
                    if isinstance(found, conversations.Exchange):
                        members = list(found.matches(found.text))
                        self.assertLessEqual(len(members), limit)
                        self.assertLessEqual(len(found.text), conversations.MAX_CHARS)
                    else:
                        members = [
                            (
                                found,
                                0,
                                found.text[: found.locator["metadata_start"] - 1],
                            )
                        ]
                    for member, start, quote in members:
                        row = messages[member.locator["pk"]]
                        self.assertEqual((start, quote), (0, row.body))
                        self.assertIn(str(row.pk), member.url)
                        self.assertIn(f"Reported sender: {row.sender}\n", member.text)
                        self.assertNotIn(row.pk, file_map)
                        file_map[row.pk] = item.pk
                self.assertEqual(set(file_map), {m.pk for m in messages.values()})
                together = sum(file_map[a] == file_map[b] for a, b in labels.values())
                print(
                    f"{limit} messages per group, {len(receipts)} files, "
                    f"{byte_count} bytes, {together}/40 pairs together, "
                    f"{len(file_map)} verified",
                    flush=True,
                )
                index.retired = True
                index.save(update_fields=["retired"])
