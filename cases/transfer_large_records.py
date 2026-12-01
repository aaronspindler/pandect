"""Store large transfer records on disk with a bounded ID and offset index."""

import json
from collections.abc import Mapping
from uuid import UUID

from .transfer_archive import MAX_MANIFEST, TransferError
from .transfer_large_archive import MAX_LARGE_METADATA, MAX_LARGE_RECORDS


class _Rows:
    def __init__(self, file, offsets):
        self._file = file
        self._offsets = offsets

    def __len__(self):
        return len(self._offsets)

    def __iter__(self):
        for identifier in self._offsets:
            yield self.get(identifier)

    def ids(self):
        return self._offsets.keys()

    def encoded_size(self, identifier):
        return self._offsets[identifier][1]

    def get(self, identifier):
        location = self._offsets.get(identifier)
        if location is None:
            return None
        offset, size = location
        # Every lookup seeks independently, so nested readers and edits to an
        # existing row do not change the position of another iterator.
        self._file.seek(offset)
        raw = self._file.read(size)
        if len(raw) != size:
            raise TransferError("storage")
        return json.loads(raw)


class DiskRecords(Mapping):
    """Index rows in the caller's initially empty temporary file."""

    def __init__(self, file, metadata_limit):
        self._file = file
        self.metadata_limit = min(metadata_limit, MAX_LARGE_METADATA)
        self._labels = {}
        self._size = 0
        self._count = 0

    def __getitem__(self, label):
        return _Rows(self._file, self._labels[label])

    def __iter__(self):
        return iter(self._labels)

    def __len__(self):
        return len(self._labels)

    @staticmethod
    def _identifier(row):
        identifier = row.get("id") if type(row) is dict else None
        if type(identifier) is not str or len(identifier) != 36:
            raise TransferError("invalid")
        try:
            canonical = str(UUID(identifier))
        except ValueError:
            raise TransferError("invalid") from None
        if canonical != identifier:
            raise TransferError("invalid")
        return identifier

    def _store(self, row, location=None):
        try:
            raw = json.dumps(
                row, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            ).encode("utf-8")
        except TypeError, ValueError, RecursionError:
            raise TransferError("invalid") from None
        size = len(raw)
        if size > MAX_MANIFEST:
            raise TransferError("metadata_limit")
        if location is not None and size <= location[1]:
            offset = location[0]
        else:
            offset = self._size
            if offset + size > self.metadata_limit:
                raise TransferError("metadata_limit")
        if self._file.tell() != offset:
            self._file.seek(offset)
        self._file.write(raw)
        self._size = max(self._size, offset + size)
        return offset, size

    def add(self, label, row):
        identifier = self._identifier(row)
        offsets = self._labels.get(label)
        if offsets is not None and identifier in offsets:
            raise TransferError("invalid")
        if self._count >= MAX_LARGE_RECORDS:
            raise TransferError("record_limit")
        location = self._store(row)
        self._labels.setdefault(label, {})[identifier] = location
        self._count += 1

    def replace(self, label, row):
        identifier = self._identifier(row)
        offsets = self._labels[label]
        offsets[identifier] = self._store(row, offsets[identifier])
