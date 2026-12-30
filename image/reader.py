"""Present retained, source-specific local image metadata in the Images reader."""

import json

from core.analysis.errors import error_message
from core.analysis.operations import get_operation
from core.models import AnalysisResult, AnalysisRun
from image.analysis.metadata import display_metadata
from image.parsers import PREVIEW_MAX_SIDE


def _raw_metadata(rows):
    raw = []
    camera = {}
    for row in rows:
        field = row["label"].removeprefix("Raw metadata · ")
        try:
            value = json.loads(row["text"])
        except TypeError, ValueError:
            continue
        if field in {"Make", "Model"} and isinstance(value, str) and value.strip():
            camera[field] = value.strip()
        formatted = (
            value.replace("\x00", r"\u0000")
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, indent=2)
        )
        raw.append((field, formatted))
    return raw, " ".join(
        dict.fromkeys(camera[tag] for tag in ("Make", "Model") if tag in camera)
    )


def image_metadata_panel(item):
    snapshot = {"kind": "image", "evidence_id": str(item.pk), "sha256": item.sha256}
    runs = AnalysisRun.objects.filter(
        case_id=item.case_id,
        operation="image_metadata",
        external_processing=False,
        inputs__contains=[snapshot],
    )
    latest = runs.order_by("-created_at", "-pk").values("status", "error_code").first()
    if not latest:
        return {"status": "No saved metadata check for this image."}

    panel = {}
    status = latest["status"]
    if status in {AnalysisRun.Status.QUEUED, AnalysisRun.Status.RUNNING}:
        panel["status"] = "A metadata check is pending."
    elif status == AnalysisRun.Status.FAILED:
        panel["status"] = (
            f"The latest metadata check failed. {error_message(latest['error_code'])}"
        )
    elif status == AnalysisRun.Status.CANCELLED:
        panel["status"] = "The latest metadata check was cancelled."

    result = (
        AnalysisResult.objects.filter(
            case_id=item.case_id,
            run__in=runs.filter(
                status__in={
                    AnalysisRun.Status.COMPLETE,
                    AnalysisRun.Status.PARTIAL,
                    AnalysisRun.Status.UNSUPPORTED,
                }
            ),
        )
        .select_related("run")
        .order_by("-run__created_at", "-run_id")
        .first()
    )
    if result is None:
        if status == AnalysisRun.Status.UNSUPPORTED:
            panel["coverage"] = "This image format or profile is unsupported."
        elif "status" not in panel:
            panel["status"] = "No saved metadata result for this image."
        return panel

    source_ids = {
        source["id"]
        for source in result.run.inputs
        if all(source.get(key) == value for key, value in snapshot.items())
        and source.get("id")
    }
    rows = [
        row
        for row in result.data.get("items", [])
        if len(row.get("source_ids", [])) == 1 and row["source_ids"][0] in source_ids
    ]
    panel["recorded_at"] = result.created_at
    summary = next(
        (
            row["values"]
            for row in rows
            if row["label"] == "Decoded image and metadata claims"
            and row.get("values", {}).get("Input SHA-256") == item.sha256
        ),
        None,
    )
    if summary is None:
        unsupported = next(
            (
                row.get("values", {}).get("Status")
                for row in rows
                if row["label"] == "Unsupported retained input"
            ),
            None,
        )
        if unsupported:
            panel["coverage"] = "This image format or profile is unsupported."
            # Only the current parser's shared format check can rule out a preview.
            panel["preview_unsupported"] = (
                unsupported == "unsupported_image_format"
                and result.run.method_version == get_operation("image_metadata").version
            )
        else:
            panel["coverage"] = (
                "The saved check did not return metadata for this image."
            )
        return panel

    raw, camera = _raw_metadata(
        row
        for row in rows
        if row["label"].startswith("Raw metadata · ")
        and row.get("values", {}).get("Input SHA-256") == item.sha256
    )
    width = summary.get("Decoded width")
    height = summary.get("Decoded height")
    summary = display_metadata(summary)
    capture_time = summary.get("Capture time candidate")
    capture_raw = summary.get("Capture time raw")
    capture_offset = summary.get("Capture offset raw")
    for label, key in (
        ("Legacy EXIF time raw", "legacy_time"),
        ("Modification time raw", "modified_raw"),
        ("Modification offset raw", "modified_offset"),
    ):
        if summary.get(label) and summary[label] != "Not supplied":
            panel[key] = summary[label]
    gps = summary.get("GPS candidate")
    panel.update(
        {
            "format": summary.get("Decoded format"),
            "width": width,
            "height": height,
            "preview_resized": any(
                isinstance(value, int) and value > PREVIEW_MAX_SIDE
                for value in (width, height)
            ),
            "camera": camera,
            "capture_time": capture_time if capture_time != "Unknown" else None,
            "capture_raw": capture_raw if capture_raw != "Not supplied" else None,
            "capture_offset": (
                capture_offset if capture_offset != "Not supplied" else None
            ),
            "gps": gps if isinstance(gps, list) and len(gps) == 2 else None,
            "orientation": summary.get("Orientation claim"),
            "coverage": summary.get("Inspected image"),
            "metadata_absent": summary.get("Embedded metadata") == "Absent or stripped",
            "raw": raw,
        }
    )
    return panel
