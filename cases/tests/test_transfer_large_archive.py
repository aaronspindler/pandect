"""Version 2 frame boundaries and bounded metadata decoding."""

import hashlib
import json
import shutil
import zlib
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from cases.transfer_archive import TransferError
from cases.transfer_large_archive import (
    GZIP,
    LARGE_MAGIC,
    read_large_manifest,
    stage_large_manifest,
    write_large_package,
)

HEADER = {"snapshot_at": "2026-12-01T12:00:00+00:00", "revision": "test", "graph": {}}
CASE_RECORD = {"id": "7e5b8f4a-da27-4f6b-9b0a-3487343f31b8", "name": "Case 夜"}


class CollectedRecords(dict):
    def add(self, label, row):
        self.setdefault(label, []).append(row)


def make_frame(payload):
    return LARGE_MAGIC + len(payload).to_bytes(8, "big") + payload


def make_metadata(*rows):
    return b"".join(json.dumps(row).encode() + b"\n" for row in (HEADER, *rows))


class LargeCaseArchiveTests(SimpleTestCase):
    def test_writer_and_reader_preserve_order_digest_and_originals(self):
        body = ("Multi-chunk Unicode record 異" * 20_000) + "\nfinal line"
        rows = {"cases.case": [CASE_RECORD], "text.textevidence": [{"body": body}]}
        manifest = HEADER | {"graph": {"records": rows}}
        original = b"Synthetic private original\x00\xff"
        descriptor = {
            "size": len(original),
            "sha256": hashlib.sha256(original).hexdigest(),
        }
        limit = 32 * 1024
        metadata_limit = 1024 * 1024

        def copy_to_output(_command, _args, *, source, output):
            shutil.copyfileobj(source, output)
            return SimpleNamespace(returncode=0)

        package = BytesIO()
        with patch("cases.transfer_large_archive._age", side_effect=copy_to_output):
            digest = write_large_package(
                package,
                "synthetic-recipient",
                manifest,
                [descriptor],
                lambda _descriptor: BytesIO(original),
                limit,
                metadata_limit,
            )
        package.seek(0)
        staged = BytesIO()
        stage_large_manifest(package, staged, limit)
        self.assertEqual(package.read(), original)
        self.assertEqual(digest, hashlib.sha256(staged.getvalue()).hexdigest())

        staged.seek(0)
        verified, verified_digest = read_large_manifest(
            staged, CollectedRecords(), metadata_limit
        )
        self.assertEqual(verified, manifest)
        self.assertEqual(verified_digest, digest)

        staged.seek(0)
        published, _verified_digest = read_large_manifest(
            staged, CollectedRecords(), metadata_limit, expected_digest=digest
        )
        self.assertEqual(published, verified)

        staged.seek(0)
        unchanged = CollectedRecords()
        with self.assertRaises(TransferError) as failure:
            read_large_manifest(staged, unchanged, metadata_limit, expected_digest="")
        self.assertEqual(failure.exception.code, "invalid")
        self.assertEqual(unchanged, {})

    def test_decoding_rejects_truncation_trailing_bytes_and_invalid_rows(self):
        raw = make_metadata(["cases.case", CASE_RECORD])
        payload = zlib.compress(raw, wbits=GZIP)
        metadata = make_frame(payload)
        for frame in (
            metadata[:-1],
            metadata + b"extra",
            make_frame(payload + b"\x00"),
            make_frame(payload + zlib.compress(b"", wbits=GZIP)),
            make_frame(zlib.compress(raw[:-1], wbits=GZIP)),
            make_frame(
                zlib.compress(raw + b'["cases.case",{"id":1,"id":2}]\n', wbits=GZIP)
            ),
            make_frame(
                zlib.compress(make_metadata(["auth.permission", {}]), wbits=GZIP)
            ),
        ):
            with self.subTest(frame=frame), self.assertRaises(TransferError) as failure:
                read_large_manifest(BytesIO(frame), CollectedRecords(), 1024)
            self.assertEqual(failure.exception.code, "invalid")

    def test_enforces_compressed_expanded_row_and_record_limits(self):
        raw = make_metadata(["cases.case", CASE_RECORD])
        metadata = make_frame(zlib.compress(raw, wbits=GZIP))
        with self.assertRaises(TransferError) as failure:
            stage_large_manifest(BytesIO(metadata), BytesIO(), len(metadata) - 1)
        self.assertEqual(failure.exception.code, "limit")

        with self.assertRaises(TransferError) as failure:
            read_large_manifest(BytesIO(metadata), CollectedRecords(), len(raw) - 1)
        self.assertEqual(failure.exception.code, "metadata_limit")

        with (
            patch("cases.transfer_large_archive.MAX_MANIFEST", 1),
            self.assertRaises(TransferError) as failure,
        ):
            read_large_manifest(BytesIO(metadata), CollectedRecords(), len(raw))
        self.assertEqual(failure.exception.code, "metadata_limit")

        with (
            patch("cases.transfer_large_archive.MAX_LARGE_RECORDS", 0),
            self.assertRaises(TransferError) as failure,
        ):
            read_large_manifest(BytesIO(metadata), CollectedRecords(), len(raw))
        self.assertEqual(failure.exception.code, "record_limit")
