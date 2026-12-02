"""Publish reviewed HTML attachment originals and their source-specific occurrences."""

from django.db.models import Q
from django.db.models.functions import Coalesce

from core.analysis.errors import AnalysisError
from core.evidence.types import KINDS
from core.storage import case_storage_key, verify_file_contents
from phone.message_import_files import (
    attachment_manifest_sha256,
    discard_review_files,
    publish_review_file,
    require_fresh_image_review,
    review_files,
)
from phone.models import MessageImageAttachment


class ImagePublication:
    def __init__(self, run, source, preview, summary, originals):
        self.preview = preview
        self.missing = 0
        self.omitted_messages = 0
        self.retained_archived_rows = []
        paths = set(summary["image_paths"])
        media_paths = summary.get("media_paths", {})
        self.evidence = {}
        self.archived = set()
        self.missing_paths = set()
        staged = review_files(preview)
        if not staged.keys() <= paths or run.parameters.get(
            "attachment_manifest_sha256"
        ) != attachment_manifest_sha256(preview):
            raise AnalysisError("imessage_invalid_confirmation")
        if staged:
            require_fresh_image_review(preview)
        prior = (
            MessageImageAttachment.objects.filter(
                context__case_id=run.case_id,
                context__message__case_id=run.case_id,
                context__source_document=source.item,
                context__source_sha256=source.item.sha256,
                path__in=paths,
            )
            .filter(
                Q(image__case_id=run.case_id)
                | Q(audio__case_id=run.case_id)
                | Q(document__case_id=run.case_id)
            )
            .annotate(
                evidence_pk=Coalesce("image_id", "audio_id", "document_id"),
                evidence_file=Coalesce("image__file", "audio__file", "document__file"),
                evidence_sha=Coalesce(
                    "image__sha256", "audio__sha256", "document__sha256"
                ),
                evidence_archived=Coalesce(
                    "image__is_archived",
                    "audio__is_archived",
                    "document__is_archived",
                ),
            )
            .order_by()
            .values_list(
                "path",
                "evidence_pk",
                "evidence_file",
                "evidence_sha",
                "evidence_archived",
                "kind",
            )
            .distinct()
        )
        evidence_kinds = MessageImageAttachment.EVIDENCE_KINDS
        for path, evidence_id, file_name, sha256, archived, kind in prior:
            evidence_kind = evidence_kinds[kind]
            identity = (evidence_kind, evidence_id)
            if (
                evidence_kind != evidence_kinds[media_paths.get(path, "photo")]
                or path in self.evidence
                and self.evidence[path] != identity
                or path in staged
                and staged[path].sha256 != sha256
            ):
                raise AnalysisError("imessage_conflict")
            self.evidence[path] = identity
            if archived:
                self.archived.add(identity)
            elif not case_storage_key(
                file_name, run.case_id, model_name=KINDS[evidence_kind]._meta.model_name
            ):
                raise AnalysisError("source_unavailable")
        # Prior occurrences identify an immutable original by source and path.
        # Publication reuses that reference without reading the original bytes.
        for path, file in staged.items():
            if path in self.evidence:
                verify_file_contents(file, run.case_id)
            else:
                evidence_kind = evidence_kinds[media_paths.get(path, "photo")]
                evidence = publish_review_file(
                    file,
                    run.requested_by,
                    originals,
                    kind=evidence_kind,
                )
                self.evidence[path] = (evidence_kind, evidence.pk)

    def occurrences(self, item, recorded, parts):
        values = item["values"]
        occurrences = []
        for observation in values["attachments"]:
            path = observation["path"]
            identity = self.evidence.get(path)
            part = parts.get(observation["part"], observation["part"])
            prior = recorded.get(part)
            if path and (identity is None or identity in self.archived):
                self.missing += 1
                self.missing_paths.add(path)
            if identity is not None and (
                identity not in self.archived
                or (
                    prior is not None
                    and (prior.evidence_kind, prior.evidence_id) == identity
                )
            ):
                evidence_kind, evidence_id = identity
                occurrences.append(
                    MessageImageAttachment(
                        **{f"{evidence_kind}_id": evidence_id},
                        part=part,
                        path=path,
                        kind=observation["kind"],
                    )
                )
        if (
            not item["text"]
            and occurrences
            and all(
                (part.evidence_kind, part.evidence_id) in self.archived
                for part in occurrences
            )
        ):
            # These rows keep their earlier occurrence despite all their
            # attachments being unavailable. A new row at the same path is omitted.
            self.retained_archived_rows.append(values["source_row"])
        return occurrences

    def finish(self, data):
        data["imessage"]["missing_image_paths"] = sorted(self.missing_paths)
        if self.retained_archived_rows:
            data["imessage"]["retained_archived_rows"] = self.retained_archived_rows
        metrics = data["metrics"]
        metrics["missing_local_attachments"] = self.missing
        metrics["unavailable_attachments"] += self.missing
        metrics["omitted_image_only_rows"] = self.omitted_messages
        metrics["unresolved_rows"] += self.omitted_messages
        metrics["ready_rows"] -= self.omitted_messages
        # Source-declared missing parts and missing local files are both visible
        # in the report, even when the message also has text and is published.
        if metrics["unavailable_attachments"]:
            data["outcome"] = "partial"
        discard_review_files(self.preview)
