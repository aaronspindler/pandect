"""Publish reviewed HTML image originals and their source-specific occurrences."""

from core.analysis.errors import AnalysisError
from core.storage import case_storage_key, verify_file_contents
from image.models import ImageEvidence
from phone.message_import_files import (
    attachment_manifest_sha256,
    discard_review_files,
    publish_review_image,
    require_fresh_image_review,
    review_files,
)
from phone.models import MessageImageAttachment


class ImagePublication:
    def __init__(self, run, source, preview, paths, originals):
        self.preview = preview
        self.missing = 0
        self.omitted_messages = 0
        self.retained_archived_rows = []
        self.paths = set(paths)
        self.images = {}
        self.archived = set()
        self.missing_paths = set()
        staged = review_files(preview)
        if not staged.keys() <= self.paths or run.parameters.get(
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
                image__case_id=run.case_id,
                path__in=self.paths,
            )
            .order_by()
            .values_list(
                "path", "image_id", "image__file", "image__sha256", "image__is_archived"
            )
            .distinct()
        )
        for path, image_id, file_name, sha256, archived in prior:
            if (
                path in self.images
                and self.images[path] != image_id
                or path in staged
                and staged[path].sha256 != sha256
            ):
                raise AnalysisError("imessage_conflict")
            self.images[path] = image_id
            if archived:
                self.archived.add(image_id)
            elif not case_storage_key(
                file_name, run.case_id, model_name=ImageEvidence._meta.model_name
            ):
                raise AnalysisError("source_unavailable")
        # Prior occurrences identify an immutable image by source and path.
        # Publication reuses that reference without reading the original bytes.
        for path, file in staged.items():
            if path in self.images:
                verify_file_contents(file, run.case_id)
            else:
                self.images[path] = publish_review_image(
                    file, run.requested_by, originals
                ).pk

    def occurrences(self, item, recorded):
        values = item["values"]
        occurrences = []
        for observation in values["attachments"]:
            path = observation["path"]
            image = self.images.get(path)
            prior = recorded.get(observation["part"])
            if path and (image is None or image in self.archived):
                self.missing += 1
                self.missing_paths.add(path)
            if image is not None and (
                image not in self.archived
                or (prior is not None and prior.image_id == image)
            ):
                occurrences.append(
                    MessageImageAttachment(
                        image_id=image,
                        part=observation["part"],
                        path=path,
                        kind=observation["kind"],
                    )
                )
        if (
            not item["text"]
            and occurrences
            and all(part.image_id in self.archived for part in occurrences)
        ):
            # These rows keep their earlier occurrence despite all their
            # images being unavailable. A new row at the same path is omitted.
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
