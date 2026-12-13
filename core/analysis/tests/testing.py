"""Synthetic in-memory input fixtures shared by processing regression suites."""

import hashlib
import io
import struct
import wave
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.urls import reverse
from PIL import Image, ImageDraw, PngImagePlugin

from core.analysis.sources import Source


def mock_worker_operation(run, function):
    """Replace only the implementation and keep the registered invocation rules."""
    from core.analysis.operations import get_operation

    operation = replace(get_operation(run.operation), function=function)
    return patch("core.analysis.worker.get_operation", return_value=operation)


def approve_case_execution(case, owner, executions):
    """Seed an exact-route approval from before destination-scoped grants."""
    from django.utils import timezone

    executions = {
        op: (
            route | {"case_ai_revision": str(case.external_ai_revision)}
            if route.get("backend") == "gateway"
            else route
        )
        for op, route in executions.items()
        if op != "message_leads"
    }
    case.external_ai_enabled = True
    case.external_analysis_approval = {
        "revision": str(uuid4()),
        "approved_by": str(owner.pk),
        "approved_at": timezone.now().isoformat(),
        "executions": executions,
    }
    case.save(update_fields=("external_ai_enabled", "external_analysis_approval"))


def reprocessing_token(case, actor, kinds, *, evidence_id=None):
    from core.analysis.reprocessing import analysis_scope, reprocessing_confirmation

    return reprocessing_confirmation(
        case, actor, kinds, analysis_scope(case, kinds), evidence_id=evidence_id
    )


def reviewed_retry(client, run):
    page = client.get(reverse("core:analysis:detail", args=[run.case_id, run.pk]))
    return {
        "submission_id": page.context["retry_submission_id"],
        "route_token": page.context["retry_route_token"],
    }


def retry_token(case, actor, run):
    from core.analysis.retries import retry_confirmation, retry_route, retry_scope

    _, route = retry_route(case, run)
    return retry_confirmation(
        case, actor, retry_scope(case, run=run, route=route), run_id=run.pk
    )


def external_grant_kwargs(case, operation):
    """Bind a configured synthetic execution to the current case generation."""
    from core.analysis.execution import configured_external_executions

    executions = configured_external_executions(case)
    if not case.external_ai_enabled:
        case.external_ai_enabled = True
        case.save(update_fields=("external_ai_enabled",))
    return {
        "approved_execution": executions[operation],
        "external_grant_revision": str(case.external_ai_revision),
    }


def approve_scopes(case, owner, scopes):
    """Seed legacy receipt provenance and workflow preferences in test data."""
    from django.utils import timezone

    approval = case.external_analysis_approval.copy()
    timestamp = timezone.now().isoformat()
    if approval.get("approved_by") != str(owner.pk):
        approval = {
            "revision": str(uuid4()),
            "approved_at": timestamp,
            "approved_by": str(owner.pk),
        }
    grants = list(approval.get("grants", []))
    for scope in scopes:
        if any(grant["scope"] == scope for grant in grants):
            continue
        grants.append(
            {
                "scope": scope,
                "revision": str(uuid4()),
                "approved_by": str(owner.pk),
                "approved_at": timestamp,
            }
        )
    case.external_analysis_approval = approval | {"grants": grants}
    case.external_ai_enabled = True
    if any(scope.get("use") == "message_leads" for scope in scopes):
        case.automatic_message_leads_enabled = True
    case.save(
        update_fields=(
            "external_analysis_approval",
            "external_ai_enabled",
            "automatic_message_leads_enabled",
        )
    )


def revoke_case_execution(case):
    case.external_ai_enabled = False
    case.external_ai_revision = uuid4()
    case.save(update_fields=("external_ai_enabled", "external_ai_revision"))


class ByteStorage:
    def __init__(self, content):
        self.content = content

    def open(self, name, mode="rb"):
        return io.BytesIO(self.content)


def file_source(content, kind="document", **values):
    case_id = uuid4()
    model_name = f"{kind}evidence"
    item = SimpleNamespace(
        pk=uuid4(),
        case_id=case_id,
        title="Synthetic retained source",
        _meta=SimpleNamespace(model_name=model_name),
        file=SimpleNamespace(
            name=f"evidence/cases/{case_id}/{model_name}/{uuid4().hex}",
            storage=ByteStorage(content),
        ),
        byte_size=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        **values,
    )
    return Source(str(uuid4()), kind, item)


def graph_photo(case):
    """Two findings anchored to different regions of one generated original."""
    from django.core.files.base import ContentFile

    from core.analysis.source_selection import snapshot_source_references
    from image.models import ImageEvidence
    from image.tests.testing import jpeg_bytes

    photo = ImageEvidence.objects.create(
        case=case,
        uploaded_by=case.owner,
        title="Harbour photograph",
        file=ContentFile(jpeg_bytes(), name="harbour.jpeg"),
    )
    inputs = snapshot_source_references(case, [{"kind": "image", "id": photo.pk}])
    items = [
        {
            "label": f"Possible plate · region {n}",
            "text": text,
            "source_ids": [inputs[0]["id"]],
            "anchors": [
                {
                    "source_id": inputs[0]["id"],
                    "region": region,
                    "coordinate_space": "original_unoriented_pixels",
                }
            ],
            "values": {"Minimum word confidence (0–100)": score},
        }
        for n, (text, region, score) in enumerate(
            [
                ("LOCAL", [0.26, 0.21, 0.43, 0.53], 10),
                ("12345", [0.55, 0.21, 0.7, 0.53], 97),
            ],
            start=1,
        )
    ]
    return photo, inputs, items


def image_bytes(*, exif=False, xmp=None, rotate=False):
    image = Image.new("RGB", (120, 80), "white")
    ImageDraw.Draw(image).text((5, 20), "Synthetic receipt", fill="black")
    if rotate:
        image = image.rotate(90, expand=True)
    buffer = io.BytesIO()
    if exif:
        tags = Image.Exif()
        tags[271] = "Synthetic camera"
        tags[306] = "2026:10:28 15:00:00"
        tags[34665] = {36867: "2026:10:27 12:34:56", 36880: "+01:00"}
        tags[274] = 6
        image.save(buffer, format="JPEG", exif=tags)
    else:
        metadata = PngImagePlugin.PngInfo()
        if xmp is not None:
            metadata.add_itxt("XML:com.adobe.xmp", xmp)
        image.save(buffer, format="PNG", pnginfo=metadata)
    return buffer.getvalue()


def wav_bytes(seconds=1, value=200, *, channels=1, rate=8000):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as recording:
        recording.setnchannels(channels)
        recording.setsampwidth(2)
        recording.setframerate(rate)
        recording.writeframes(struct.pack("<h", value) * int(rate * seconds) * channels)
    return buffer.getvalue()


def preview_image_bytes():
    stream = io.BytesIO()
    image = Image.new("RGB", (80, 60), "white")
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("Comment", "Synthetic original metadata")
    image.save(stream, format="PNG", pnginfo=metadata)
    return stream.getvalue()
