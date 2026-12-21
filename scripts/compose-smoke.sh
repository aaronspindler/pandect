#!/bin/sh
# Use only a fresh project and temporary configuration; never the developer's data.
set -eu
if [ "$#" -gt 1 ]; then
    printf 'Usage: %s [local-image]\n' "$0" >&2
    exit 2
fi
workspace_browser=${PANDECT_SMOKE_WORKSPACE_BROWSER:-0}
prebuilt_image=
if [ "$#" -eq 1 ]; then
    # Resolve a local reference once; never pull or rebuild a replacement image.
    prebuilt_image=$(docker image inspect --format '{{.Id}}' -- "$1")
    if ! printf '%s' "$prebuilt_image" | python3 -c 'import re, sys; sys.exit(not re.fullmatch(r"sha256:[a-f0-9]{64}", sys.stdin.read()))'; then
        printf 'The local image did not resolve to an immutable image ID.\n' >&2
        exit 1
    fi
fi
smoke_root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
smoke_dir=$(mktemp -d "${TMPDIR:-/tmp}/pandect-smoke.XXXXXXXXXX")
project="pandect-smoke-$(printf '%s' "${smoke_dir##*.}" | tr '[:upper:]' '[:lower:]')"
smoke_env="$smoke_dir/env"
smoke_override="$smoke_dir/override.yaml"
builder=
compose() {
    docker compose --file "$smoke_root/compose.yaml" --file "$smoke_override" --project-directory "$smoke_root" --project-name "$project" --profile monitoring --env-file "$smoke_env" "$@"
}
cleanup() {
    result=$?
    cleanup_failed=0
    if [ "$result" -ne 0 ]; then
        compose logs --no-color --tail 100 || true
    fi
    compose down --volumes --remove-orphans || cleanup_failed=1
    if [ -n "$builder" ]; then
        # Both app services use the project-specific tag from compose.yaml.
        image_id=$(docker image ls --quiet --filter "reference=$project-app:latest") || cleanup_failed=1
        if [ -n "$image_id" ]; then
            docker image rm -- "$project-app:latest" || cleanup_failed=1
        fi
        docker buildx rm --force "$builder" || cleanup_failed=1
    fi
    rm -rf -- "$smoke_dir" || cleanup_failed=1
    if [ "$result" -eq 0 ]; then
        result=$cleanup_failed
    fi
    exit "$result"
}
trap cleanup EXIT
trap 'exit 1' INT TERM
if [ -n "$prebuilt_image" ]; then
    cat > "$smoke_override" <<YAML
services:
  worker:
    image: $prebuilt_image
    pull_policy: never
  web:
    image: $prebuilt_image
    pull_policy: never
YAML
else
    printf 'services:\n  worker: {}\n' > "$smoke_override"
fi
cat > "$smoke_env" <<'ENV'
DJANGO_DEBUG=false
DJANGO_SECRET_KEY=synthetic-compose-smoke-secret-not-for-deployment
POSTGRES_DB=pandect_smoke
POSTGRES_USER=pandect_smoke
POSTGRES_PASSWORD=synthetic-smoke-password
POSTGRES_PORT=0
PANDECT_WEB_PORT=0
PANDECT_FLOWER_PORT=0
PANDECT_FLOWER_PASSWORD=synthetic-flower-smoke-password
PANDECT_CELERY_BROKER_URL=redis://redis:6379/0
PANDECT_REQUEST_ACTIVITY_ENABLED=true
ENV
# Prevent inherited development/CI environment values from overriding isolation.
for variable in $(python3 -c 'import os; print(" ".join(key for key in os.environ if key.startswith(("DJANGO_", "POSTGRES_", "COMPOSE_", "PANDECT_"))))'); do
    unset "$variable"
done
unset OPENAI_API_KEY ANTHROPIC_API_KEY
# Verify every disposable volume is local to this unique synthetic project.
compose config --format json | python3 -c '
import json, sys
config = json.load(sys.stdin)
project = config["name"]
assert project.startswith("pandect-smoke-")
assert set(config["volumes"]) == {"postgres_data", "redis_data", "app_data"}
for key, volume in config["volumes"].items():
    assert not volume.get("external", False)
    assert volume["name"] == f"{project}_{key}"
for service in ("db", "web"):
    assert config["services"][service].get("restart") == "unless-stopped", service
print("Verified synthetic project and scoped disposable volumes:", project)
'
if [ -z "$prebuilt_image" ]; then
    docker buildx create --driver docker-container --name "$project"
    builder=$project
    compose build --builder "$builder" web
fi
compose up --no-build -d --wait --wait-timeout 180 db
compose run --rm --no-deps -T web python manage.py migrate --noinput
compose up --no-build --wait --wait-timeout 180
web_image=$(docker inspect --format '{{.Image}}' "$(compose ps -q web)")
worker_image=$(docker inspect --format '{{.Image}}' "$(compose ps -q worker)")
test "$web_image" = "$worker_image"
if [ -n "$prebuilt_image" ]; then
    test "$web_image" = "$prebuilt_image"
fi
compose exec -T web python -c '
import json
from urllib.request import Request, urlopen
for path in ("/health/", "/events/health/"):
    request = Request("http://127.0.0.1:8000" + path, headers={"Host": "localhost"})
    with urlopen(request, timeout=5) as response:
        health = json.load(response)
    assert health == {"status": "ok"}
'
compose exec -T web python manage.py migrate --check
compose exec -T web python manage.py check_task_worker --timeout 30
compose exec -T web python manage.py check_task_worker --queue-name analysis --timeout 30
flower_tasks=$(compose exec -T web python manage.py shell --verbosity 0 -c '
import json
from uuid import uuid4

from core.tasks import expire_deletion_review, worker_probe

probe = "flower-smoke-" + uuid4().hex
deliveries = (worker_probe.enqueue(probe), expire_deletion_review.enqueue(str(uuid4())))
print(json.dumps({"probe": probe, "tasks": {str(row.id): row.task_path for row in deliveries}}))
')
compose exec -T flower python - "$flower_tasks" <<'PY'
import json
import os
import sys
import time
from base64 import b64encode
from urllib.error import HTTPError
from urllib.request import Request, urlopen

fixture = json.loads(sys.argv[1])
for path, status in (("/tasks", 401), ("/metrics", 404)):
    try:
        urlopen(f"http://127.0.0.1:5555{path}", timeout=3)
    except HTTPError as error:
        assert error.code == status, (path, error.code)
    else:
        raise RuntimeError(f"Flower served {path} without authorization.")
credential = b64encode(f"pandect:{os.environ['PANDECT_FLOWER_PASSWORD']}".encode()).decode()
deadline = time.monotonic() + 30
for task_id, name in fixture["tasks"].items():
    while time.monotonic() < deadline:
        try:
            request = Request(f"http://127.0.0.1:5555/task/{task_id}", headers={"Authorization": "Basic " + credential})
            with urlopen(request, timeout=3) as response:
                page = response.read().decode()
        except HTTPError as error:
            if error.code != 404:
                raise
        else:
            if name in page and ">SUCCESS<" in page:
                assert fixture["probe"] not in page, "Flower exposed a domain argument."
                break
        time.sleep(0.25)
    else:
        raise RuntimeError(f"Flower did not show successful task {name}.")
print("Flower shows distinct successful task types and keeps domain arguments private: OK")
PY
# Feed fixture generators from the checkout so the runtime image can exclude tests.
cat "$smoke_root/audio/tests/testing.py" - <<'PY' | compose exec -T web python manage.py shell
import base64
import io
import wave

from PIL import Image
from pypdf import PdfWriter

from audio.analysis.ai import transcription_payload
from audio.pcm import wav_file
from core.parsers import run_parser

writer = PdfWriter()
writer.add_blank_page(width=200, height=200)
content = io.BytesIO()
writer.write(content)
preview = run_parser("document_preview", content.getvalue(), options={"page": 1, "render": True})
assert preview["status"] == "complete" and preview["page_count"] == 1
with Image.open(io.BytesIO(base64.b64decode(preview["image"]))) as image:
    assert image.format == "JPEG" and image.size == (400, 400)
print("Bounded PDF rendering in the production container: OK")
recording = m4a_bytes(channels=2, rate=44100)
audio = run_parser("audio", recording)
assert audio["status"] == "complete" and audio["format"] == "M4A"
assert audio["channels"] == 2 and audio["sample_rate"] == 44100
assert run_parser("audio_preview", recording)["content_type"] == "audio/mp4"
metadata, pcm = run_parser("audio_transcription", recording)
assert metadata["status"] == "complete" and metadata["sample_width_bytes"] == 2
assert metadata["channels"] == 2 and metadata["sample_rate"] == 44100
assert len(pcm) == 44100 * 2 * 2 and any(pcm)
wav = wav_file(pcm, metadata["sample_rate"], metadata["channels"])
payload = transcription_payload(wav.getbuffer(), "en")
with wave.open(io.BytesIO(base64.b64decode(payload["audio"], validate=True))) as chunk:
    assert chunk.getnchannels() == 2 and chunk.getframerate() == 44100
    assert chunk.getsampwidth() == 2 and chunk.getnframes() == 44100
    assert chunk.readframes(chunk.getnframes()) == pcm
print("Bounded AAC M4A decoding and WAV chunks in the production container: OK")
PY
# Send the HTTP fixtures to the container that is about to be replaced.
audit_receipt=$(compose exec -T web python - capture < "$smoke_root/scripts/request-audit-smoke.py")
compose stop worker
compose stop redis
compose up --no-build --force-recreate --wait --wait-timeout 180 web
test -z "$(compose ps --status running -q redis)"
compose exec -T web python manage.py shell <<'PY'
from core.task_delivery import TaskStatus
from core.tasks import worker_probe

for queue in ("default", "analysis"):
    result = worker_probe.using(queue_name=queue).enqueue(f"compose-worker-restart-{queue}")
    result.refresh_from_db()
    assert result.status == TaskStatus.READY
    assert result.published_at is None
    assert result.started_at is None
PY
compose up --no-build --wait --wait-timeout 180 redis
compose exec -T web python manage.py resend_task_deliveries --unpublished
compose exec -T web python manage.py shell <<'PY'
from core.task_delivery import TaskDelivery

for queue in ("default", "analysis"):
    result = TaskDelivery.objects.get(
        queue_name=queue,
        args_kwargs={"args": [f"compose-worker-restart-{queue}"], "kwargs": {}},
    )
    assert result.published_at is not None, f"Could not resend {queue} after Redis restarted."
PY
cat "$smoke_root/image/tests/testing.py" - <<'PY' | compose exec -T web python manage.py shell
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from allauth.account.models import EmailAddress
from core.models import CaseAnalysisBatch
from core.analysis.services import start_run
from cases.models import Case, CaseMembership
from audio.models import AudioEvidence
from phone.models import CallEvidenceAttachment, FaceTimeEvidence, PhoneCallEvidence, TextMessageEvidence
from document.models import DocumentEvidence
from image.models import ImageEvidence
from geo.models import LocationEvidence, PersonLocationEvidence, VehicleLocationEvidence, VehicleLocationImport
from text.models import TextEvidence
from geo.vehicle_import_jobs import enqueue_preparation
from people.models import Person
from vehicle.models import Vehicle

owner = get_user_model().objects.create_user(
    username="smoke", email="smoke@example.test", password="synthetic-smoke-password"
)
EmailAddress.objects.create(user=owner, email=owner.email, verified=True, primary=True)
collaborator = get_user_model().objects.create_user(username="collaborator")
case = Case.objects.create(owner=owner, external_ai_enabled=False)
CaseMembership.objects.create(case=case, user=collaborator)
person = Person.objects.create(case=case, first_name="Synthetic person")
vehicle = Vehicle.objects.create(case=case, make="Synthetic Motors", license_plate="SYN-001")
for model in (ImageEvidence, AudioEvidence, DocumentEvidence):
    model.objects.create(
        case=case,
        uploaded_by=owner,
        title="Synthetic original",
        source="Synthetic smoke source",
        file=ContentFile(b"Synthetic smoke original\x00\r\n", name="original.bin"),
    )
client = Client()
client.force_login(owner)
response = client.post(
    reverse("core:evidence:create", args=[case.pk]),
    {
        "kind": "document", "title": "Synthetic analysis source", "submission_id": str(uuid4()),
        "file": SimpleUploadedFile(
            "analysis-native.txt", b"Source-anchored native extraction.\n", content_type="text/plain",
        ),
    },
    HTTP_ACCEPT="application/json", HTTP_HOST="localhost",
)
assert response.status_code == 201, response.content
analysis = CaseAnalysisBatch.objects.get(case=case, scope__contains={
    "type": "added", "kind": "document", "id": response.json()["id"],
})
assert analysis.status == "queued" and not analysis.runs.exists()
# Verify native image preparation survives production packaging. Model work needs a grant.
from cases.analysis_settings import change_ai_settings
from cases.forms import CaseAISettingsForm
from core.analysis.errors import AnalysisError
from core.models import GatewayRequest, HostedSearchIndex
from core.parsers import run_parser
from django.db import transaction
from django.http import QueryDict
from django.test import override_settings

image_bytes = plate_scene()
prepared = run_parser("plate_ocr", image_bytes)
assert prepared["status"] == "complete" and prepared["candidates"]
photo = ImageEvidence.objects.create(
    case=case, uploaded_by=owner, title="Synthetic image preparation source",
    file=ContentFile(image_bytes, name="plate-scene.jpeg"),
)
assert not case.external_ai_enabled
selected = [{"kind": "image", "id": str(photo.pk)}]
for operation in ("ocr", "plate_ocr"):
    try:
        start_run(owner, case.pk, operation, selected)
    except AnalysisError as error:
        assert error.code == "external_processing_disabled", error.code
    else:
        raise AssertionError(f"{operation} queued on a disabled case")
metadata, created = start_run(owner, case.pk, "image_metadata", selected)
assert created and not metadata.external_processing

# Exercise the owner switch and private index receipt with the worker stopped. Roll back this
# temporary grant and its outbox deliveries before workers resume.
with override_settings(
    PANDECT_CLOUDFLARE_SEARCH={
        "account": "a" * 32,
        "namespace": "synthetic",
        "token": "synthetic-search-token",
        "direct_enabled": True,
    },
    PANDECT_R2={
        "account_id": "a" * 32,
        "bucket_name": "openpandect",
        "access_key": "synthetic-s3-access-key",
        "secret_key": "synthetic-s3-secret-key",
    },
    PANDECT_CLOUDFLARE_AGENT={"url": "https://agent.example.test"},
), transaction.atomic():
    form = CaseAISettingsForm(case=case)
    draft = QueryDict(mutable=True)
    draft.update({"action": "enable", "confirmation": form.expected_confirmation})
    enabled = change_ai_settings(owner, case.pk, draft)
    assert enabled.outcome == "saved" and enabled.case.external_ai_enabled
    receipt = HostedSearchIndex.objects.get(case_key=case.pk, retired=False)
    assert receipt.revision == enabled.case.external_ai_revision
    assert (receipt.account, receipt.namespace) == ("a" * 32, "synthetic")
    assert not receipt.r2_bucket
    assert not receipt.provisioned
    draft["action"] = "disable"
    draft["confirmation"] = CaseAISettingsForm(case=enabled.case).expected_confirmation
    disabled = change_ai_settings(owner, case.pk, draft)
    receipt.refresh_from_db()
    assert disabled.outcome == "saved" and not disabled.case.external_ai_enabled
    assert disabled.case.external_ai_revision != receipt.revision and not receipt.retired
    assert receipt.status == "paused" and not receipt.cleanup_requested
    transaction.set_rollback(True)
assert not HostedSearchIndex.objects.filter(case_key=case.pk).exists()
assert not GatewayRequest.objects.exists()
TextEvidence.objects.create(
    case=case, uploaded_by=owner, title="Synthetic text", body="Original café\r\n",
    source="Synthetic smoke source",
)
LocationEvidence.objects.create(
    case=case, uploaded_by=owner, title="Synthetic location",
    source="Synthetic smoke source", address="Synthetic harbour office",
)
PersonLocationEvidence.objects.create(
    case=case, uploaded_by=owner, title="Synthetic person location",
    source="Synthetic smoke source", person=person, latitude="0", longitude="-79.123456",
)
TextMessageEvidence.objects.create(
    case=case, uploaded_by=owner, title="Synthetic message", sender=person,
    recipient=person, body="Message café\r\n",
)
for model, parent in ((PhoneCallEvidence, "phone_call"), (FaceTimeEvidence, "facetime")):
    call = model.objects.create(
        case=case, uploaded_by=owner, title="Synthetic call", sender=person, recipient=person,
    )
    CallEvidenceAttachment.objects.create(
        case=case, uploaded_by=owner, **{parent: call}, transcript="Transcript café\r\n",
        file=ContentFile(b"Synthetic call audio\x00\r\n", name="call.wav"),
    )
csv_bytes = (b'Asset,Serial Number,Address,Speed,Heading,Trigger,Time Summary,Created Time,Received Time\r\n'
    b'Synthetic van,000001,"Synthetic street, Example City",0 km/h,NW,Parked,51m,"2026-09-16, 2:57:22 PM","2026-09-16, 2:57:25 PM"\r\n')
document = DocumentEvidence.objects.create(
    case=case, uploaded_by=owner, title="Synthetic CSV source",
    file=ContentFile(csv_bytes, name="synthetic.csv"),
)
batch = VehicleLocationImport.objects.create(
    case=case, uploaded_by=owner, document=document, timezone="UTC", selected_vehicle=vehicle,
)
batch = enqueue_preparation(owner, case.pk, batch.pk)
assert batch.status == "queued"
assert not VehicleLocationEvidence.objects.exists()
PY
compose stop
compose up --no-build --wait --wait-timeout 180 db redis web
compose exec -T web python manage.py shell <<'PY'
from django.contrib.auth import get_user_model
import hashlib
from uuid import UUID
from cases.models import Case
from audio.models import AudioEvidence
from phone.models import CallEvidenceAttachment, FaceTimeEvidence, PhoneCallEvidence, TextMessageEvidence
from document.models import DocumentEvidence
from image.models import ImageEvidence
from geo.models import LocationEvidence, PersonLocationEvidence, VehicleLocationEvidence, VehicleLocationImport
from text.models import TextEvidence
from people.models import Person
from vehicle.models import Vehicle

owner = get_user_model().objects.get(username="smoke")
assert isinstance(owner.pk, UUID)
assert owner.check_password("synthetic-smoke-password")
case = Case.objects.get(owner=owner)
assert isinstance(case.pk, UUID)
assert case.created_at is not None
membership = case.memberships.get()
assert isinstance(membership.pk, UUID)
assert isinstance(membership.user_id, UUID)
assert membership.user.username == "collaborator"
assert membership.role == "viewer"
assert case.additional_users.get() == membership.user
person = Person.objects.get(case=case)
assert isinstance(person.pk, UUID)
assert person.first_name == "Synthetic person"
vehicle = case.vehicles.get()
assert isinstance(vehicle.pk, UUID)
assert vehicle.make == "Synthetic Motors"
assert vehicle.license_plate == "SYN-001"
for model in (ImageEvidence, AudioEvidence, DocumentEvidence):
    evidence = model.objects.get(case=case, original_filename="original.bin")
    assert isinstance(evidence.pk, UUID)
    assert evidence.uploaded_by == owner
    assert evidence.source == "Synthetic smoke source"
    assert evidence.original_filename == "original.bin"
    with evidence.file.open("rb") as original:
        content = original.read()
    assert content == b"Synthetic smoke original\x00\r\n"
    assert evidence.byte_size == len(content)
    assert evidence.sha256 == hashlib.sha256(content).hexdigest()
text = TextEvidence.objects.get(case=case)
assert isinstance(text.pk, UUID)
assert text.body == "Original café\r\n"
assert text.sha256 == hashlib.sha256(text.body.encode("utf-8")).hexdigest()
assert text.source == "Synthetic smoke source"
for model in (LocationEvidence, PersonLocationEvidence):
    location = model.objects.get(case=case)
    assert isinstance(location.pk, UUID)
    assert location.source == "Synthetic smoke source"
    assert location.sha256 == hashlib.sha256(location.original_bytes()).hexdigest()
assert LocationEvidence.objects.get(case=case).address == "Synthetic harbour office"
assert PersonLocationEvidence.objects.get(case=case).person == person
message = TextMessageEvidence.objects.get(case=case)
assert message.body == "Message café\r\n"
for model in (TextMessageEvidence, PhoneCallEvidence, FaceTimeEvidence):
    communication = model.objects.get(case=case)
    assert isinstance(communication.pk, UUID)
    assert communication.sender == person and communication.recipient == person
    assert communication.sha256 == hashlib.sha256(communication.original_bytes()).hexdigest()
for addition in CallEvidenceAttachment.objects.filter(case=case):
    assert isinstance(addition.pk, UUID)
    assert addition.transcript == "Transcript café\r\n"
    assert addition.file.read() == b"Synthetic call audio\x00\r\n"
    assert addition.audio_sha256 == hashlib.sha256(b"Synthetic call audio\x00\r\n").hexdigest()
    assert addition.sha256 == hashlib.sha256(addition.original_bytes()).hexdigest()
assert CallEvidenceAttachment.objects.filter(case=case).count() == 2
batch = VehicleLocationImport.objects.get(case=case)
assert batch.status == "queued" and batch.phase == "prepare"
assert batch.completed_at is None
assert batch.selected_vehicle == vehicle
assert not batch.rows.exists()
assert not VehicleLocationEvidence.objects.filter(case=case).exists()
assert batch.document.sha256 == hashlib.sha256(batch.document.file.read()).hexdigest()
PY
compose up --no-build --no-deps -d --wait --wait-timeout 180 worker
compose exec -T web python manage.py shell <<'PY'
import time

from core.task_delivery import TaskDelivery, TaskStatus

# Both redeliveries must survive Redis restarting before a worker consumes them.
deadline = time.monotonic() + 30
for queue in ("default", "analysis"):
    nonce = f"compose-worker-restart-{queue}"
    result = TaskDelivery.objects.get(
        queue_name=queue,
        args_kwargs={"args": [nonce], "kwargs": {}},
    )
    while result.status in {TaskStatus.READY, TaskStatus.RUNNING} and time.monotonic() < deadline:
        time.sleep(0.1)
        result.refresh_from_db()
    assert result.status == TaskStatus.SUCCESSFUL, f"Redis did not retain the {queue} delivery."
    assert result.return_value == nonce
PY
compose exec -T web python manage.py check_task_worker --timeout 30
compose exec -T web python manage.py check_task_worker --queue-name analysis --timeout 30
compose exec -T web python manage.py shell <<'PY'
import time

from core.models import AnalysisRun, ExtractedPassage
from core.models import GatewayRequest, HostedSearchIndex
deadline = time.monotonic() + 30
metadata = AnalysisRun.objects.get(operation="image_metadata")
while metadata.status in {"queued", "running"} and time.monotonic() < deadline:
    time.sleep(0.1)
    metadata.refresh_from_db()
assert metadata.status == "complete", metadata.error_code
assert metadata.result.provenance["source_inputs"] == metadata.inputs
assert not AnalysisRun.objects.filter(operation__in=["ocr", "plate_ocr"]).exists()
assert not GatewayRequest.objects.exists() and not HostedSearchIndex.objects.exists()
deadline = time.monotonic() + 30
run = None
while time.monotonic() < deadline:
    run = AnalysisRun.objects.filter(operation="native_text").first()
    if run is not None and run.status not in {"queued", "running"}:
        break
    time.sleep(0.1)
assert run is not None, "Automatic native extraction did not start."
assert run.status == "complete", run.error_code
assert run.result.data["items"][0]["text"] == "Source-anchored native extraction.\n"
assert run.result.provenance["source_inputs"] == run.inputs
assert ExtractedPassage.objects.get(result=run.result).text == run.result.data["items"][0]["text"]
assert run.inputs[0]["sha256"] == run.case.document_documentevidence_items.get(
    original_filename="analysis-native.txt",
).sha256

# Prepare and publish through a separate worker after preserving the queued
# source across a full stack restart. No in-process import processing is used.
import hashlib
import json
from django.contrib.auth import get_user_model
from core.models import CaseAnalysisBatch
from geo.models import VehicleLocationEvidence, VehicleLocationImport
from geo.vehicle_import_jobs import enqueue_completion, process_import

batch = VehicleLocationImport.objects.get()
deadline = time.monotonic() + 30
while batch.status in {"queued", "running"} and time.monotonic() < deadline:
    time.sleep(0.1)
    batch.refresh_from_db()
assert batch.status == "review", (batch.status, batch.error_code)
assert batch.row_count == 1 and batch.rows.count() == 1
assert not VehicleLocationEvidence.objects.exists()
owner = get_user_model().objects.get(username="smoke")
batch = enqueue_completion(
    owner, batch.case_id, batch.pk, {"0": str(batch.selected_vehicle_id)},
)
deadline = time.monotonic() + 30
while batch.status in {"queued", "running"} and time.monotonic() < deadline:
    time.sleep(0.1)
    batch.refresh_from_db()
assert batch.status == "complete", (batch.status, batch.error_code)
assert batch.completed_at is not None
assert batch.vehicle_mapping == {"0": str(batch.selected_vehicle_id)}
location = VehicleLocationEvidence.objects.get(import_batch=batch)
analysis = CaseAnalysisBatch.objects.get(case_id=batch.case_id, scope__contains={
    "type": "vehicle", "id": str(batch.pk),
})
deadline = time.monotonic() + 30
quality = None
while time.monotonic() < deadline:
    quality = analysis.runs.filter(operation="location_quality").first()
    if quality is not None and quality.status not in {"queued", "running"}:
        break
    time.sleep(0.1)
assert quality is not None, "Automatic vehicle location analysis did not start."
assert quality.status in {"complete", "partial"}, quality.error_code
assert quality.inputs[0]["evidence_id"] == str(location.pk)
assert location.vehicle_id == batch.selected_vehicle_id
assert location.speed_kmh == 0
assert location.raw_row["Serial Number"] == "000001"
assert location.sha256 == hashlib.sha256(location.original_bytes()).hexdigest()
provenance = json.loads(location.original_bytes())["import"]
assert provenance["document_sha256"] == batch.document.sha256
assert provenance["document_id"] == str(batch.document_id)
assert provenance["row"] == 2 and provenance["timezone"] == "UTC"
assert process_import(str(batch.pk), str(batch.job_token)) == "complete"
assert VehicleLocationEvidence.objects.filter(import_batch=batch).count() == 1

# Verify native geometry dependencies in the bounded Linux parser, without HTTP.
import json
from core.parsers import run_parser
context = run_parser("geographic_context", json.dumps({"elements": [{
    "type": "node", "id": 1, "lat": 43.65, "lon": -79.38,
    "tags": {"amenity": "cafe", "name": "Synthetic map reference"},
}]}).encode(), options={
    "center": [43.65, -79.38], "points": [[43.65, -79.38]],
    "radius_m": 500, "boundary_m": 10,
})
assert context["matches"][0]["feature_id"] == "node/1"
PY
compose exec -T web python -c \
    'import json, urllib.request; assert json.load(urllib.request.urlopen("http://127.0.0.1:8000/health/")) == {"status": "ok"}'
compose exec -T -e DJANGO_SETTINGS_MODULE=config.settings web python <<'PYTHON'
from urllib.request import urlopen

import django
from django.contrib.staticfiles.storage import staticfiles_storage

django.setup()
base_url = "http://127.0.0.1:8000"
fonts = ("marketing/fonts/hubot-sans.woff2", "marketing/fonts/jetbrains-mono-regular.woff2")
for asset, content_type in (
    ("ui/app.css", "text/css"),
    ("ui/navigation.css", "text/css"),
    ("ui/tokens.css", "text/css"),
    ("ui/theme.js", "text/javascript"),
    *((font, "font/woff2") for font in fonts),
    ("core/workspace.css", "text/css"),
    ("core/evidence.js", "text/javascript"),
    ("ui/icons/tabler.svg", "image/svg+xml"),
):
    path = staticfiles_storage.url(asset)
    with urlopen(base_url + path, timeout=5) as response:
        assert response.status == 200, path
        assert response.headers.get_content_type() == content_type, path
        assert "immutable" in response.headers.get("Cache-Control", ""), path
        if asset == "ui/tokens.css":
            css = response.read().decode()
            for font in fonts:
                assert staticfiles_storage.url(font).rsplit("/", 1)[1] in css, font
        else:
            assert response.read(1), path
with urlopen(base_url + "/accounts/login/", timeout=5) as response:
    assert response.status == 200
    assert b'name="login"' in response.read()
PYTHON

# Read the original HTTP records and bodies through the new web container.
compose exec -T web python - verify "$audit_receipt" < "$smoke_root/scripts/request-audit-smoke.py"

# Qualify real browser-visible latency on a host with Playwright installed.
# The public port and fixture configuration belong to this disposable project.
if [ "$workspace_browser" = 1 ]; then
    # Exercise production-like ingress only in the optional browser qualification.
    cat >> "$smoke_override" <<'YAML'
  probe-proxy:
    image: nginx:1.30.7-alpine@sha256:caf4e1e032a20f9c3c5e28fc7f25ffd768ad8677b4975c54193075997b3a97e3
    ports: ["127.0.0.1::8000"]
    configs:
      - source: probe_ingress
        target: /etc/nginx/conf.d/default.conf
configs:
  probe_ingress:
    content: |
      server {
          listen 8000;
          access_log off;
          client_max_body_size 1026m;
          proxy_http_version 1.1;
          proxy_set_header Host $$http_host;
          proxy_request_buffering off;
          proxy_buffering off;
          proxy_read_timeout 180s;
          location / { proxy_pass http://web:8000; }
      }
YAML
    compose up --no-build --no-deps --wait probe-proxy
    proxy_port=$(compose port probe-proxy 8000)
    uv run --locked python "$smoke_root/scripts/workspace-browser-probe.py" \
        "$project" "http://$proxy_port" docker compose --file "$smoke_root/compose.yaml" \
        --file "$smoke_override" --project-directory "$smoke_root" \
        --project-name "$project" --env-file "$smoke_env"
fi

# Verify that hosted startup migrates a fresh database before accepting jobs.
compose stop worker
hosted_database=pandect_hosted_worker_smoke
hosted_broker=redis://redis:6379/1
compose exec -T db createdb --username pandect_smoke --template template0 "$hosted_database"
hosted_worker=$(compose run --detach --no-deps -e "POSTGRES_DB=$hosted_database" \
    -e "PANDECT_CELERY_BROKER_URL=$hosted_broker" worker sh /app/scripts/docker-entrypoint-worker.sh)
hosted_revision=$(compose exec -T web printenv APP_COMMIT_SHA)
hosted_container=$(docker inspect --format '{{.Id}}' "$hosted_worker")
hosted_marker=$(printf 'PANDECT_WORKER_READY %s default,analysis container=%.12s' "$hosted_revision" "$hosted_container")
hosted_deadline=$(($(date +%s) + 180))
while ! docker logs "$hosted_worker" 2>&1 | grep -Fxq "$hosted_marker"; do
    if [ "$(date +%s)" -ge "$hosted_deadline" ] ||
       [ "$(docker inspect --format '{{.State.Running}}' "$hosted_worker")" != true ]; then
        docker logs --tail 100 "$hosted_worker" || true
        exit 1
    fi
    sleep 2
done
hosted_manage() {
    compose exec -T -e "POSTGRES_DB=$hosted_database" \
        -e "PANDECT_CELERY_BROKER_URL=$hosted_broker" web python manage.py "$@"
}
if ! hosted_manage migrate --check --noinput ||
   ! hosted_manage check_task_worker --timeout 90 ||
   ! hosted_manage check_task_worker --queue-name analysis --timeout 30; then
    docker logs --tail 100 "$hosted_worker" || true
    exit 1
fi
