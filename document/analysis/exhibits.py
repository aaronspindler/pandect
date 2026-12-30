"""Compare literal report references, a confirmed IPED list and selected files."""

import hashlib
import re
from collections import Counter, defaultdict

from core.analysis.errors import AnalysisError
from core.analysis.sources import output
from core.parsers import read_source, run_parser
from document.analysis.references import finding, validate_selection
from document.iped_parser import MAX_ROWS

# Deliberately avoid matching just the A in A-1 or inferring a range or list.
EXHIBIT = re.compile(
    r"\b(?i:exhibits?)\b(?:[ \t]+[^\s,;:]{1,65}"
    r"(?:[ \t]+[-–—/&][ \t]*(?!(?i:exhibits?)\b)[^\s,;:]{1,65}"
    r"|(?:,[ \t]*|[ \t]+(?i:and|or|to)[ \t]+)(?:[A-Z]\b|[0-9]{1,65}))?)?"
)
LABEL = re.compile(r"(?:(?i:exhibit)[ \t]+)?([A-Z]|[1-9][0-9]{0,2})")


def _label(text):
    match = LABEL.fullmatch(text)
    return match[1] if match else None


def _report_mentions(report, issues, read):
    content, _ = read(report)
    try:
        parsed = run_parser("document", content)
    except AnalysisError as error:
        if error.code != "malformed_input":
            raise
        parsed = {}
    if parsed.get("format") != "PDF" or not parsed.get("pages"):
        issues.append("The report has no readable PDF pages.")
        return {}, ""
    mentions = defaultdict(list)
    count = 0
    for page in parsed["pages"]:
        number = page["page"]
        if not page["native_text"]:
            issues.append(f"No native text on page {number}.")
        for match in EXHIBIT.finditer(page["text"]):
            if count == MAX_ROWS:
                issues.append("Stopped after 128 exhibit references.")
                return mentions, parsed["version"]
            count += 1
            text = match[0].removesuffix(".")
            mentions[_label(text)].append(
                report.anchor(page=number, excerpt=text, page_offset=match.start())
            )
    return mentions, parsed["version"]


def _file(source, read):
    content, checksum = read(source)
    return {
        "source_id": source.id,
        "name": source.item.original_filename,
        "size": len(content),
        "sha256": checksum,
        # Only reproduce IPED's legacy fields to find possible matches.
        "md5": hashlib.md5(content, usedforsecurity=False).hexdigest(),
        "sha1": hashlib.sha1(content, usedforsecurity=False).hexdigest(),
    }, content


def _compare_row(row, files, reference):
    """Keep each acquisition. A row link comes from the reviewer, never IPED."""
    if row.get("issue"):
        return "Unchecked row", []
    fields = [key for key in ("md5", "sha1") if row[key]]
    comparisons = []
    verified = conflicts = 0
    for file, content in files:
        same_name = bool(row["name"]) and row["name"] == file["name"]
        agreeing = [key.upper() for key in fields if file[key] == row[key].lower()]
        same_bytes = reference is not None and content == reference[1]
        supplied = reference is not None and file == reference[0]
        if not (same_name or agreeing or same_bytes):
            continue
        mismatch = len(agreeing) != len(fields) or (
            row["size"] and int(row["size"]) != file["size"]
        )
        if mismatch:
            decision = "Conflict with reported size or digest"
            conflicts += 1
        elif supplied:
            decision = "Reviewer-supplied reference"
        elif same_bytes:
            decision = "Verified identical bytes"
            verified += 1
        elif reference is not None:
            decision = "Different from supplied bytes"
            conflicts += 1
        else:
            decision = "Possible match"
        comparisons.append(
            {
                "source_id": file["source_id"],
                "sha256": file["sha256"],
                "comparison": decision,
                "same_name": same_name,
                "matching_digests": agreeing,
                "supplied": supplied,
                "identical_bytes": same_bytes and not supplied,
            }
        )
    if conflicts or len({c["sha256"] for c in comparisons}) > 1:
        return "File conflict", comparisons
    if verified:
        return "Verified identical bytes", comparisons
    if comparisons:
        return "Possible match", comparisons
    if fields and files:
        return "No file match in selection", []
    return "Unchecked row", []


def _inventory_matches(inventory, field, mentions, rows, limited):
    by_label = defaultdict(list)
    for row in rows:
        by_label[_label(row.get("bookmark", ""))].append(row["line"])
    findings = []
    for label, citations in mentions.items():
        if not label:
            for anchor in citations:
                findings.append(
                    finding(
                        "Unclear report reference",
                        [anchor],
                        {
                            "Report text": anchor["excerpt"],
                            "Reason": "Review the full label.",
                        },
                    )
                )
            continue
        numbers = by_label.get(label, [])
        if len(numbers) > 1:
            status = "Duplicate inventory label"
        elif len(numbers) == 1:
            status = "One inventory entry"
        elif limited:
            status = "No exact label · incomplete coverage"
        else:
            status = "Missing from selected inventory"
        entries = [inventory.anchor(source_row=n, field=field) for n in numbers] or [
            inventory.anchor(field=field)
        ]
        findings.append(
            finding(
                status,
                citations + entries,
                {
                    "Exhibit": label,
                    "Report mentions": len(citations),
                    "Selected entries": len(numbers),
                    "Inventory field": field,
                },
            )
        )
    return findings


