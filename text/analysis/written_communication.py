"""Case-scoped attribution and exact source snapshots for written passages."""

import re
from collections import defaultdict
from dataclasses import dataclass
from email.utils import getaddresses
from hashlib import sha256
from uuid import NAMESPACE_URL, UUID, uuid5

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import (
    Case,
    CharField,
    Exists,
    F,
    Func,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce
from django.http import Http404
from django.urls import reverse
from django.utils.crypto import constant_time_compare, salted_hmac

from cases.permissions import get_case_for_verified_user
from core.analysis.errors import AnalysisError
from core.analysis.navigation import finding_url
from core.analysis.published import published_passages
from core.evidence.queries import scoped_evidence
from people.models import Person
from text.models import WrittenAttribution

_EMAIL_HISTORY = re.compile(
    r"(?im)^[ \t]*(?:on [^\n]{1,500} wrote:|begin forwarded message:|"
    r"-{2,}[ \t]*(?:original|forwarded) message[ \t]*-{2,})[ \t]*$"
    r"|^[ \t]*from:[^\n]*\n[ \t]*(?:sent|date):"
)


@dataclass(frozen=True)
class WritingSource:
    case_id: UUID
    kind: str
    id: UUID
    evidence_kind: str
    evidence_id: UUID
    evidence_sha256: str
    title: str
    text: str
    source_type: str
    version: str
    result_id: UUID | None = None
    run_id: UUID | None = None
    item_index: int | None = None
    anchors: tuple = ()
    recorded_person_id: UUID | None = None
    recorded_email_body: bool = False

    @property
    def context(self):
        return self.evidence_kind, str(self.evidence_id)

    @property
    def url(self):
        return reverse(
            "core:evidence:detail",
            args=[self.case_id, self.evidence_kind, self.evidence_id],
        )

    @property
    def passage_url(self):
        if self.run_id is None:
            return self.url
        return finding_url(self.case_id, self.run_id, self.item_index)

    def snapshot(self, start=0, end=None):
        end = len(self.text) if end is None else end
        text = self._slice(start, end)
        return _snapshot(
            evidence_kind=self.evidence_kind,
            evidence_id=self.evidence_id,
            evidence_sha256=self.evidence_sha256,
            result_id=self.result_id,
            source_kind=self.kind,
            source_id=self.id,
            source_type=self.source_type,
            version=self.version,
            start=start,
            end=end,
            text_sha256=_digest(text),
            item_index=self.item_index,
            anchors=self.anchors,
        )

    def _slice(self, start, end):
        if (
            type(start) is not int
            or type(end) is not int
            or not 0 <= start < end <= len(self.text)
            or not self.text[start:end].strip()
        ):
            raise ValidationError(
                "Choose a nonempty span within the exact source text."
            )
        return self.text[start:end]


@dataclass(frozen=True)
class WritingReference:
    source: WritingSource
    start: int
    end: int
    person_id: UUID | None = None
    attribution: str | None = None
    attribution_id: UUID | None = None
    explicit: bool = False

    @property
    def text(self):
        return self.source._slice(self.start, self.end)

    @property
    def context(self):
        return self.source.context

    def snapshot(self):
        snapshot = self.source.snapshot(self.start, self.end)
        snapshot["written"].update(
            person_id=str(self.person_id) if self.person_id else None,
            attribution=self.attribution,
            attribution_id=str(self.attribution_id) if self.attribution_id else None,
            explicit=self.explicit,
        )
        return snapshot


def _digest(text):
    return sha256(text.encode()).hexdigest()


def _snapshot(
    *,
    evidence_kind,
    evidence_id,
    evidence_sha256,
    result_id,
    source_kind,
    source_id,
    source_type,
    version,
    start,
    end,
    text_sha256,
    item_index,
    anchors,
    person_id=None,
    attribution=None,
    attribution_id=None,
    explicit=False,
):
    return {
        "id": str(
            uuid5(
                NAMESPACE_URL,
                f"pandect:writing:{source_kind}:{source_id}:{start}:{end}",
            )
        ),
        "kind": evidence_kind,
        "evidence_id": str(evidence_id),
        "attachment_id": None,
        "result_id": str(result_id) if result_id else None,
        "review_id": None,
        "geocode_candidate": None,
        "sha256": evidence_sha256,
        "written": {
            "kind": source_kind,
            "source_id": str(source_id),
            "source_type": source_type,
            "version": version,
            "start": start,
            "end": end,
            "text_sha256": text_sha256,
            "item_index": item_index,
            "anchors": list(anchors),
            "person_id": str(person_id) if person_id else None,
            "attribution": attribution,
            "attribution_id": str(attribution_id) if attribution_id else None,
            "explicit": explicit,
        },
    }


def eligible_written_text(case):
    return scoped_evidence(case, "text").filter(is_archived=False)


def eligible_written_passages(case):
    originals = {
        kind: scoped_evidence(case, kind).filter(
            pk=OuterRef("evidence_id"),
            sha256=OuterRef("evidence_sha256"),
            is_archived=False,
        )
        for kind in ("document", "image")
    }
    return (
        published_passages(case)
        .filter(
            result__run__operation__in=("native_text", "ocr"),
            attachment_id__isnull=True,
        )
        .exclude(text="")
        .annotate(
            source_title=Case(
                *(
                    When(kind=kind, then=Subquery(query.values("title")[:1]))
                    for kind, query in originals.items()
                ),
                output_field=CharField(),
            ),
            source_filename=Coalesce(
                Subquery(originals["document"].values("original_filename")[:1]),
                Value(""),
                output_field=CharField(),
            ),
        )
        .filter(kind__in=originals, source_title__isnull=False)
    )


def eligible_writing_attributions(case):
    return WrittenAttribution.objects.filter(case=case, person__case=case).filter(
        Q(text_evidence_id__in=eligible_written_text(case).values("pk"))
        | Q(passage_id__in=eligible_written_passages(case).values("pk"))
    )


def _mailbox(value):
    local, separator, domain = value.strip().rpartition("@")
    return (local, domain.casefold()) if separator and local and domain else None


def _email_people(case):
    people = defaultdict(set)
    for person_id, email in (
        Person.objects.filter(case=case)
        .exclude(email="")
        .values_list("pk", "email")
        .iterator(chunk_size=128)
    ):
        if address := _mailbox(email):
            people[address].add(person_id)
    return people


def _email_body(text, people):
    headers, separator, body = text.partition("\n\n")
    senders = [
        line.removeprefix("From:")
        for line in headers.splitlines()
        if line.startswith("From:")
    ]
    if not separator or not body.strip() or len(senders) != 1:
        return body, None
    parsed = getaddresses(senders, strict=True)
    key = _mailbox(parsed[0][1]) if len(parsed) == 1 else None
    matches = people.get(key, ())
    return body, next(iter(matches)) if len(matches) == 1 else None


def _raw_text(item):
    if _digest(item.body) != item.sha256:
        raise AnalysisError("source_changed")
    return WritingSource(
        item.case_id,
        "text",
        item.pk,
        "text",
        item.pk,
        item.sha256,
        item.title,
        item.body,
        "text",
        item.sha256,
    )


def _extracted_source(row, case, people=None):
    source_type = row.kind
    body, person_id = row.text, None
    if (
        row.kind == "document"
        and row.source_filename.lower().endswith(".eml")
        and row.result.run.operation == "native_text"
    ):
        source_type = "email"
        body, person_id = _email_body(
            body, _email_people(case) if people is None else people
        )
    return WritingSource(
        row.case_id,
        "passage",
        row.pk,
        row.kind,
        row.evidence_id,
        row.evidence_sha256,
        row.source_title,
        body,
        source_type,
        _digest(row.text),
        result_id=row.result_id,
        run_id=row.result.run_id,
        item_index=row.item_index,
        anchors=tuple(row.anchors),
        recorded_person_id=person_id,
        recorded_email_body=source_type == "email" and row.body_format == "Plain text",
    )


def _passage_content(rows):
    return (
        rows.select_related("result__run")
        .only(
            "case_id",
            "kind",
            "evidence_id",
            "evidence_sha256",
            "text",
            "item_index",
            "anchors",
            "result_id",
            "result__run_id",
            "result__run__operation",
        )
        .annotate(
            body_format=Func(
                F("result__data"),
                Value("items"),
                Cast("item_index", CharField()),
                Value("values"),
                Value("Message body"),
                function="jsonb_extract_path_text",
                output_field=CharField(),
            )
        )
    )


def get_writing_source(case, kind, source_id):
    if kind == "text":
        rows = eligible_written_text(case).only("case_id", "title", "body", "sha256")
    elif kind == "passage":
        rows = _passage_content(eligible_written_passages(case))
    else:
        raise Http404("Writing source not found.")
    try:
        row = rows.get(pk=source_id)
    except rows.model.DoesNotExist, ValidationError, ValueError:
        raise Http404("Writing source not found.") from None
    if kind == "text":
        try:
            return _raw_text(row)
        except AnalysisError:
            raise Http404("Writing source unavailable.") from None

    from core.analysis.source_resolution import SourceResolutionCache

    original = (
        scoped_evidence(case, row.kind)
        .filter(pk=row.evidence_id, sha256=row.evidence_sha256, is_archived=False)
        .only("case_id", "file")
        .first()
    )
    if original is None:
        raise Http404("Writing source not found.")
    try:
        SourceResolutionCache(case).require_file(original)
    except AnalysisError:
        raise Http404("Writing source unavailable.") from None
    return _extracted_source(row, case)


def _source_filter(source):
    key = "text_evidence_id" if source.kind == "text" else "passage_id"
    return {key: source.id}


def attributions_for_source(case, source):
    return (
        eligible_writing_attributions(case)
        .filter(source_sha256=source.version, **_source_filter(source))
        .select_related("person")
        .order_by("start", "end")
    )


def attribution_revision(row):
    return salted_hmac(
        "writing.change", f"{row.pk}:{row.updated_at.isoformat()}", algorithm="sha256"
    ).hexdigest()


def assign_writing(
    actor,
    case_id,
    *,
    kind,
    source_id,
    person_id,
    start,
    end,
    confirmed=False,
    source_version=None,
    replace_revision="",
):
    """Pin the selected span to an investigator's case-scoped attribution."""
    if type(confirmed) is not bool:
        raise ValidationError("Choose a valid attribution.")
    with transaction.atomic():
        case = get_case_for_verified_user(actor.pk, case_id, edit=True, lock=True)
        source = get_writing_source(case, kind, source_id)
        if source_version is not None and source_version != source.version:
            raise ValidationError("The source changed. Review the passage again.")
        selected = source._slice(start, end)
        try:
            person = Person.objects.get(case=case, pk=person_id)
        except Person.DoesNotExist, ValidationError, ValueError:
            raise ValidationError("Choose a person in this case.") from None
        attributions = eligible_writing_attributions(case)
        if (
            source.result_id
            and attributions.filter(
                passage__kind=source.evidence_kind,
                passage__evidence_id=source.evidence_id,
            )
            .exclude(passage__result_id=source.result_id)
            .exists()
        ):
            raise ValidationError(
                "Use the same extraction as this source's existing attributions."
            )
        previous = attributions.filter(**_source_filter(source))
        if (
            previous.filter(start__lt=end, end__gt=start)
            .exclude(start=start, end=end)
            .exists()
        ):
            raise ValidationError(
                "Choose a span that does not overlap an earlier attribution."
            )
        existing = previous.filter(start=start, end=end).first()
        if existing or replace_revision:
            if not existing or not constant_time_compare(
                replace_revision, attribution_revision(existing)
            ):
                raise ValidationError(
                    "Review the current attribution and choose Change attribution "
                    "before replacing the writer or confirmation.",
                    code="attribution_changed",
                )
        row, _ = WrittenAttribution.objects.update_or_create(
            case=case,
            **_source_filter(source),
            start=start,
            end=end,
            defaults={
                "person": person,
                "source_sha256": source.version,
                "text_sha256": _digest(selected),
                "confirmed": confirmed,
                "attributed_by_id": actor.pk,
            },
        )
        return row


def _explicit_reference(source, row):
    return WritingReference(
        source,
        row.start,
        row.end,
        row.person_id,
        "confirmed" if row.confirmed else "recorded",
        row.pk,
        True,
    )


def _automatic_reference(source):
    if source.recorded_person_id is None or not source.recorded_email_body:
        return None
    history = _EMAIL_HISTORY.search(source.text)
    end = history.start() if history else len(source.text)
    if not source.text[:end].strip():
        return None
    return WritingReference(
        source,
        0,
        end,
        source.recorded_person_id,
        "recorded",
        uuid5(
            NAMESPACE_URL,
            f"pandect:recorded-email:{source.id}:{source.recorded_person_id}",
        ),
    )


def _explicit_snapshots(case, attribution_ids):
    rows = eligible_writing_attributions(case)
    if attribution_ids is not None:
        rows = rows.filter(pk__in=attribution_ids)
    rows = rows.annotate(
        email_source=Exists(
            scoped_evidence(case, "document").filter(
                pk=OuterRef("passage__evidence_id"), original_filename__iendswith=".eml"
            )
        )
    )
    for row in (
        rows.order_by("pk")
        .values(
            "pk",
            "person_id",
            "start",
            "end",
            "confirmed",
            "source_sha256",
            "text_sha256",
            "text_evidence_id",
            "text_evidence__sha256",
            "passage_id",
            "passage__kind",
            "passage__evidence_id",
            "passage__evidence_sha256",
            "passage__result_id",
            "passage__item_index",
            "passage__anchors",
            "email_source",
            "passage__result__run__operation",
        )
        .iterator(chunk_size=128)
    ):
        passage = row["passage_id"] is not None
        yield _snapshot(
            evidence_kind=row["passage__kind"] if passage else "text",
            evidence_id=row["passage__evidence_id"]
            if passage
            else row["text_evidence_id"],
            evidence_sha256=row["passage__evidence_sha256"]
            if passage
            else row["text_evidence__sha256"],
            result_id=row["passage__result_id"],
            source_kind="passage" if passage else "text",
            source_id=row["passage_id"] if passage else row["text_evidence_id"],
            source_type=(
                "email"
                if row["passage__kind"] == "document"
                and row["email_source"]
                and row["passage__result__run__operation"] == "native_text"
                else row["passage__kind"]
                if passage
                else "text"
            ),
            version=row["source_sha256"],
            start=row["start"],
            end=row["end"],
            text_sha256=row["text_sha256"],
            item_index=row["passage__item_index"],
            anchors=row["passage__anchors"] or (),
            person_id=row["person_id"],
            attribution="confirmed" if row["confirmed"] else "recorded",
            attribution_id=row["pk"],
            explicit=True,
        )


def _automatic_passages(case):
    assigned_documents = (
        eligible_writing_attributions(case)
        .filter(passage__kind="document")
        .values("passage__evidence_id")
    )
    return (
        _passage_content(
            eligible_written_passages(case)
            .filter(
                kind="document",
                result__run__operation="native_text",
                source_filename__iendswith=".eml",
            )
            .exclude(evidence_id__in=assigned_documents)
        )
        .order_by(
            "evidence_id", "-result__created_at", "-result_id", "item_index", "pk"
        )
        .distinct("evidence_id")
    )


def recorded_writing_reference(case, source):
    """Return the current automatic email attribution for a reviewed source."""
    if source.case_id != case.pk or (reference := _automatic_reference(source)) is None:
        return None
    # A newer extraction or manual assignment supersedes automatic attribution.
    current = (
        _automatic_passages(case)
        .filter(evidence_id=source.evidence_id)
        .values_list("pk", flat=True)
        .first()
    )
    return reference if current == source.id else None


def _automatic_snapshots(case):
    people = _email_people(case)
    if not people:
        return
    for row in _automatic_passages(case).iterator(chunk_size=1):
        reference = _automatic_reference(_extracted_source(row, case, people))
        if reference is not None:
            yield reference.snapshot()


def iter_written_reference_snapshots(case, *, excluded=(), attribution_ids=None):
    """Freeze source versions and ranges without retaining a corpus of text bodies."""
    excluded = {tuple(context) for context in excluded}
    requested = (
        {str(identifier) for identifier in attribution_ids}
        if attribution_ids is not None
        else None
    )
    for snapshot in _explicit_snapshots(case, requested):
        if (snapshot["kind"], snapshot["evidence_id"]) not in excluded:
            if requested is not None:
                requested.discard(snapshot["written"]["attribution_id"])
            yield snapshot
    if requested == set():
        return
    for snapshot in _automatic_snapshots(case):
        if (snapshot["kind"], snapshot["evidence_id"]) not in excluded and (
            requested is None or snapshot["written"]["attribution_id"] in requested
        ):
            yield snapshot


def reopen_written_reference(case, snapshot, *, saved=False):
    """Check exact retained source bytes and, for a new run, current attribution."""
    try:
        selection = snapshot["written"]
        source = get_writing_source(case, selection["kind"], selection["source_id"])
        if saved:
            person = selection["person_id"]
            attribution_id = selection["attribution_id"]
            reference = WritingReference(
                source,
                selection["start"],
                selection["end"],
                UUID(person) if person else None,
                selection["attribution"],
                UUID(attribution_id) if attribution_id else None,
                selection["explicit"],
            )
        elif selection["explicit"]:
            row = attributions_for_source(case, source).get(
                pk=selection["attribution_id"]
            )
            reference = _explicit_reference(source, row)
        elif selection["attribution_id"]:
            reference = recorded_writing_reference(case, source)
        else:
            reference = WritingReference(source, selection["start"], selection["end"])
        if reference is None:
            raise AnalysisError("source_changed")
        expected = reference.snapshot() | {
            key: value
            for key, value in (
                ("writer", str(reference.person_id) if reference.person_id else None),
                ("context", list(reference.context)),
                ("writing_type", reference.source.source_type),
                ("attribution", reference.attribution),
            )
            if key in snapshot
        }
        if any(snapshot[key] != value for key, value in expected.items()):
            raise AnalysisError("source_changed")
    except (
        WrittenAttribution.DoesNotExist,
        Http404,
        KeyError,
        ValidationError,
        ValueError,
    ):
        raise AnalysisError("source_changed") from None
    return reference
