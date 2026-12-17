from copy import deepcopy
from csv import DictWriter
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4, uuid5

from allauth.account.models import EmailAddress
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import IntegrityError, connection, models, transaction
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from audio.models import AudioEvidence
from cases.deletion import outside_case
from cases.models import Case, CaseMembership
from cases.record_scope import case_paths
from cases.transfer_graph import capture, inventory
from cases.transfer_graph_schema import FIELDS, OMIT, RESET_FIELDS
from cases.transfer_large_records import DiskRecords
from cases.transfer_publication import insert
from cases.transfer_records import GraphError
from cases.transfer_validation import validate
from core.analysis.catalogue import project_result
from core.analysis.source_selection import snapshot_sources
from core.analysis.worker import process_run
from core.case_search import material
from core.evidence.deletion import plan_deletion
from core.evidence.retention import set_archive_attribution
from core.evidence_chat import corpus, services
from core.evidence_chat.checkpoints import source_row
from core.evidence_chat.trips import read_trip_material
from core.models import (
    AnalysisFinding,
    AnalysisResult,
    AnalysisReview,
    AnalysisRun,
    ChatSource,
    ChatTurn,
    EvidenceChat,
    ExtractedPassage,
    ImportantItem,
    ImportantNote,
)
from core.storage import original_upload_path
from document.models import DocumentEvidence
from geo.models import (
    PointOfInterest,
    VehicleLocationEvidence,
    VehicleLocationGpsLink,
    VehicleLocationImport,
    active_mitrail_gps_links,
)
from geo.trip_citations import citation_trips
from geo.trip_jobs import process_trips
from geo.trip_processing import prepare_case_trips
from people.models import Person
from phone.analysis.deterministic.imessage import HEADERS
from phone.grouping_models import ConversationPairRevision, DailyConversationReport
from phone.imessage_imports import confirm_import, start_preview
from phone.instagram_models import InstagramSource, InstagramThread
from phone.models import (
    CallEvidenceAttachment,
    CallHistoryImport,
    CallHistoryRow,
    CallImportSource,
    CallPersonLink,
    CommunicationContext,
    PhoneCallEvidence,
    ScreenshotMessageContext,
    TextMessageEvidence,
)
from socialmedia.models import SocialAccount
from text.analysis.written_communication import iter_written_reference_snapshots
from text.models import TextEvidence, WrittenAttribution
from vehicle.models import Vehicle


class TransferSchemaTests(SimpleTestCase):
    def test_every_case_owned_model_and_field_has_an_explicit_transfer_policy(self):
        labels = {
            "cases.case",
            "cases.casetransferdeletion",
            "core.pendingfiledeletion",
            "core.hostedsearchindex",
        }
        while (
            related := {
                model._meta.label_lower
                for model in apps.get_models(include_auto_created=True)
                if any(
                    isinstance(field, models.ForeignKey)
                    and field.related_model._meta.label_lower in labels
                    for field in model._meta.concrete_fields
                )
            }
            - labels
        ):
            labels.update(related)

        self.assertEqual(labels, set(FIELDS) | OMIT)
        self.assertFalse(FIELDS.keys() & OMIT)
        self.assertLessEqual(RESET_FIELDS.keys(), FIELDS.keys())
        for label, names in FIELDS.items():
            with self.subTest(label=label):
                model = apps.get_model(label)
                # Compile the ownership path for every model, including empty tables.
                model.objects.filter(**{case_paths(model)[0]: uuid4()})
                restored = set(names.split())
                reset = set(RESET_FIELDS.get(label, "").split())
                self.assertFalse(restored & reset)
                self.assertEqual(
                    restored | reset,
                    {
                        field.attname
                        for field in apps.get_model(label)._meta.concrete_fields
                    },
                )


class TransferGraphTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user(username="Source owner")
        cls.editor = users.create_user(username="Source editor")
        cls.importer = users.create_user(username="Destination owner")
        cls.case = Case.objects.create(owner=cls.owner, name="Synthetic transfer")
        CaseMembership.objects.create(case=cls.case, user=cls.editor, role="editor")
        cls.text = TextEvidence.objects.create(
            case=cls.case,
            uploaded_by=cls.editor,
            title="Recorded observation",
            source_url="https://example.test/source",
            body="Original observation with an exact chat citation.",
        )

    def test_multiple_pages_can_share_one_instagram_thread_in_both_formats(self):
        thread = InstagramThread.objects.create(
            case=self.case, title="Synthetic thread", thread_path="inbox/synthetic"
        )
        with TemporaryDirectory() as directory, self.settings(MEDIA_ROOT=directory):
            for number in (1, 2):
                name = f"message_{number}.json"
                page = DocumentEvidence.objects.create(
                    case=self.case,
                    uploaded_by=self.editor,
                    title=name,
                    file=ContentFile(b'{"messages":[]}', name=name),
                )
                InstagramSource.objects.create(
                    thread=thread,
                    document=page,
                    page_number=number,
                    path=name,
                )
            graph, _ = capture(self.case)
            with DiskRecords.open(1024**2) as records:
                large, _ = capture(self.case, records=records)
                for package in (graph, large):
                    self.assertEqual(
                        len(package["records"]["phone.instagramsource"]), 2
                    )
                    validate(package)

    def test_same_owner_reexports_keep_historical_authors_distinct(self):
        TextEvidence.objects.filter(pk=self.text.pk).update(uploaded_by=self.owner)
        current = self.case
        graph, _ = capture(current)
        source = graph["records"]["cases.case"][0]["owner_id"]
        owners = {source}
        for _ in range(2):
            current.delete()
            with transaction.atomic():
                current = insert(graph, self.owner, "Restored case", {})
            graph, _ = capture(current)
            owner = graph["records"]["cases.case"][0]["owner_id"]
            self.assertNotIn(owner, owners)
            owners.add(owner)
            self.assertEqual({actor["key"] for actor in graph["actors"]}, owners)
            self.assertEqual(
                graph["records"]["text.textevidence"][0]["uploaded_by_id"], source
            )
            repeated, _ = capture(current)
            self.assertEqual(repeated["actors"], graph["actors"])

    def test_saved_chat_question_limit_in_both_package_formats(self):
        chat = EvidenceChat.objects.create(
            case=self.case, title="Saved review", created_by=self.owner
        )
        ChatTurn.objects.create(
            case=self.case,
            chat=chat,
            asked_by=self.owner,
            ordinal=1,
            question="é" * 2000,
            status=ChatTurn.Status.COMPLETE,
            mode="full",
            plan={"review_version": 1},
            submission_id=uuid4(),
        )
        graph, _ = capture(self.case)
        turn = graph["records"]["core.chatturn"][0]
        self.assertEqual(turn["question"], "é" * 2000)
        turn["question"] += "?"
        with self.assertRaisesMessage(GraphError, "Invalid saved chat state"):
            validate(graph)
        with DiskRecords.open(1024**2) as records:
            for label, rows in graph["records"].items():
                for row in rows:
                    records.add(label, row)
            with self.assertRaisesMessage(GraphError, "Invalid saved chat state"):
                validate({**graph, "records": records})

    def test_roundtrip_preserves_note_author_and_saved_citation(self):
        thread = EvidenceChat.objects.create(
            case=self.case, title="Question thread", created_by=self.owner
        )
        turn = ChatTurn.objects.create(
            case=self.case,
            chat=thread,
            asked_by=self.editor,
            ordinal=1,
            question="What is recorded?",
            status=ChatTurn.Status.COMPLETE,
            mode="full",
            plan={
                "review_version": 3,
                "explicit_population_review": True,
                "agent_callback": {"token": "old synthetic delivery"},
            },
            submission_id=uuid4(),
        )
        locator = next(corpus.discover(self.case, False))
        source = ChatSource.objects.create(
            case=self.case,
            turn=turn,
            key=locator["key"],
            locator=locator,
            record_key=locator["record_key"],
            evidence_kind="text",
            evidence_id=self.text.pk,
        )
        turn.answer = {
            "claims": [
                {
                    "text": "The observation opens with Original.",
                    "citations": [
                        {"key": source.key, "start": 0, "end": 8, "quote": "Original"}
                    ],
                }
            ]
        }
        turn.save(update_fields=["answer"])
        item = ImportantItem.objects.create(
            case=self.case, evidence_kind="text", evidence_id=self.text.pk
        )
        note = ImportantNote.objects.create(
            item=item, author=self.editor, body="Historical, unmarked note."
        )
        self.assertTrue(services.reply_available(turn))
        source_at = self.text.created_at
        old_case = self.case.pk
        graph, files = capture(self.case)
        self.assertEqual(files, [])
        self.assertEqual(graph["available_replies"], [str(turn.pk)])
        self.assertNotIn("agent_callback", graph["records"]["core.chatturn"][0]["plan"])
        self.case.delete()
        with transaction.atomic():
            restored = insert(graph, self.importer, "Destination case", {})

        self.assertEqual(restored.pk, old_case)
        self.assertEqual(restored.owner, self.importer)
        self.assertEqual(restored.name, "Destination case")
        self.assertFalse(restored.external_ai_enabled)
        self.assertFalse(restored.memberships.exists())
        text = TextEvidence.objects.get(pk=self.text.pk)
        self.assertEqual(text.sha256, self.text.sha256)
        self.assertEqual(text.created_at, source_at)
        self.assertEqual(
            text.uploaded_by.historical_attribution.label, self.editor.username
        )
        restored_note = ImportantNote.objects.get(pk=note.pk)
        self.assertEqual(restored_note.created_at, note.created_at)
        self.assertEqual(restored_note.author, text.uploaded_by)
        restored_turn = ChatTurn.objects.get(pk=turn.pk)
        self.assertEqual(
            services.inspect_turn(restored_turn)["claims"][0]["citations"][0]["quote"],
            "Original",
        )
        reexported, _ = capture(restored)
        self.assertEqual(
            reexported["records"]["core.importantnote"][0]["author_id"],
            graph["records"]["core.importantnote"][0]["author_id"],
        )

    def _search_turn(self):
        return ChatTurn.objects.create(
            case=self.case,
            chat=EvidenceChat.objects.create(
                case=self.case, title="Source checks", created_by=self.owner
            ),
            asked_by=self.editor,
            ordinal=1,
            question="Which case details are recorded?",
            status=ChatTurn.Status.COMPLETE,
            submission_id=uuid4(),
        )

    def test_roundtrip_preserves_search_citations_and_their_typed_targets(self):
        self.case.description = "Synthetic case details."
        self.case.save(update_fields=["description"])
        person = Person.objects.create(case=self.case, first_name="Harper")
        other = Person.objects.create(case=self.case, first_name="Quinn")
        account = SocialAccount.objects.create(
            person=person, platform="Example", username="synthetic_handle"
        )
        vehicle = Vehicle.objects.create(case=self.case, make="Example")
        poi = PointOfInterest.objects.create(
            person=person, created_by=self.owner, latitude=12, longitude=34
        )
        note = ImportantNote.objects.create(
            item=ImportantItem.objects.create(
                case=self.case, evidence_kind="text", evidence_id=self.text.pk
            ),
            author=self.editor,
            body="Recorded separately.",
        )
        result = AnalysisResult.objects.create(
            case=self.case,
            run=AnalysisRun.objects.create(
                case=self.case,
                requested_by=self.editor,
                operation="entities",
                method_version="1",
                status="complete",
                inputs=snapshot_sources(
                    self.case, [{"kind": "text", "id": self.text.pk}]
                ),
            ),
            data={"items": []},
        )
        review = AnalysisReview.objects.create(
            case=self.case,
            result=result,
            reviewed_by=self.editor,
            decision="unresolved",
            comment="Requires another source.",
        )
        turn = self._search_turn()
        citations = []
        for surface, kind, target in (
            ("case", "", self.case),
            ("review", "", review),
            ("note", "", note),
            ("record", "person", person),
            ("record", "vehicle", vehicle),
            ("record", "poi", poi),
            ("social", "person", account),
        ):
            source = SimpleNamespace(surface=surface, kind=kind, source_key=target.pk)
            found = material.read(self.case, source)
            source_row(turn, found.locator, "context").save()
            quote = found.text.splitlines()[0]
            citations.append(
                {
                    "key": found.locator["key"],
                    "start": 0,
                    "end": len(quote),
                    "quote": quote,
                }
            )
        turn.answer = {"claims": [{"text": "Sources on file.", "citations": citations}]}
        turn.save(update_fields=["answer"])
        graph, _ = capture(self.case)
        self.assertEqual(graph["unavailable"], [])
        self.assertEqual(graph["available_replies"], [str(turn.pk)])
        with DiskRecords.open(1024**2) as records:
            large, _ = capture(self.case, records=records)
            validate(large)

        def edit_source(target):
            changed = deepcopy(graph)
            source = next(
                row
                for row in changed["records"]["core.chatsource"]
                if row["locator"]["pk"] == str(target.pk)
            )
            return changed, source

        for target in (self.case, review, note, person, vehicle, poi, account):
            with self.subTest(target=target._meta.label):
                changed, source = edit_source(target)
                source["evidence_id"] = str(other.pk)
                with self.assertRaisesMessage(
                    GraphError, "does not match its search locator"
                ):
                    validate(changed)
        changed, source = edit_source(review)
        source["locator"]["item_index"] = 0
        with self.assertRaisesMessage(GraphError, "different target"):
            validate(changed)
        changed, source = edit_source(note)
        source["locator"]["dependencies"] = []
        with self.assertRaisesMessage(GraphError, "different target"):
            validate(changed)
        changed, source = edit_source(account)
        source["evidence_id"] = source["locator"]["evidence_id"] = str(other.pk)
        source["record_key"] = source["locator"]["record_key"] = f"person:{other.pk}"
        with self.assertRaisesMessage(GraphError, "different person"):
            validate(changed)
        self.case.delete()
        with transaction.atomic():
            restored = insert(graph, self.importer, "Renamed case", {})
        available = services.inspect_turn(ChatTurn.objects.get(pk=turn.pk))
        self.assertEqual(
            [ref["quote"] for ref in available["claims"][0]["citations"]],
            [ref["quote"] for ref in citations],
        )
        self.assertEqual(capture(restored)[0]["unavailable"], [])

    def test_account_citation_cannot_cross_case_or_cascade_to_another_case(self):
        foreign = Case.objects.create(owner=self.owner, name="Unrelated case")
        person = Person.objects.create(case=foreign, first_name="Case outsider")
        account = SocialAccount.objects.create(
            person=person, platform="Example", username="other_handle"
        )
        found = material.read(
            foreign,
            SimpleNamespace(surface="social", kind="person", source_key=account.pk),
        )
        # Even a valid local person ID cannot authorize a foreign account.
        local = Person.objects.create(case=self.case, first_name="Local")
        found.locator.update(evidence_id=str(local.pk), record_key=f"person:{local.pk}")
        source_row(self._search_turn(), found.locator, "context").save()
        with self.assertRaisesMessage(GraphError, "outside the source case"):
            capture(self.case)
        self.case.delete()
        self.assertTrue(
            SocialAccount.objects.filter(pk=account.pk, person__case=foreign).exists()
        )

    def test_reply_note_requires_its_original_chat_turn(self):
        target = self._search_turn()
        note = ImportantNote.objects.create(
            item=ImportantItem.objects.create(case=self.case, chat_turn=target),
            author=self.owner,
            body="Compare these dates.",
        )
        turn = self._search_turn()
        found = material.read(
            self.case, SimpleNamespace(surface="note", kind="", source_key=note.pk)
        )
        source_row(turn, found.locator, "context").save()
        graph, _ = capture(self.case)
        graph["records"]["core.chatsource"][0]["locator"]["chat_turn_id"] = str(turn.pk)
        with self.assertRaisesMessage(GraphError, "different target"):
            validate(graph)
        graph["records"]["core.importantitem"][0]["chat_turn_id"] = str(turn.pk)
        with self.assertRaisesMessage(GraphError, "cites a note on itself"):
            validate(graph)

    def test_roundtrip_preserves_written_attribution_and_saved_paste(self):
        writer = Person.objects.create(case=self.case, first_name="Case writer")
        segment = self.text.body[:8]
        attribution = WrittenAttribution.objects.create(
            case=self.case,
            person=writer,
            text_evidence=self.text,
            start=0,
            end=len(segment),
            source_sha256=self.text.sha256,
            text_sha256=sha256(segment.encode()).hexdigest(),
            confirmed=True,
            attributed_by=self.editor,
        )
        (source,) = iter_written_reference_snapshots(self.case)
        pasted_text = "Questioned writing, as entered.\n  Another line."
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.editor,
            operation="full_writing_search",
            method_version="1",
            status=AnalysisRun.Status.COMPLETE,
            inputs=[source],
            parameters={"writing_scope": {"pasted_text": pasted_text}},
        )
        AnalysisResult.objects.create(
            case=self.case, run=run, data={"summary": "Closest writing style."}
        )
        graph, files = capture(self.case)
        self.assertEqual(files, [])
        with DiskRecords.open(1024**2) as records:
            for model, rows in graph["records"].items():
                for row in rows:
                    records.add(model, row)
            with self.assertNumQueries(0):
                validate({**graph, "records": records})

        changed = deepcopy(graph)
        changed["records"]["text.writtenattribution"][0]["text_sha256"] = "0" * 64
        with self.assertRaisesMessage(
            GraphError, "no longer matches its retained source"
        ):
            validate(changed)

        self.case.delete()
        with transaction.atomic():
            restored = insert(graph, self.importer, "Destination case", {})
        actual = WrittenAttribution.objects.get(case=restored, pk=attribution.pk)
        self.assertEqual(actual.person_id, writer.pk)
        self.assertEqual(actual.text_evidence_id, self.text.pk)
        self.assertEqual(
            actual.attributed_by.historical_attribution.label, self.editor.username
        )
        saved = AnalysisRun.objects.get(case=restored, pk=run.pk)
        self.assertEqual(saved.parameters["writing_scope"]["pasted_text"], pasted_text)
        self.assertEqual(saved.inputs, [source])

    def test_wrong_case_written_attribution_source_blocks_deletion(self):
        writer = Person.objects.create(case=self.case, first_name="Case writer")
        other_case = Case.objects.create(owner=self.owner, name="Separate case")
        other = TextEvidence.objects.create(
            case=other_case,
            uploaded_by=self.owner,
            title="Separate writing",
            body="Text",
        )
        attribution = WrittenAttribution.objects.create(
            case=self.case,
            person=writer,
            text_evidence=self.text,
            start=0,
            end=8,
            source_sha256=self.text.sha256,
            text_sha256=sha256(self.text.body[:8].encode()).hexdigest(),
            attributed_by=self.editor,
        )
        rows = WrittenAttribution.objects.filter(pk=attribution.pk)
        self.assertFalse(outside_case(rows, self.case.pk))
        rows.update(text_evidence=other)
        self.assertTrue(outside_case(rows, self.case.pk))

    def test_transfer_checks_written_email_offsets_against_body(self):
        with TemporaryDirectory() as directory, self.settings(MEDIA_ROOT=directory):
            body = "Body starts here. The extracted header is separate."
            text = f"From: writer@example.test\nSubject: Sample\n\n{body}"
            document = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.editor,
                title="Retained letter",
                file=ContentFile(text.encode(), name="letter.eml"),
            )
            run = AnalysisRun.objects.create(
                case=self.case,
                requested_by=self.editor,
                operation="native_text",
                method_version="1",
                status=AnalysisRun.Status.COMPLETE,
            )
            result = AnalysisResult.objects.create(
                case=self.case, run=run, data={"summary": "Retained email text."}
            )
            passage = ExtractedPassage.objects.create(
                case=self.case,
                result=result,
                kind="document",
                evidence_id=document.pk,
                evidence_sha256=document.sha256,
                text=text,
            )
            writer = Person.objects.create(case=self.case, first_name="Case writer")
            WrittenAttribution.objects.create(
                case=self.case,
                person=writer,
                passage=passage,
                start=0,
                end=4,
                source_sha256=sha256(text.encode()).hexdigest(),
                text_sha256=sha256(body[:4].encode()).hexdigest(),
                attributed_by=self.editor,
            )
            graph, _ = capture(self.case)
            record = graph["records"]["text.writtenattribution"][0]
            record["text_sha256"] = sha256(text[:4].encode()).hexdigest()
            with self.assertRaisesMessage(
                GraphError, "no longer matches its retained source"
            ):
                validate(graph)

    def test_roundtrip_preserves_voice_note_original_and_legacy_message_shape(self):
        with TemporaryDirectory() as directory, self.settings(MEDIA_ROOT=directory):
            sender = Person.objects.create(case=self.case, first_name="Sender")
            recipient = Person.objects.create(case=self.case, first_name="Recipient")
            originals = {"case": self.case, "uploaded_by": self.editor}
            recording = b"Synthetic voice note bytes"
            audio = AudioEvidence.objects.create(
                **originals,
                title="Retained audio",
                file=ContentFile(recording, name="voice-note.m4a"),
            )
            direction = {"sender": sender, "recipient": recipient}
            note = TextMessageEvidence.objects.create(
                **originals, **direction, title="Voice note", voice_note=audio
            )
            text = TextMessageEvidence.objects.create(
                **originals, **direction, title="Text message", body="Text follows"
            )
            graph, (file,) = capture(self.case)
            messages = {
                row["id"]: row for row in graph["records"]["phone.textmessageevidence"]
            }
            self.assertEqual(messages[str(note.pk)]["voice_note_id"], str(audio.pk))
            self.assertNotIn("voice_note_id", messages[str(text.pk)])
            with DiskRecords.open(1024**2) as records:
                for model, rows in graph["records"].items():
                    for row in rows:
                        records.add(model, row)
                with self.assertNumQueries(0):
                    validate({**graph, "records": records})

            inconsistent = deepcopy(graph)
            inconsistent["files"][0]["sha256"] = "0" * 64
            inconsistent["records"]["audio.audioevidence"][0]["sha256"] = "0" * 64
            with self.assertRaisesMessage(GraphError, "no longer matches its checksum"):
                validate(inconsistent)

            self.case.delete()
            storage_key = audio.file.storage.save(
                original_upload_path(audio, audio.original_filename),
                ContentFile(recording),
            )
            with transaction.atomic():
                insert(
                    graph, self.importer, "Destination case", {file["id"]: storage_key}
                )

            restored = TextMessageEvidence.objects.get(pk=note.pk)
            self.assertEqual(restored.original_bytes(), note.original_bytes())
            self.assertEqual(restored.sha256, note.sha256)
            with restored.voice_note.file.open("rb") as original:
                self.assertEqual(original.read(), recording)

    @override_settings(PANDECT_GEOCODER_LOCAL=False)
    def test_roundtrip_preserves_saved_possible_trip_citation(self):
        EmailAddress.objects.create(
            user=self.owner, email="owner@example.test", verified=True
        )
        vehicle = Vehicle.objects.create(case=self.case, make="Test vehicle")
        start = datetime(2026, 11, 30, tzinfo=UTC)
        for index, address in enumerate(("Hill Street", "East Avenue", "Pier Road")):
            VehicleLocationEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                vehicle=vehicle,
                title=address,
                address=address,
                observed_at=start + timedelta(minutes=index * 5),
            )
        (generation,) = prepare_case_trips(self.owner, self.case.pk)
        self.assertEqual(
            process_trips(str(generation.pk), str(generation.token)), "queued"
        )
        generation.refresh_from_db()
        self.assertEqual(
            process_trips(str(generation.pk), str(generation.token)), "complete"
        )
        material = read_trip_material(
            self.case,
            citation_trips(self.case).get().pk,
            0,
            corpus.MAX_WINDOW,
            through=timezone.now(),
        )
        thread = EvidenceChat.objects.create(
            case=self.case, title="Trip question", created_by=self.owner
        )
        turn = ChatTurn.objects.create(
            case=self.case,
            chat=thread,
            asked_by=self.owner,
            ordinal=1,
            question="Where was the vehicle recorded?",
            status=ChatTurn.Status.COMPLETE,
            submission_id=uuid4(),
        )
        source = source_row(turn, material.locator, "context")
        source.save()
        quote = "Hill Street"
        offset = material.text.index(quote)
        turn.answer = {
            "claims": [
                {
                    "text": "The first observation was on Hill Street.",
                    "citations": [
                        {
                            "key": source.key,
                            "start": offset,
                            "end": offset + len(quote),
                            "quote": quote,
                        }
                    ],
                }
            ]
        }
        turn.save(update_fields=["answer"])
        graph, _ = capture(self.case)
        self.assertEqual(graph["available_replies"], [str(turn.pk)])
        modified = deepcopy(graph)
        modified["records"]["core.chatsource"][0]["evidence_id"] = str(uuid4())
        with self.assertRaisesMessage(GraphError, "does not match its trip locator"):
            validate(modified)

        self.case.delete()
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            insert(graph, self.importer, "Destination case", {})
        restored_turn = ChatTurn.objects.get(pk=turn.pk)
        self.assertEqual(
            services.inspect_turn(restored_turn)["claims"][0]["citations"][0]["quote"],
            quote,
        )

    def test_roundtrip_keeps_analysis_provenance_without_provider_approval(self):
        historical_execution = {
            "backend": "gateway",
            "location": "external",
            "model": "gpt-4.1-mini",
            "provider": "openai",
            "purpose": "text",
        }
        execution = historical_execution | {
            "account": "synthetic-account",
            "gateway": "synthetic-gateway",
            "key_alias": "synthetic-alias",
        }
        approval = {
            "revision": str(uuid4()),
            "approved_by": str(self.owner.pk),
            "approved_at": "2026-11-30T12:00:00+00:00",
        }
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.owner,
            operation="content_events",
            method_version="1",
            parameters={"_execution": execution, "_external_approval": approval},
            inputs=[
                {"id": str(self.text.pk), "kind": "text", "sha256": self.text.sha256}
            ],
            external_processing=True,
            status=AnalysisRun.Status.COMPLETE,
        )
        provenance = {
            "method_version": run.method_version,
            "operation": run.operation,
            "external_processing": True,
            "source_inputs": run.inputs,
            "execution": historical_execution,
        }
        original_provenance = provenance | {
            "execution": execution,
            "external_approval": approval,
        }
        result = AnalysisResult.objects.create(
            case=self.case,
            run=run,
            data={"summary": "Saved external result"},
            provenance=original_provenance,
        )
        with CaptureQueriesContext(connection) as queries:
            graph, _ = capture(self.case)
        self.assertEqual(
            graph["records"]["core.analysisresult"][0]["provenance"], provenance
        )
        projection = next(
            query["sql"].split(" FROM ", 1)[0]
            for query in queries
            if 'SELECT "core_analysisresult"."id"' in query["sql"]
        )
        self.assertNotIn('"core_analysisrun"."inputs"', projection)
        result.refresh_from_db()
        self.assertEqual(result.provenance, original_provenance)
        for field, value in (("external_approval", approval), ("execution", execution)):
            with self.subTest(field=field):
                modified = deepcopy(graph)
                modified["records"]["core.analysisresult"][0]["provenance"][field] = (
                    value
                )
                with self.assertRaisesMessage(
                    GraphError, "Invalid saved analysis provenance"
                ):
                    validate(modified)

        with DiskRecords.open(1024**2) as records:
            disk_graph, _ = capture(self.case, records=records)
            self.case.delete()
            with transaction.atomic():
                insert(disk_graph, self.importer, "Destination case", {})
        self.assertEqual(
            AnalysisResult.objects.get(pk=result.pk).provenance, provenance
        )

    def test_transfer_rebuilds_finding_visibility_without_changing_package_fields(self):
        inputs = snapshot_sources(self.case, [{"kind": "text", "id": self.text.pk}])
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.owner,
            operation="spatial_groups",
            method_version="test.v1",
            inputs=inputs,
            status="complete",
        )
        result = AnalysisResult.objects.create(
            case=self.case,
            run=run,
            data={
                "items": [
                    {
                        "label": "Spatial group 1",
                        "text": "One reported observation",
                        "values": {"Observations": "1"},
                        "source_ids": [inputs[0]["id"]],
                        "anchors": [],
                    }
                ]
            },
        )
        project_result(result)
        finding = result.findings.get()
        self.assertEqual(finding.catalogue_visibility, "run_detail")
        graph, _ = capture(self.case)
        self.assertNotIn(
            "catalogue_visibility", graph["records"]["core.analysisfinding"][0]
        )
        self.case.delete()
        with transaction.atomic():
            insert(graph, self.importer, "Restored case", {})
        restored = AnalysisFinding.objects.get(pk=finding.pk)
        self.assertEqual(restored.catalogue_visibility, "run_detail")

    def test_retains_report_when_all_direct_messages_are_archived(self):
        first = Person.objects.create(case=self.case, first_name="First")
        second = Person.objects.create(case=self.case, first_name="Second")
        message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            sender=first,
            recipient=second,
            occurred_at=datetime(2026, 11, 30, 12, 0, tzinfo=UTC),
            title="Direct message",
            body="Synthetic archive fixture",
        )
        pair = ConversationPairRevision.objects.get(case=self.case)
        report = DailyConversationReport.objects.create(
            case=self.case,
            pair=pair,
            day=date(2026, 11, 30),
            configuration="UTC",
            digest="a" * 64,
            source_ids=[str(message.pk)],
            source_count=1,
            status=DailyConversationReport.Status.COMPLETE,
            result={"summary": "Saved summary."},
        )
        TextMessageEvidence.objects.filter(pk=message.pk).update(
            is_archived=True,
            archive_changed_by=self.editor,
            archive_changed_at=datetime(2026, 11, 30, 13, 0, tzinfo=UTC),
        )
        graph, _ = capture(self.case)
        modified = deepcopy(graph)
        pair_record = modified["records"]["phone.conversationpairrevision"][0]
        pair_record["first_person_id"], pair_record["second_person_id"] = (
            pair_record["second_person_id"],
            pair_record["first_person_id"],
        )
        with self.assertRaisesMessage(GraphError, "conversation pair is out of order"):
            validate(modified)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ConversationPairRevision.objects.filter(pk=pair.pk).update(
                first_person_id=pair.second_person_id,
                second_person_id=pair.first_person_id,
            )
        self.case.delete()
        with transaction.atomic():
            restored = insert(graph, self.importer, "Destination case", {})
        restored_message = TextMessageEvidence.objects.get(pk=message.pk)
        self.assertTrue(restored_message.is_archived)
        self.assertEqual(restored_message.sha256, message.sha256)
        restored_report = DailyConversationReport.objects.get(pk=report.pk)
        self.assertEqual(restored_report.pair.case, restored)
        self.assertNotEqual(restored_report.pair_id, pair.pk)
        self.assertEqual(restored_report.source_ids, [str(message.pk)])

    def test_rejects_hostile_fields_and_duplicate_or_cross_case_records(self):
        graph, _ = capture(self.case)
        for field, value in (
            ("source_url", "javascript:alert(1)"),
            ("body", "Changed original"),
            ("case_id", str(uuid4())),
        ):
            with self.subTest(field=field):
                modified = deepcopy(graph)
                modified["records"]["text.textevidence"][0][field] = value
                with self.assertRaises(GraphError):
                    validate(modified)
        with self.assertRaises(IntegrityError), transaction.atomic():
            insert(graph, self.importer, "Collision", {})
        self.assertEqual(Case.objects.get(pk=self.case.pk).owner, self.owner)

    def test_reports_running_work_as_omitted(self):
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.owner,
            operation="native_text",
            method_version="1",
            parameters={"phase": "preview"},
            status=AnalysisRun.Status.RUNNING,
        )
        summary, omissions = inventory(self.case)
        graph, _ = capture(self.case)
        self.assertEqual(summary["active_evidence"], 1)
        self.assertEqual(omissions, graph["omissions"])
        self.assertEqual(omissions, {"core.analysisrun": 1})
        self.assertNotIn("core.analysisrun", graph["records"])
        self.assertTrue(AnalysisRun.objects.filter(pk=run.pk).exists())
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())

    def test_unpublished_message_preview_is_omitted_without_consuming_draft(self):
        draft = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.owner,
            operation="imessage_import",
            method_version="2",
            parameters={"phase": "preview", "timezone": "UTC"},
            status=AnalysisRun.Status.COMPLETE,
        )
        draft_result = AnalysisResult.objects.create(
            case=self.case,
            run=draft,
            data={"summary": "Draft conversation preview."},
        )
        graph, _ = capture(self.case)
        self.assertEqual(graph["omissions"], {"core.analysisrun": 1})
        self.assertNotIn("core.analysisresult", graph["records"])
        self.assertTrue(AnalysisResult.objects.filter(pk=draft_result.pk).exists())

    def test_export_preserves_confirmed_message_import_participants(self):
        EmailAddress.objects.create(
            user=self.owner, email="source-owner@example.test", verified=True
        )
        account = Person.objects.create(case=self.case, first_name="Export account")
        source = StringIO(newline="")
        writer = DictWriter(source, HEADERS)
        writer.writeheader()
        writer.writerow(
            {
                "Chat Session": "Synthetic correspondent",
                "Message ID": "synthetic-message",
                "Message Date": "2026-07-29 21:23:10",
                "Service": "iMessage",
                "Type": "Incoming",
                "Sender ID": "15555550101",
                "Text": "A retained message.",
            }
        )
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            preview, _ = start_preview(
                self.owner,
                self.case.pk,
                {
                    "file": ContentFile(
                        source.getvalue().encode(), name="messages.csv"
                    ),
                    "submission_id": uuid4(),
                    "timezone": "UTC",
                },
            )
            process_run(preview.pk)
            people = {
                "account": {"id": str(account.pk), "create": None},
                "correspondent": {
                    "id": str(uuid5(preview.pk, "correspondent")),
                    "create": {"first_name": "Correspondent"},
                },
            }
            run, _ = confirm_import(self.owner, self.case.pk, preview.pk, people)
            process_run(run.pk)
            run.refresh_from_db()
            self.assertEqual(run.status, AnalysisRun.Status.COMPLETE, run.error_code)

            graph, _ = capture(self.case)
            imported = next(
                record
                for record in graph["records"]["core.analysisrun"]
                if record["id"] == str(run.pk)
            )
            self.assertEqual(imported["parameters"]["people"], people)
            self.assertEqual(len(graph["records"]["phone.communicationcontext"]), 1)
            self.assertEqual(graph["unavailable"], [])

            foreign_case = Case.objects.create(owner=self.importer, name="Other case")
            foreign = Person.objects.create(
                case=foreign_case, first_name="Other person"
            )
            cases = (
                ("invalid", "Invalid record identity"),
                (str(foreign.pk), "A saved source points outside the source case"),
            )
            parameters = deepcopy(run.parameters)
            for identifier, error in cases:
                with self.subTest(error=error):
                    parameters["people"]["account"]["id"] = identifier
                    AnalysisRun.objects.filter(pk=run.pk).update(parameters=parameters)
                    with self.assertRaisesMessage(GraphError, error):
                        capture(self.case)

            missing = str(uuid4())
            parameters["people"]["account"]["id"] = missing
            AnalysisRun.objects.filter(pk=run.pk).update(parameters=parameters)
            historical, _ = capture(self.case)
            self.assertEqual(
                historical["unavailable"], [{"model": "people.person", "id": missing}]
            )

    def test_restores_file_original_and_composite_call_addition(self):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            first = Person.objects.create(case=self.case, first_name="First")
            second = Person.objects.create(case=self.case, first_name="Second")
            call = PhoneCallEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                sender=first,
                recipient=second,
                title="Call",
            )
            audio = CallEvidenceAttachment.objects.create(
                case=self.case,
                phone_call=call,
                uploaded_by=self.editor,
                transcript="Retained transcript",
                file=ContentFile(b"recorded bytes", name="recording.wav"),
            )
            doc = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.editor,
                title="Document",
                file=ContentFile(b"original bytes", name="original.txt"),
            )
            graph, descriptors = capture(self.case)
            self.assertEqual(
                {row["model"]: row["sha256"] for row in descriptors},
                {
                    "callevidenceattachment": audio.audio_sha256,
                    "documentevidence": doc.sha256,
                },
            )
            destination = {}
            for row in descriptors:
                key = f"evidence/cases/{self.case.pk}/{row['model']}/{uuid4().hex}"
                path = Path(directory) / key
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes((Path(directory) / row["key"]).read_bytes())
                destination[row["id"]] = key
            self.case.delete()
            with transaction.atomic():
                insert(graph, self.importer, "Hosted", destination)
            restored_audio = CallEvidenceAttachment.objects.get(pk=audio.pk)
            self.assertEqual(restored_audio.sha256, audio.sha256)
            self.assertEqual(restored_audio.original_bytes(), audio.original_bytes())
            with DocumentEvidence.objects.get(pk=doc.pk).file.open("rb") as original:
                self.assertEqual(original.read(), b"original bytes")

    def test_transfer_checks_imported_call_row_and_party_attribution(self):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            document = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title="Call history original",
                file=ContentFile(b"synthetic call history", name="calls.csv"),
            )
            source = CallImportSource.objects.create(
                case=self.case, label="Line", created_by=self.owner
            )
            batch = CallHistoryImport.objects.create(
                case=self.case,
                document=document,
                source=source,
                source_sha256=document.sha256,
                source_label=source.label,
                uploaded_by=self.owner,
                requested_by=self.owner,
                timezone="UTC",
                parser_version="test.v1",
                status=CallHistoryImport.Status.COMPLETED,
            )
            row = CallHistoryRow.objects.create(
                batch=batch,
                number=2,
                kind="phone-call",
                direction="outgoing",
                occurred_at=datetime(2026, 11, 30, 12, tzinfo=UTC),
                disposition=CallHistoryRow.Disposition.PUBLISHED,
            )
            person = Person.objects.create(case=self.case, first_name="Caller")
            PhoneCallEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title="Imported call",
                import_row=row,
                occurred_at=row.occurred_at,
                sender=person,
            )
            CallPersonLink.objects.create(
                row=row, role="sender", person=person, linked_by=self.owner
            )
            graph, _ = capture(self.case)

        with self.assertNumQueries(0):
            validate(graph)
        for field, value in (
            ("disposition", "held"),
            ("disposition", ""),
            ("issue", "Timestamp was ambiguous"),
        ):
            with self.subTest(field=field, value=value):
                modified = deepcopy(graph)
                modified["records"]["phone.callhistoryrow"][0][field] = value
                with self.assertRaisesMessage(GraphError, "call does not match"):
                    validate(modified)

        modified = deepcopy(graph)
        calls = modified["records"]["phone.phonecallevidence"]
        calls.append({**calls[0], "id": str(uuid4())})
        modified["summary"]["records"] += 1
        modified["summary"]["active_evidence"] += 1
        with self.assertRaisesMessage(GraphError, "same source row"):
            validate(modified)

        label = "phone.callpersonlink"
        with DiskRecords.open(1024**2) as records:
            for model, rows in graph["records"].items():
                for record in rows:
                    records.add(model, record)
            disk_graph = {**graph, "records": records}
            with self.assertNumQueries(0):
                validate(disk_graph)
            link = next(iter(records[label]))
            records.replace(label, {**link, "role": "recipient"})
            with self.assertRaisesMessage(GraphError, "call party link does not match"):
                validate(disk_graph)
            records.replace(label, link)
            with self.assertNumQueries(0):
                validate(disk_graph)

    def test_large_transfer_requires_group_message_provenance_from_its_original(self):
        with TemporaryDirectory() as storage, self.settings(MEDIA_ROOT=storage):
            group_export, other_export = [
                DocumentEvidence.objects.create(
                    case=self.case,
                    uploaded_by=self.owner,
                    title=label,
                    file=ContentFile(label.encode(), name="synthetic.csv"),
                )
                for label in ("Group export", "Separate export")
            ]
            person = Person.objects.create(case=self.case, first_name="Sender")
            message = TextMessageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title="Group message",
                body="Synthetic group message",
                sender=person,
                group_source=group_export,
            )
            CommunicationContext.objects.create(
                case=self.case,
                message=message,
                source_document=group_export,
                source_sha256=group_export.sha256,
                source_row=1,
                source_start=0,
                source_end=1,
                parser_version="test.v1",
                timezone="UTC",
                raw_sender="Synthetic sender",
            )
            with DiskRecords.open(1024**2) as records:
                graph, _ = capture(self.case, records=records)
                label = "phone.communicationcontext"
                context = next(iter(records[label]))
                records.replace(
                    label,
                    context
                    | {
                        "source_document_id": str(other_export.pk),
                        "source_sha256": other_export.sha256,
                    },
                )
                with self.assertRaisesMessage(
                    GraphError, "group message's original source is missing"
                ):
                    validate(graph)
                records.replace(label, context)
                with self.assertNumQueries(0):
                    validate(graph)

    def test_transfer_verifies_screenshot_clock_with_available_original(self):
        person = Person.objects.create(case=self.case, first_name="Sender")
        message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title="Screenshot message",
            body="A retained message",
            sender=person,
            recipient=person,
            occurred_at=datetime(2026, 11, 30, 12, tzinfo=UTC),
        )
        ScreenshotMessageContext.objects.create(
            case=self.case,
            message=message,
            app="messenger",
            import_id=uuid4(),
            position=0,
            method_version="test.v1",
            time_source_kind="text",
            time_source_id=self.text.pk,
            time_source_sha256=self.text.sha256,
            time_set_by=self.owner,
            time_set_at=timezone.now(),
        )
        set_archive_attribution(self.text, self.owner, True)
        self.text.save(
            update_fields=("is_archived", "archive_changed_at", "archive_changed_by")
        )
        graph, _ = capture(self.case)
        modified = deepcopy(graph)
        modified["records"]["phone.screenshotmessagecontext"][0][
            "time_source_sha256"
        ] = "0" * 64
        with self.assertRaisesMessage(GraphError, "sent-time source checksum"):
            validate(modified)

        # A missing historical original stays explicitly unavailable.
        del graph["records"]["text.textevidence"]
        graph["summary"]["records"] -= 1
        graph["summary"]["archived_evidence"] -= 1
        graph["unavailable"].append(
            {"model": "text.textevidence", "id": str(self.text.pk)}
        )
        with self.assertNumQueries(0):
            validate(graph)

    def test_mitrail_gps_link_preserves_both_originals_in_transfer(self):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            files = {
                purpose: DocumentEvidence.objects.create(
                    case=self.case,
                    uploaded_by=self.owner,
                    title=f"Synthetic {purpose}",
                    file=ContentFile(purpose.encode(), name=f"{purpose}.csv"),
                )
                for purpose in ("observations", "gps")
            }
            batch = VehicleLocationImport.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                document=files["observations"],
                timezone="America/Toronto",
                completed_at=timezone.now(),
                status="complete",
            )
            observation = VehicleLocationEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                vehicle=Vehicle.objects.create(case=self.case, make="Synthetic"),
                title="Address observation",
                address="1 Test Street",
                import_batch=batch,
                source_row=2,
            )
            link = VehicleLocationGpsLink.objects.create(
                case=self.case,
                observation=observation,
                document=files["gps"],
                source_row=2,
                observation_sha256=observation.sha256,
                latitude="44.012345",
                longitude="-78.012345",
                timezone="UTC",
                observation_time_offset_minutes=-60,
            )
            deletion = plan_deletion(files["gps"], "document")
            self.assertFalse(deletion.blocker)
            affected = {entry["id"] for entry in deletion.entries}
            self.assertIn(str(link.pk), affected)
            self.assertNotIn(str(observation.pk), affected)
            graph, descriptors = capture(self.case)
            bad = deepcopy(graph)
            bad_link = bad["records"]["geo.vehiclelocationgpslink"][0]
            bad_link["observation_sha256"] = "0" * 64
            with self.assertRaisesMessage(GraphError, "Invalid retained miTrail GPS"):
                validate(bad)
            bad_link["observation_sha256"] = observation.sha256
            bad_link["observation_time_offset_minutes"] = -1441
            with self.assertRaisesMessage(GraphError, "Invalid retained miTrail GPS"):
                validate(bad)

            destination = {}
            for row in descriptors:
                key = f"evidence/cases/{self.case.pk}/{row['model']}/{uuid4().hex}"
                path = Path(directory) / key
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes((Path(directory) / row["key"]).read_bytes())
                destination[row["id"]] = key
            self.case.delete()
            with transaction.atomic():
                restored = insert(graph, self.importer, "Destination", destination)
            restored_link = active_mitrail_gps_links(restored).get()
            self.assertEqual(restored_link.pk, link.pk)
            self.assertEqual(restored_link.document_id, files["gps"].pk)
            self.assertEqual(restored_link.observation_time_offset_minutes, -60)
            self.assertEqual(
                restored_link.observation.original_bytes(), observation.original_bytes()
            )
            self.assertIsNone(restored_link.observation.latitude)
