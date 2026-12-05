"""Store large transfer records and their offset index in private temporary files."""

import json
import sqlite3
from collections.abc import Mapping
from contextlib import closing, contextmanager
from tempfile import NamedTemporaryFile, TemporaryFile
from uuid import UUID

from .transfer_archive import MAX_MANIFEST, TransferError
from .transfer_large_archive import MAX_LARGE_METADATA, MAX_LARGE_RECORDS

MAX_INDEX_BYTES = 256 * 1024**2


class _Ids:
    def __init__(self, rows):
        self._rows = rows

    def __contains__(self, identifier):
        return self._rows._location(identifier) is not None


class _Rows:
    def __init__(self, file, index, label, count):
        self._file = file
        self._index = index
        self._label = label
        self._count = count

    def __len__(self):
        return self._count

    def __iter__(self):
        with closing(
            self._index.execute(
                "SELECT offset, size FROM offsets WHERE label = ? ORDER BY rowid",
                (self._label,),
            )
        ) as rows:
            for offset, size in rows:
                yield self._read(offset, size)

    def ids(self):
        return _Ids(self)

    def _location(self, identifier):
        with closing(
            self._index.execute(
                "SELECT offset, size FROM offsets WHERE label = ? AND identifier = ?",
                (self._label, identifier),
            )
        ) as rows:
            return rows.fetchone()

    def encoded_size(self, identifier):
        return self._location(identifier)[1]

    def get(self, identifier):
        location = self._location(identifier)
        return self._read(*location) if location is not None else None

    def _read(self, offset, size):
        # Every lookup seeks independently, so nested readers and edits to an
        # existing row do not change the position of another iterator.
        self._file.seek(offset)
        raw = self._file.read(size)
        if len(raw) != size:
            raise TransferError("storage")
        return json.loads(raw)


class _ValidationKeys:
    def __init__(self, index):
        self._index = index

    def __bool__(self):
        with closing(
            self._index.execute("SELECT 1 FROM validation_keys LIMIT 1")
        ) as rows:
            return rows.fetchone() is not None

    def __contains__(self, key):
        with closing(
            self._index.execute("SELECT 1 FROM validation_keys WHERE key = ?", (key,))
        ) as rows:
            return rows.fetchone() is not None

    def __setitem__(self, key, value):
        self._index.execute("INSERT INTO validation_keys VALUES (?, ?)", (key, value))

    def setdefault(self, key, value):
        self._index.execute(
            "INSERT OR IGNORE INTO validation_keys VALUES (?, ?)", (key, value)
        )

    def pop(self, key, default):
        with closing(
            self._index.execute(
                "DELETE FROM validation_keys WHERE key = ? RETURNING value", (key,)
            )
        ) as rows:
            row = rows.fetchone()
        return row[0] if row is not None else default


class DiskRecords(Mapping):
    """Index rows using a fixed-size cache backed by a temporary database."""

    def __init__(self, file, index, metadata_limit):
        self._file = file
        self._index = index
        self.metadata_limit = min(metadata_limit, MAX_LARGE_METADATA)
        self._labels = {}
        self._size = 0
        self._count = 0

    @classmethod
    @contextmanager
    def open(cls, metadata_limit, *, directory=None):
        with (
            TemporaryFile(dir=directory) as spool,
            NamedTemporaryFile(dir=directory) as database,
            closing(sqlite3.connect(database.name)) as index,
        ):
            index.execute("PRAGMA journal_mode = OFF")
            index.execute("PRAGMA cache_size = -2048")
            page_size = index.execute("PRAGMA page_size").fetchone()[0]
            index.execute(f"PRAGMA max_page_count = {MAX_INDEX_BYTES // page_size}")
            index.executescript(
                """
                CREATE TABLE offsets (
                    label INTEGER NOT NULL,
                    identifier TEXT NOT NULL,
                    offset INTEGER NOT NULL,
                    size INTEGER NOT NULL,
                    UNIQUE (label, identifier)
                );
                CREATE INDEX offsets_label ON offsets (label);
                """
            )
            yield cls(spool, index, metadata_limit)

    def __getitem__(self, label):
        number, count = self._labels[label]
        return _Rows(self._file, self._index, number, count)

    def __iter__(self):
        return iter(self._labels)

    def __len__(self):
        return len(self._labels)

    @contextmanager
    def validation_keys(self):
        """Use the same size and cache limits as the record offset index."""
        try:
            self._index.execute(
                "CREATE TABLE validation_keys "
                "(key BLOB PRIMARY KEY, value BLOB NOT NULL) WITHOUT ROWID"
            )
            try:
                yield _ValidationKeys(self._index)
            finally:
                self._index.execute("DROP TABLE IF EXISTS validation_keys")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode == sqlite3.SQLITE_FULL:
                raise TransferError("metadata_limit") from None
            raise

    @staticmethod
    def _identifier(row):
        identifier = row.get("id") if type(row) is dict else None
        if type(identifier) is not str or len(identifier) != 36:
            raise TransferError("invalid")
        try:
            value = UUID(identifier)
        except ValueError:
            raise TransferError("invalid") from None
        if str(value) != identifier:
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
        offsets = self.get(label)
        if offsets is not None and offsets._location(identifier) is not None:
            raise TransferError("invalid")
        if self._count >= MAX_LARGE_RECORDS:
            raise TransferError("record_limit")
        number, count = self._labels.get(label, (len(self._labels), 0))
        offset, size = self._store(row)
        self._index.execute(
            "INSERT INTO offsets VALUES (?, ?, ?, ?)",
            (number, identifier, offset, size),
        )
        self._labels[label] = number, count + 1
        self._count += 1

    def replace(self, label, row):
        identifier = self._identifier(row)
        location = self[label]._location(identifier)
        if location is None:
            raise KeyError(identifier)
        offset, size = self._store(row, location)
        self._index.execute(
            "UPDATE offsets SET offset = ?, size = ? "
            "WHERE label = ? AND identifier = ?",
            (offset, size, self._labels[label][0], identifier),
        )
