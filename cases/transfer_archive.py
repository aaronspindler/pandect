"""The encrypted wire format for one Pandect case."""

import hashlib
import json
import os
import re
import shutil
import subprocess
from contextlib import contextmanager
from tempfile import TemporaryFile

from django.core.exceptions import ValidationError
from django.utils.dateparse import parse_datetime
from django.views.decorators.debug import sensitive_variables

MAGIC = b"Pandect case package v1\n"
AGE_HEADER = b"age-encryption.org/v1\n"
IDENTITY = re.compile(r"AGE-SECRET-KEY-1[023456789ACDEFGHJKLMNPQRSTUVWXYZ]{58}\Z")
RECIPIENT = re.compile(r"age1[023456789acdefghjklmnpqrstuvwxyz]{58}\Z")
CHUNK_SIZE = 256 * 1024
MAX_MANIFEST = 16 * 1024 * 1024
MAX_FILES = 10000
MAX_RECORDS = 300_000
TIMEOUT = 180


class TransferError(ValueError):
    messages = {
        "disabled": "Case transfer is unavailable on this installation.",
        "limit": "This transfer exceeds an installation limit.",
        "receipt_limit": (
            "The BagIt receipts exceed the import verification limit. "
            "Keep the case and package. Check the supported import limits."
        ),
        "flight_limit": (
            "The flight comparisons exceed the import verification limit. "
            "Keep the case and package. Check the supported import limits."
        ),
        "metadata_limit": "Case metadata exceeds the case package limit.",
        "order_limit": (
            "The app order reviews exceed the import verification limit. "
            "No case was imported. Keep the original case and package."
        ),
        "reference_limit": (
            "The file comparisons exceed the import verification limit. "
            "No case was imported. Keep the original case and package."
        ),
        "record_limit": "The case contains too many records for a case package.",
        "file_limit": f"The case exceeds the {MAX_FILES:,}-file package limit.",
        "staging_limit": "The installation has too little case transfer staging space.",
        "busy": "This transfer is busy. Try again shortly.",
        "capacity": "The daily case transfer allowance is in use. Try again tomorrow.",
        "expired": "This transfer has expired. Start a new transfer.",
        "state": "The transfer has changed. Reload its status and try again.",
        "key": "The package could not be unlocked. Check the recovery code and file.",
        "untrusted": (
            "This package needs approval from the receiving installation's operator."
        ),
        "format": "Unsupported package format. Pandect can read versions 1 and 2.",
        "invalid": "The package contains records or files that failed verification.",
        "source": "A source file changed or is unavailable. Prepare a new export.",
        "conflict": "The case could not be imported because a record already exists.",
        "storage": "Storage is unavailable. Try again or start a new transfer.",
    }

    def __init__(self, code):
        self.code = code
        super().__init__(self.messages[code])


def tools_available():
    return bool(shutil.which("age") and shutil.which("age-keygen"))


