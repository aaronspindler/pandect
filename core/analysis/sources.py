"""Resolved input records; queue messages contain IDs rather than these objects."""

import json
from dataclasses import dataclass
from uuid import NAMESPACE_URL, uuid5

from django.urls import reverse

from core.analysis.navigation import finding_url
from ui.navigation import call_attachment_url


def selection(value):
    parts = value.split(":")
    data = {"kind": parts[0], "id": parts[1]}
    if len(parts) > 2 and parts[2] != "-":
        data["attachment_id"] = parts[2]
    if len(parts) > 3:
        data["result_id"] = parts[3]
    if len(parts) > 4:
        data["geocode_candidate"] = int(parts[4])
    return data


def source_id(choice):
    """Stable virtual source keys let users review a selection before enqueueing."""
    identity = [
        choice["kind"],
        str(choice.get("id") or choice.get("evidence_id")),
        str(choice.get("attachment_id") or ""),
        str(choice.get("result_id") or ""),
        choice.get("geocode_candidate"),
    ]
    return str(uuid5(NAMESPACE_URL, json.dumps(identity)))


@dataclass(frozen=True)
class Source:
    id: str
    kind: str
    item: object
    attachment: object = None
    extracted_text: str | None = None
    derived_coordinates: tuple | None = None
    derived_result_id: str | None = None
    derived_run_id: str | None = None
    segments: tuple = ()
    geocode_candidate: int | None = None

    @property
    def text(self):
        if self.extracted_text is not None:
            return self.extracted_text
        if self.attachment is not None:
            return self.attachment.transcript
        return getattr(self.item, "body", "")

    @property
    def has_original_text(self):
        """Text that can be read directly, without a derived extraction."""
        return not self.derived_result_id and (
            self.kind == "text"
            or (self.kind == "text-message" and not self.item.voice_note_id)
            or (
                self.attachment is not None
                and getattr(self.attachment, "has_transcript", True)
            )
        )

    @property
    def coordinates(self):
        if getattr(self.item, "latitude", None) is not None:
            return float(self.item.latitude), float(self.item.longitude)
        return self.derived_coordinates

    @property
    def url(self):
        if self.derived_run_id:
            finding = self.geocode_candidate
            if finding is None:
                finding = self.segments[0]["finding_index"] if self.segments else 0
            return finding_url(self.item.case_id, self.derived_run_id, finding)
        return self.original_url

    @property
    def original_url(self):
        if self.attachment:
            return call_attachment_url(
                self.item.case_id, self.kind, self.item.pk, self.attachment.pk
            )
        return reverse(
            "core:evidence:detail",
            kwargs={
                "case_id": self.item.case_id,
                "kind": self.kind,
                "evidence_id": self.item.pk,
            },
        )

    def anchor(self, **position):
        anchor = {"source_id": str(self.id), **position}
        if self.derived_result_id:
            anchor["derived_result_id"] = self.derived_result_id
            if "start" in position and "end" in position:
                anchor["extraction_ranges"] = [
                    {
                        "finding_index": segment["finding_index"],
                        "start": max(position["start"], segment["start"])
                        - segment["start"],
                        "end": min(position["end"], segment["end"]) - segment["start"],
                        "original_anchors": segment["anchors"],
                    }
                    for segment in self.segments
                    if segment["start"] < position["end"]
                    and segment["end"] > position["start"]
                ]
        return anchor


def original_text_range(source, finding, operation):
    """Only one unambiguous, reproducible range can focus an original."""
    if source.has_original_text:
        return cited_text_range(source, finding, operation)


def cited_text_range(source, finding, operation):
    """Check an exact passage in an original or a pinned text extraction."""
    if not isinstance(finding, dict) or finding.get("source_ids") != [source.id]:
        return None
    anchors = finding.get("anchors")
    if (
        not isinstance(anchors, list)
        or len(anchors) != 1
        or not isinstance(anchors[0], dict)
    ):
        return None
    anchor = anchors[0]
    start, end = anchor.get("start"), anchor.get("end")
    if (
        type(start) is not int
        or type(end) is not int
        or not 0 <= start < end <= len(source.text)
        or anchor != source.anchor(start=start, end=end)
        or (
            operation in {"entities", "message_leads", "claim_comparison"}
            and source.text[start:end] != finding.get("text")
        )
    ):
        return None
    return start, end


def output(summary, *, items=None, metrics=None, warnings=None, outcome="complete"):
    """Common rendering shape for concrete operations, not an execution framework."""
    return {
        "summary": summary,
        "items": items or [],
        "metrics": metrics or {},
        "warnings": warnings or [],
        "outcome": outcome,
    }


def source_item(source, label, *, text="", anchors=None, values=None):
    return {
        "label": label,
        "text": text,
        "source_ids": [source.id],
        "anchors": anchors if anchors is not None else [source.anchor()],
        "values": values or {},
    }


def unsupported_source(source, reason):
    return source_item(source, "Unsupported retained input", values={"Status": reason})
