"""Read a small self-contained BagIt ZIP in the isolated parser. Never extract it."""

import re
import stat
import struct
import unicodedata
import zlib
from hashlib import sha256
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from core.parser_contract import MAX_BYTES, ParserFailure

PAYLOAD = "manifest-sha256.txt"
TAGS = "tagmanifest-sha256.txt"
MAX_ENTRIES = 256
MAX_EXPANDED = 32 * 1024 * 1024
MAX_TAG = 128 * 1024
MAX_PATH = 240


def _require(condition):
    if not condition:
        raise ParserFailure("malformed_input")


def _check_paths(files, directories):
    """Apply the same collision rules to absent listed files and ZIP members."""
    names = {}
    for path in files | directories:
        _require(0 < len(path.encode()) <= MAX_PATH)
        _require(not any(unicodedata.category(c).startswith("C") for c in path))
        parts = path.split("/")
        for i, part in enumerate(parts, 1):
            _require(
                part
                and part == part.lstrip(" ").rstrip(" .")
                and not re.search(r'[\\:*?"<>|]', part)
            )
            _require(
                not re.fullmatch(
                    r"con|prn|aux|nul|com[0-9]|lpt[0-9]", part.split(".")[0], re.I
                )
            )
            name = "/".join(parts[:i])
            key = unicodedata.normalize("NFC", name.casefold())
            _require(names.setdefault(key, name) == name)
            if i < len(parts) or path in directories:
                _require(name not in files)


def _check_extra(extra):
    # Only timestamp and UID/GID fields. In particular, no alternate paths or links.
    while extra:
        kind, size = struct.unpack_from("<HH", extra)
        _require(kind in {0x5455, 0x7875} and len(extra) >= 4 + size)
        extra = extra[4 + size :]


def _member(content, info, offset):
    """Require one contiguous local record per central entry, with no descriptors."""
    _require(info.header_offset == offset and info.volume == 0)
    _require(info.create_system in {0, 3} and not info.flag_bits & ~0x806)
    _require(info.compress_type in {ZIP_STORED, ZIP_DEFLATED})
    _require(info.filename == info.orig_filename and not info.comment)
    mode = stat.S_IFMT(info.external_attr >> 16)
    _require(mode in {0, stat.S_IFDIR if info.is_dir() else stat.S_IFREG})
    _require(not info.external_attr & 0x408)  # DOS volume label or reparse point.
    if info.is_dir():
        _require(info.file_size == 0)
    else:
        _require(not info.external_attr & 0x10)
    _check_extra(info.extra)
    header = struct.unpack_from("<4s5H3I2H", content, offset)
    magic, _, flags, method, _, _, crc, packed, size, name_len, extra_len = header
    _require(
        magic == b"PK\x03\x04"
        and (flags, method) == (info.flag_bits, info.compress_type)
    )
    _require((crc, packed, size) == (info.CRC, info.compress_size, info.file_size))
    start = offset + 30
    name_end = start + name_len
    encoding = "utf-8" if flags & 0x800 else "ascii"
    _require(content[start:name_end] == info.filename.encode(encoding))
    start = name_end + extra_len
    _check_extra(content[name_end:start])
    end = start + packed
    _require(end <= len(content))
    data = content[start:end]
    if method == ZIP_DEFLATED:
        # ZipExtFile stops at the declared size. Check the end of the stream too.
        stream = zlib.decompressobj(-15)
        data = stream.decompress(data, size + 1)
        _require(stream.eof and not stream.unused_data)
    _require(len(data) == size and zlib.crc32(data) == crc)
    return data, end


