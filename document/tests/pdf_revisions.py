"""Isolated research fixture for one writer profile. No production parser dispatch."""

import re
import sys
import zlib
from base64 import b64encode
from hashlib import sha256
from itertools import combinations, pairwise
from pathlib import Path
from xml.etree import ElementTree

PDF_LIMIT = 512 * 1024
XML_LIMIT = 16 * 1024
FOOTER = re.compile(rb"\nstartxref\n([1-9][0-9]{0,5})\n%%EOF\n")
VR = "http://uri.etsi.org/19102/v1.4.1#"
DS = "http://www.w3.org/2000/09/xmldsig#"
SHA256 = "http://www.w3.org/2001/04/xmlenc#sha256"


def require(condition):
    if not condition:
        raise ValueError("Outside the generated profile")


def classic(raw, offset, end):
    """Check the original LF-only table and each generation-zero object boundary."""
    rows, trailer = raw[offset:end].split(b"\ntrailer\n")
    marker, section, free, *entries = rows.splitlines()
    size = len(entries) + 1
    require(
        marker == b"xref"
        and 2 <= size <= 16
        and section == f"0 {size}".encode()
        and free == b"0000000000 65535 f "
        and trailer == f"<<\n/Size {size}\n/Root 3 0 R\n/Info 1 0 R\n>>".encode()
    )
    positions = {}
    for number, entry in enumerate(entries, start=1):
        require(re.fullmatch(rb"[0-9]{10} 00000 n ", entry))
        start = int(entry[:10])
        require(raw.startswith(f"{number} 0 obj\n".encode(), start))
        positions[number] = start
    for start, stop in pairwise([*positions.values(), offset]):
        obj = raw[start:stop]
        require(obj.endswith(b"\nendobj\n") and obj.count(b"endobj") == 1)
    return positions


def increment(raw, boundary, previous, offset, end, positions):
    """Only one replacement entry in the compressed cross-reference stream."""
    entry, compressed = raw[offset:end].split(b"\nstream\n")
    size = len(positions) + 1
    number = int(raw[boundary : boundary + 3].split()[0])
    require(
        number in positions and raw.startswith(f"{number} 0 obj\n".encode(), boundary)
    )
    obj = raw[boundary:offset]
    require(obj.endswith(b"\nendobj\n") and obj.count(b"endobj") == 1)
    if number != 1:
        stream = re.fullmatch(
            rb"[0-9]+ 0 obj\n<<\n/Length ([0-9]{1,6})\n>>\nstream\n"
            rb"(.*)\nendstream\nendobj\n",
            obj,
            re.S,
        )
        require(stream and int(stream[1]) == len(stream[2]))
    require(compressed.endswith(b"\nendstream\nendobj"))
    compressed = compressed.removesuffix(b"\nendstream\nendobj")
    info = "/Info 1 0 R\n" if number == 1 else ""
    require(
        entry
        == (
            f"{size} 0 obj<<\n/Type /XRef\n/Size {size + 1}\n/Root 3 0 R\n"
            f"/Filter /FlateDecode\n/Index [ {number} 1 ]\n/W [ 1 4 2 ]\n"
            f"{info}/Prev {previous}\n/Length {len(compressed)}\n>>"
        ).encode()
    )
    decoder = zlib.decompressobj()
    row = decoder.decompress(compressed, 8)
    require(
        decoder.eof
        and not decoder.unused_data
        and row == b"\x01" + boundary.to_bytes(4) + b"\x00\x00"
    )
    positions[number] = boundary
    return number


def inspect(raw):
    from pypdf.generic import IndirectObject, StreamObject

    from document.parsers import _pdf_reader

    endings = list(FOOTER.finditer(raw))
    require(
        len(endings) in (1, 2)
        and endings[-1].end() == len(raw)
        and raw.count(b"startxref") == raw.count(b"%%EOF") == len(endings)
        and raw.count(b"/Prev") == len(endings) - 1
        and b"/Encrypt" not in raw
        and b"/XRefStm" not in raw
    )
    first, last = endings[0], endings[-1]
    original, current = int(first[1]), int(last[1])
    positions = classic(raw, original, first.start())
    result = {"sha256": sha256(raw).hexdigest(), "bytes": len(raw), "xref": current}
    if len(endings) == 2:
        number = increment(raw, first.end(), original, current, last.start(), positions)
        result.update(boundary=first.end(), previous=original, replaced=number)
    reader = _pdf_reader(raw)
    require(
        not reader.is_encrypted
        and reader.xref[0] == positions
        and len(reader.pages) == 1
    )
    page = reader.pages[0]
    if "/Contents" in page:
        ref = page.raw_get("/Contents")
        require(
            isinstance(ref, IndirectObject)
            and ref.generation == 0
            and ref.idnum in positions
            and isinstance(ref.get_object(), StreamObject)
        )
    if result.get("replaced") == 1:
        require(set(reader.trailer["/Info"]) == {"/Producer", "/Title"})
    elif "replaced" in result:
        require(page.raw_get("/Contents").idnum == result["replaced"])
    return result, reader