@sensitive_variables()
def _age(command, args=(), *, input_bytes=None, source=None, output=None, fds=()):
    if not (program := shutil.which(command)):
        raise TransferError("disabled")
    env = {"PATH": os.defpath, "LANG": "C"}
    try:
        if source is not None:
            # A Python buffered read can leave the descriptor ahead of tell().
            position = source.tell()
            source.flush()
            os.lseek(source.fileno(), position, os.SEEK_SET)
        return subprocess.run(
            [program, *args],
            input=input_bytes,
            stdin=source if input_bytes is None else None,
            stdout=output if output is not None else subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            pass_fds=fds,
            env=env,
            timeout=TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TransferError("storage") from exc


@sensitive_variables()
def generate_identity():
    # The package and recovery-code formats use native X25519 identities.
    result = _age("age-keygen", ("-pq=false",), input_bytes=b"")
    if result.returncode:
        # Older age releases support X25519 only and have no -pq flag.
        result = _age("age-keygen", input_bytes=b"")
    if result.returncode:
        raise TransferError("storage")
    identity = result.stdout.splitlines()[-1].decode("ascii")
    return identity, public_recipient(identity)


@sensitive_variables()
def public_recipient(identity):
    if not isinstance(identity, str) or not IDENTITY.fullmatch(identity):
        raise TransferError("key")
    result = _age("age-keygen", ("-y",), input_bytes=identity.encode() + b"\n")
    recipient = result.stdout.strip().decode("ascii")
    if result.returncode or not RECIPIENT.fullmatch(recipient):
        raise TransferError("key")
    return recipient


@sensitive_variables()
def wrap_identity(identity, wrapping_identity, job_id):
    public_recipient(identity)
    recipient = public_recipient(wrapping_identity)
    result = _age(
        "age", ("-r", recipient), input_bytes=f"{job_id}\n{identity}\n".encode()
    )
    if result.returncode:
        raise TransferError("storage")
    return result.stdout


@sensitive_variables()
def _identity_file(identity):
    if not isinstance(identity, str) or not IDENTITY.fullmatch(identity):
        raise TransferError("key")
    handle = TemporaryFile()
    handle.write(identity.encode() + b"\n")
    handle.seek(0)
    return handle


@sensitive_variables()
def unwrap_identity(ciphertext, wrapping_identity, job_id):
    if not 1 <= len(ciphertext) <= 1024:
        raise TransferError("key")
    with _identity_file(wrapping_identity) as handle:
        fd = handle.fileno()
        result = _age(
            "age",
            ("-d", "-i", f"/dev/fd/{fd}"),
            input_bytes=bytes(ciphertext),
            fds=(fd,),
        )
    prefix = f"{job_id}\n".encode()
    if result.returncode or not result.stdout.startswith(prefix):
        raise TransferError("key")
    try:
        identity = result.stdout[len(prefix) :].strip().decode("ascii")
    except UnicodeDecodeError as exc:
        raise TransferError("key") from exc
    if not IDENTITY.fullmatch(identity):
        raise TransferError("key")
    return identity


@contextmanager
@sensitive_variables()
def decrypted_package(source, identity, limit):
    # Fixed native X25519 envelope, one recipient, bounded header. The age
    # implementation checks the authentication tag and terminates at EOF.
    lines = [source.readline(100) for _ in range(4)]
    if (
        lines[0] != AGE_HEADER
        or not re.fullmatch(rb"-> X25519 [A-Za-z0-9+/]{43}\n", lines[1])
        or not re.fullmatch(rb"[A-Za-z0-9+/]{43}\n", lines[2])
        or not re.fullmatch(rb"--- [A-Za-z0-9+/]{43}\n", lines[3])
    ):
        raise TransferError("format")
    source.seek(0)
    with _identity_file(identity) as handle, TemporaryFile() as plaintext:
        fd = handle.fileno()
        result = _age(
            "age",
            ("-d", "-i", f"/dev/fd/{fd}"),
            source=source,
            output=plaintext,
            fds=(fd,),
        )
        if result.returncode:
            raise TransferError("key")
        if plaintext.tell() > limit:
            raise TransferError("limit")
        plaintext.seek(0)
        yield plaintext


def copy_verified(source, destination, descriptor, *, error="invalid"):
    remaining = descriptor["size"]
    expected = descriptor["sha256"]
    digest = hashlib.sha256()
    while remaining:
        chunk = source.read(min(remaining, CHUNK_SIZE))
        if not chunk:
            raise TransferError(error)
        digest.update(chunk)
        destination.write(chunk)
        remaining -= len(chunk)
    if digest.hexdigest() != expected:
        raise TransferError(error)


def _manifest_bytes(manifest):
    try:
        raw = json.dumps(
            manifest,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise TransferError("invalid") from exc
    if not 1 <= len(raw) <= MAX_MANIFEST:
        raise TransferError("metadata_limit")
    return raw


def write_package(output, recipient, manifest, files, open_source, limit):
    raw = _manifest_bytes(manifest)
    if len(files) > MAX_FILES:
        raise TransferError("file_limit")
    if len(raw) + sum(file["size"] for file in files) > limit:
        raise TransferError("limit")
    with TemporaryFile() as plaintext:
        plaintext.write(MAGIC)
        plaintext.write(len(raw).to_bytes(8, "big"))
        plaintext.write(raw)
        for descriptor in files:
            with open_source(descriptor) as source:
                copy_verified(source, plaintext, descriptor, error="source")
                if source.read(1):
                    raise TransferError("source")
        plaintext.seek(0)
        result = _age("age", ("-r", recipient), source=plaintext, output=output)
        if result.returncode:
            raise TransferError("storage")
        if output.tell() > limit:
            raise TransferError("limit")


def _unique_object(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise ValueError("Duplicate object key.")
        values[key] = value
    return values


def _invalid_constant(value):
    raise ValueError("Invalid JSON number.")


def read_manifest(source):
    if source.read(len(MAGIC)) != MAGIC:
        raise TransferError("format")
    size_bytes = source.read(8)
    size = int.from_bytes(size_bytes, "big")
    if len(size_bytes) != 8 or size < 1:
        raise TransferError("limit")
    if size > MAX_MANIFEST:
        raise TransferError("metadata_limit")
    raw = source.read(size)
    if len(raw) != size:
        raise TransferError("invalid")
    try:
        manifest = json.loads(
            raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant
        )
        if set(manifest) != {"snapshot_at", "revision", "graph"}:
            raise ValueError
        date = parse_datetime(manifest["snapshot_at"])
        if date is None or date.utcoffset() is None:
            raise ValueError
        revision = manifest["revision"]
        if not isinstance(revision, str) or len(revision) > 64:
            raise ValueError
    except (TypeError, ValueError, RecursionError, ValidationError) as exc:
        raise TransferError("invalid") from exc
    if raw != _manifest_bytes(manifest):
        raise TransferError("invalid")
    return manifest, hashlib.sha256(raw).hexdigest()