def exhibit_inventory(sources, parameters, *, report_progress, read=read_source):
    validate_selection("exhibit_inventory", sources, parameters)
    selected = {s.id: s for s in sources}
    report = selected.pop(parameters["report"])
    inventory = selected.pop(parameters["inventory"])
    issues = []
    mentions, version = _report_mentions(report, issues, read)
    report_progress(25)
    content, checksum = read(inventory)
    parsed = run_parser("exhibit_inventory", content)
    if "issue" in parsed:
        issues.append(parsed["issue"])
    field = parsed["columns"][4] if "columns" in parsed else "Bookmark / Marcador"
    wanted = set(parameters.get("rows", []))
    rows = [r for r in parsed.get("rows", []) if not wanted or r["line"] in wanted]
    numbers = {row["line"] for row in rows}
    if not rows:
        issues.append("No IPED entries checked.")
    if wanted - numbers or (
        parameters.get("reference_row") and parameters["reference_row"] not in numbers
    ):
        issues.append("A selected row is absent from this export.")
    if None in mentions or any(not _label(row.get("bookmark", "")) for row in rows):
        issues.append("Some exhibit labels need interpretation.")
    if any(row.get("issue") for row in rows):
        issues.append("Some inventory rows could not be checked.")
    items = _inventory_matches(inventory, field, mentions, rows, bool(issues))
    report_progress(45)
    files = []
    reference = None
    for index, source in enumerate(selected.values(), 1):
        entry = _file(source, read)
        files.append(entry)
        if source.id == parameters.get("reference"):
            reference = entry
        report_progress(45 + index * 45 // len(selected))

    counts = Counter()
    labels = Counter(_label(r.get("bookmark", "")) for r in rows)
    tracks = Counter(r.get("track") for r in rows)
    for row in rows:
        line = row["line"]
        paired = reference if line == parameters.get("reference_row") else None
        status, comparisons = _compare_row(row, files, paired)
        counts[status] += 1
        label = _label(row.get("bookmark", ""))
        values = {
            "IPED row": line,
            field: row.get("bookmark") or "Unclear",
            "Reported name": row.get("name") or "Unavailable",
            "Reported path": row.get("path") or "Unavailable",
            "TrackId": row.get("track") or "Unavailable",
            "Reported bytes": row.get("size") or "Unavailable",
            "Reported MD5": row.get("md5") or "Unavailable",
            "Reported SHA-1": row.get("sha1") or "Unavailable",
            "Inventory SHA-256": checksum,
            "Candidate acquisitions": len(comparisons),
        }
        if row.get("track") and tracks[row["track"]] > 1:
            values["Repeated TrackId"] = f"{tracks[row['track']]} selected entries"
        if label and labels[label] > 1:
            values["Repeated label"] = f"{labels[label]} selected entries"
        if status == "File conflict" and len({c["sha256"] for c in comparisons}) > 1:
            values["Reason"] = "Different bytes among the candidate files."
        if row.get("issue"):
            values["Reason"] = row["issue"]
        elif not label:
            values["Reason"] = "Unclear exhibit label. Review this entry separately."
        elif status == "Unchecked row":
            values["Reason"] = (
                "Choose files to compare."
                if not files
                else "No digest or matching name."
            )
        anchors = [inventory.anchor(source_row=line, field=field)] + comparisons
        items.append(finding(status, anchors, values))
    if counts["Unchecked row"]:
        issues.append("Some entries lack a usable file comparison.")
    return output(
        f"Compared {sum(map(len, mentions.values()))} report references with "
        f"{len(rows)} selected IPED entries and {len(files)} files.",
        items=items,
        metrics={
            "Selected entries": len(rows),
            "Files compared": len(files),
            "Inventory SHA-256": checksum,
            "Report SHA-256": report.item.sha256,
            "PDF reader": version or "Unavailable",
            **counts,
        },
        warnings=issues
        + [
            "Only the selected rows and native PDF text are covered. A missing label "
            "or file cannot establish deletion. Identical bytes compare two supplied "
            "files. The link to the row depends on the reviewer."
        ],
        outcome="partial" if issues else "complete",
    ) | {
        "inventory": inventory.anchor(
            sha256=checksum,
            columns=parsed.get("columns", []),
            rows=rows,
            report=report.id,
            reference=parameters.get("reference"),
            reference_row=parameters.get("reference_row"),
            selected_rows=parameters.get("rows", []),
        ),
        "files": [file for file, _ in files],
    }