def range_matches(raw, reader, claimed, message):
    """Compare just the two byte runs. The excluded placeholder stays unverified."""
    if (
        not re.fullmatch(r"[0-9]{1,8}(?: [0-9]{1,8}){3}", claimed or "")
        or not message
        or raw.count(b"/ByteRange") != 1
    ):
        return False
    (field,) = reader.root_object["/AcroForm"]["/Fields"]
    sig = field["/V"]
    start, count, second, remaining = map(int, claimed.split())
    return (
        field["/FT"] == sig["/Type"] == "/Sig"
        and list(sig["/ByteRange"]) == [start, count, second, remaining]
        and start == 0 < count < second < len(raw)
        and second + remaining == len(raw)
        and raw[:count].endswith(b"/Contents ")
        and raw[count:second]
        == b"<" + sig["/Contents"].original_bytes.hex().encode() + b">"
        and encoded(raw[:count] + raw[second:]) == message
    )


def encoded(data):
    return b64encode(sha256(data).digest()).decode()


def report_fields(xml, raw, reader):
    """One ETSI v1.4.1 report. Keep the reported outcome separate from a byte match."""
    require(len(xml) <= XML_LIMIT)
    text = xml.decode("utf-8").removeprefix('<?xml version="1.0" encoding="UTF-8"?>')
    require("\0" not in text and "<!" not in text and "<?" not in text)
    root = ElementTree.fromstring(text)
    require(root.tag == f"{{{VR}}}ValidationReport" and len(list(root.iter())) <= 128)
    (report,) = root.findall(f"{{{VR}}}SignatureValidationReport")
    require(
        all(
            node.tag.startswith(
                (f"{{{VR}}}", f"{{{DS}}}", "{http://uri.etsi.org/01903/v1.3.2#}")
            )
            for node in root.iter()
        )
    )

    def field(path, attribute=None):
        node = report
        for step in path.split("/"):
            found = node.findall(step, {"": VR, "ds": DS})
            if not found:
                return None
            (node,) = found
        require(not len(node))
        return node.get(attribute) if attribute else (node.text or "").strip()

    doc = "SignersDocument/DigestAlgAndValue/"
    digest = field(doc + "ds:DigestValue")
    algorithm = field(doc + "ds:DigestMethod", "Algorithm")
    claimed = field("SignatureAttributes/ByteRange")
    message = field("SignatureAttributes/MessageDigest/Digest")
    matched = None
    if claimed is not None or message is not None:
        # SignersDocument may describe the *previous* revision. Do not apply
        # a whole-file digest to a pair of ranges, or combine uncertain scopes.
        if (
            report.find(f"{{{VR}}}SignersDocument") is None
            and report.find(
                f"{{{VR}}}SignatureAttributes/{{{VR}}}MessageDigest[@Signed='true']"
            )
            is not None
            and range_matches(raw, reader, claimed, message)
        ):
            matched = "reported byte ranges"
    elif (
        algorithm == SHA256
        and digest == encoded(raw)
        and len(report.find(f"{{{VR}}}SignersDocument")) == 1
    ):
        matched = "document bytes"
    return {
        "sha256": sha256(xml).hexdigest(),
        "validation_time": field("ValidationTimeInfo/ValidationTime"),
        "policy": field(
            "ValidationConstraintsEvaluationReport/SignatureValidationPolicy/PolicyName"
        ),
        "indication": field("SignatureValidationStatus/MainIndication"),
        "algorithm": algorithm,
        "document_digest": digest,
        "byte_range": claimed,
        "message_digest": message,
        "matched": matched,
    }


def parse(operation, content, options):
    import pypdf

    sizes = options["sizes"]
    require(1 <= len(sizes) <= 5 and all(0 < size <= PDF_LIMIT for size in sizes))
    tail = len(content) - sum(sizes)
    require(0 < tail <= XML_LIMIT if len(sizes) == 1 else tail == 0)
    files, originals = [], []
    start = 0
    for size in sizes:
        raw = content[start : start + size]
        original, reader = inspect(raw)
        files.append(raw)
        originals.append(original)
        start += size
    result = {"parser": f"pypdf {pypdf.__version__}", "originals": originals}
    if len(files) == 1:
        result["report"] = report_fields(content[start:], raw, reader)
        return result

    links = []
    for i, j in combinations(range(len(files)), 2):
        a, b = sorted((i, j), key=lambda n: len(files[n]))
        first, last = originals[a], originals[b]
        if (
            last.get("boundary") == first["bytes"]
            and last["previous"] == first["xref"]
            and files[b].startswith(files[a])
            and files.count(files[a]) == 1
        ):
            links.append([a, b])
    result["links"] = links
    return result


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from core import parsers

    def offline(event, args):
        if event.startswith("socket."):
            raise SystemExit("Network access attempted")

    sys.addaudithook(offline)
    parsers.PARSER_MODULES["document"] = "document.tests.pdf_revisions"
    parsers._child()
