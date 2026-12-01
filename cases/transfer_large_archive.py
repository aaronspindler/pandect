"""Bounded version 2 metadata for an encrypted case package."""

import hashlib
import json
import zlib
from itertools import chain
from tempfile import TemporaryFile

from django.core.exceptions import ValidationError
from django.utils.dateparse import parse_datetime

from .transfer_archive import (
    CHUNK_SIZE,
    MAX_FILES,
    MAX_MANIFEST,
    TransferError,
    _age,
    _invalid_constant,
    _manifest_bytes,
    _unique_object,
    copy_verified,
)
from .transfer_graph_schema import FIELDS

LARGE_MAGIC = b"Pandect case package v2\n"
SECTION_OFFSET = len(LARGE_MAGIC) + 8
MAX_LARGE_METADATA = 2 * 1024**3
MAX_LARGE_RECORDS = 1_000_000
GZIP = 31


def _section_size(source):
    if source.read(len(LARGE_MAGIC)) != LARGE_MAGIC:
        raise TransferError("format")
    raw_size = source.read(8)
    size = int.from_bytes(raw_size, "big")
    if len(raw_size) != 8 or size < 1:
        raise TransferError("invalid")
    return size


def _read_section(source, size):
    while size:
        block = source.read(min(size, CHUNK_SIZE))
        if not block:
            raise TransferError("invalid")
        size -= len(block)
        yield block


def _write_metadata(output, manifest, compressed_limit, metadata_limit):
    graph = manifest["graph"]
    records = graph["records"]
    if sum(len(rows) for rows in records.values()) > MAX_LARGE_RECORDS:
        raise TransferError("record_limit")
    header = manifest | {
        "graph": {key: graph[key] for key in graph if key != "records"}
    }
    rows = ([label, row] for label in records for row in records[label])
    encoder = zlib.compressobj(level=4, wbits=GZIP)
    expanded_limit = min(metadata_limit, MAX_LARGE_METADATA)
    compressed_size = 0
    for value in chain((header,), rows):
        raw = _manifest_bytes(value) + b"\n"
        expanded_limit -= len(raw)
        if expanded_limit < 0:
            raise TransferError("metadata_limit")
        block = encoder.compress(raw)
        compressed_size += len(block)
        if compressed_size > compressed_limit:
            raise TransferError("limit")
        output.write(block)
    block = encoder.flush()
    compressed_size += len(block)
    if compressed_size > compressed_limit:
        raise TransferError("limit")
    output.write(block)
    return compressed_size


def write_large_package(
    output, recipient, manifest, files, open_source, limit, metadata_limit
):
    """Write one age package and return the digest of its framed metadata."""
    if len(files) > MAX_FILES:
        raise TransferError("file_limit")
    compressed_limit = limit - SECTION_OFFSET - sum(file["size"] for file in files)
    if compressed_limit < 1:
        raise TransferError("limit")
    with TemporaryFile() as plaintext:
        plaintext.seek(SECTION_OFFSET)
        size = _write_metadata(plaintext, manifest, compressed_limit, metadata_limit)

        prefix = LARGE_MAGIC + size.to_bytes(8, "big")
        plaintext.seek(0)
        plaintext.write(prefix)
        digest = hashlib.sha256(prefix)
        for block in _read_section(plaintext, size):
            digest.update(block)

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
    return digest.hexdigest()


def stage_large_manifest(source, staged, limit):
    """Copy the framed metadata and leave the plaintext at the first original."""
    size = _section_size(source)
    if size + SECTION_OFFSET > limit:
        raise TransferError("limit")
    staged.write(LARGE_MAGIC + size.to_bytes(8, "big"))
    for block in _read_section(source, size):
        staged.write(block)


def _metadata_lines(source, size, digest, metadata_limit):
    decoder = zlib.decompressobj(GZIP)
    remaining = min(metadata_limit, MAX_LARGE_METADATA)
    line = bytearray()
    try:
        for chunk in _read_section(source, size):
            if digest is not None:
                digest.update(chunk)
            while chunk:
                block = decoder.decompress(chunk, min(CHUNK_SIZE, remaining + 1))
                if decoder.unused_data:
                    raise TransferError("invalid")
                chunk = decoder.unconsumed_tail
                remaining -= len(block)
                if remaining < 0:
                    raise TransferError("metadata_limit")

                start = 0
                while start < len(block):
                    newline = block.find(b"\n", start)
                    end = len(block) if newline < 0 else newline
                    if len(line) + end - start > MAX_MANIFEST:
                        raise TransferError("metadata_limit")
                    line.extend(block[start:end])
                    if newline < 0:
                        break
                    yield line
                    line = bytearray()
                    start = newline + 1
    except zlib.error as exc:
        raise TransferError("invalid") from exc
    if not decoder.eof or line or source.read(1):
        raise TransferError("invalid")


def _json_value(line):
    try:
        return json.loads(
            line.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_invalid_constant,
        )
    except (ValueError, RecursionError) as exc:
        raise TransferError("invalid") from exc


def _metadata_header(line):
    manifest = _json_value(line)
    if type(manifest) is not dict or set(manifest) != {
        "snapshot_at",
        "revision",
        "graph",
    }:
        raise TransferError("invalid")
    try:
        date = parse_datetime(manifest["snapshot_at"])
    except (TypeError, ValueError, ValidationError) as exc:
        raise TransferError("invalid") from exc
    graph = manifest["graph"]
    revision = manifest["revision"]
    if (
        date is None
        or date.utcoffset() is None
        or type(revision) is not str
        or len(revision) > 64
        or type(graph) is not dict
        or "records" in graph
    ):
        raise TransferError("invalid")
    return manifest


def read_large_manifest(source, records, metadata_limit, *, expected_digest=None):
    """Validate a staged metadata frame and add each row to the caller's store."""
    size = _section_size(source)
    if size > MAX_LARGE_METADATA:
        raise TransferError("limit")
    digest = hashlib.sha256(LARGE_MAGIC + size.to_bytes(8, "big"))
    if expected_digest is not None:
        for block in _read_section(source, size):
            digest.update(block)
        if source.read(1) or digest.hexdigest() != expected_digest:
            raise TransferError("invalid")
        source.seek(SECTION_OFFSET)

    lines = _metadata_lines(
        source, size, digest if expected_digest is None else None, metadata_limit
    )
    first = next(lines, None)
    if first is None:
        raise TransferError("invalid")
    manifest = _metadata_header(first)
    del first
    for count, line in enumerate(lines, start=1):
        if count > MAX_LARGE_RECORDS:
            raise TransferError("record_limit")
        value = _json_value(line)
        if (
            type(value) is not list
            or len(value) != 2
            or type(value[0]) is not str
            or value[0] not in FIELDS
            or type(value[1]) is not dict
        ):
            raise TransferError("invalid")
        records.add(value[0], value[1])
    manifest["graph"]["records"] = records
    return manifest, digest.hexdigest()