def _archive(content):
    # A single disk, no ZIP64, comment, prepended bytes or trailing records.
    magic, disk, first, count, total, length, start, comment = struct.unpack(
        "<4s4H2IH", content[-22:]
    )
    _require(magic == b"PK\x05\x06" and disk == first == comment == 0)
    _require(count == total and start + length == len(content) - 22)
    if count > MAX_ENTRIES or length > 256 * 1024:
        raise ParserFailure("input_limit")
    files, directories = {}, set()
    with ZipFile(BytesIO(content)) as archive:
        members = archive.infolist()
        _require(len(members) == count and archive.start_dir == start)
        if sum(m.file_size for m in members) > MAX_EXPANDED:
            raise ParserFailure("input_limit")
        offset = 0
        for info in sorted(members, key=lambda m: m.header_offset):
            if info.file_size > MAX_BYTES:
                raise ParserFailure("input_limit")
            data, offset = _member(content, info, offset)
            if info.is_dir():
                path = info.filename[:-1]
                _require(path not in directories)
                directories.add(path)
            else:
                _require(info.filename not in files)
                files[info.filename] = data
        _require(offset == start)
    _check_paths(files.keys(), directories)
    root = ""
    if "bagit.txt" not in files:
        root = next(iter(files)).split("/")[0] + "/"
        _require(all(p.startswith(root) for p in files))
        _require(all((p + "/").startswith(root) for p in directories))
        files = {p.removeprefix(root): data for p, data in files.items()}
        directories = {p.removeprefix(root) for p in directories if p != root[:-1]}
    return root, files, directories


def _tag(data):
    if len(data) > MAX_TAG:
        raise ParserFailure("input_limit")
    text = data.decode("utf-8")
    _require(
        not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x85\u2028\u2029]|\r(?!\n)", text)
    )
    return text


def _listed(manifests):
    listed = {}
    for name, text in manifests.items():
        for line, raw in enumerate(text.splitlines(), 1):
            if line > MAX_ENTRIES:
                raise ParserFailure("input_limit")
            match = re.fullmatch(r"([0-9a-fA-F]{64})[ \t]+(.+)", raw)
            _require(match)
            digest, encoded = match.groups()
            _require(not re.search(r"%(?!25)", encoded))
            path = encoded.replace("%25", "%")
            _require(path.startswith("data/") == (name == PAYLOAD))
            _require(path not in listed and not path.startswith("tagmanifest-"))
            listed[path] = {"manifest": name, "line": line, "expected": digest.lower()}
    _require(TAGS not in manifests or PAYLOAD in listed)
    return listed


def parse(operation, content, options):
    root, files, directories = _archive(content)
    declaration = re.fullmatch(
        r"BagIt-Version: (0\.97|1\.0)\r?\nTag-File-Character-Encoding: UTF-8\r?\n?",
        _tag(files["bagit.txt"]),
    )
    _require(declaration and PAYLOAD in files)
    manifests = {}
    for path, data in files.items():
        if path.startswith(("manifest-", "tagmanifest-")):
            _require(path in {PAYLOAD, TAGS})
            manifests[path] = _tag(data)
    listed = _listed(manifests)
    _check_paths(files.keys() | listed.keys(), directories)
    warnings = []
    if "fetch.txt" in files:
        warnings.append(
            "The delivery includes fetch.txt. Remote files were not requested."
        )
    payload = [data for path, data in files.items() if path.startswith("data/")]
    if not any(path.startswith("data/") for path in listed):
        warnings.append("The manifest lists no payload files.")
    if not payload and "data" not in directories:
        warnings.append("No payload directory was supplied.")
    if "bag-info.txt" in files:
        oxum = [
            line.partition(":")[2].strip()
            for line in _tag(files["bag-info.txt"]).splitlines()
            if line.partition(":")[0].lower() == "payload-oxum"
        ]
        if oxum and oxum != [f"{sum(map(len, payload))}.{len(payload)}"]:
            warnings.append(
                "Payload-Oxum does not agree with the received bytes and file count."
            )
    entries = []
    for path in sorted(files.keys() | listed.keys()):
        entry = {"path": path, **listed.get(path, {})}
        if path not in files:
            status = "Missing"
        else:
            data = files[path]
            entry.update(bytes=len(data), actual=sha256(data).hexdigest())
            if path in listed:
                status = (
                    "Verified" if entry["actual"] == entry["expected"] else "Changed"
                )
            else:
                status = "Unlisted" if path.startswith("data/") else "Unchecked"
        entries.append({**entry, "status": status})
    return {
        "root": root,
        "version": declaration[1],
        "manifests": manifests,
        "entries": entries,
        "warnings": warnings,
    }
