"""Read a supplied Assemblyline v4 full submission without interpreting bodies."""

import json
import math
import re

from core.parser_contract import ParserFailure

MAX_REPORT = 1024 * 1024
MAX_NODES = 12_000
MAX_DEPTH = 24
DIGEST = re.compile(r"[a-f0-9]{64}")
SERVICE_KEYS = {
    "results": re.compile(r"([a-f0-9]{64})\.([^.]+)\.v([^.]+)\.c[^.]+(?:\.e)?"),
    "errors": re.compile(r"([a-f0-9]{64})\.([^.]+)\.v([^.]+)\.c[^.]+\.e[0-9]+"),
}


def _unique(pairs):
    data = dict(pairs)
    if len(pairs) != len(data):
        raise ParserFailure("ambiguous_report")
    return data


def _document(content):
    if len(content) > MAX_REPORT:
        raise ParserFailure("input_limit")
    try:
        data = json.loads(content.decode("utf-8-sig"), object_pairs_hook=_unique)
    except ValueError, RecursionError:
        raise ParserFailure("malformed_input") from None
    # Count ignored fields too and reject non-finite numbers.
    stack = [(data, 1)]
    count = 0
    while stack:
        item, depth = stack.pop()
        count += 1
        if count > MAX_NODES or depth > MAX_DEPTH:
            raise ParserFailure("report_limit")
        if isinstance(item, (dict, list)):
            values = item.values() if isinstance(item, dict) else item
            if len(values) + count + len(stack) > MAX_NODES:
                raise ParserFailure("report_limit")
            stack.extend((value, depth + 1) for value in values)
        elif isinstance(item, float) and not math.isfinite(item):
            raise ParserFailure("malformed_input")
    return _object(data)


def _object(value):
    if not isinstance(value, dict):
        raise ParserFailure("unsupported_report")
    return value


def _items(value):
    if not isinstance(value, list):
        raise ParserFailure("unsupported_report")
    if len(value) > 100:
        raise ParserFailure("report_limit")
    return value


def _label(value):
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        return None
    if len(value) > 512:
        raise ParserFailure("report_limit")
    if "\x00" in value or any("\ud800" <= ch <= "\udfff" for ch in value):
        raise ParserFailure("malformed_input")
    return value


def _digest(value):
    return value if isinstance(value, str) and DIGEST.fullmatch(value) else None


def _tree(data, root, gaps):
    """Keep the reported tree separate from each service's output claims."""
    files = {}
    edges = {}
    info = _object(data.get("file_infos", {}))

    def visit(nodes, path, ancestors):
        for key, entry in _object(nodes).items():
            if not _digest(key) or _object(entry).get("sha256") != key:
                gaps.append(f"Unresolved file in {path}")
                continue
            here = f"{path}/{key}"
            if key in ancestors:
                gaps.append(f"Cycle at {here}")
                continue
            if key in files:
                gaps.append(f"Repeated file at {here}")
                continue
            metadata = _object(info.get(key, {}))
            if "sha256" not in metadata:
                gaps.append(f"Missing metadata at /api_response/file_infos/{key}")
            elif metadata["sha256"] != key:
                gaps.append(
                    f"Conflicting metadata at /api_response/file_infos/{key} for {here}"
                )
                continue
            if len(files) >= 100:
                raise ParserFailure("report_limit")
            number = len(files) + 1
            if ancestors:
                edges[ancestors[-1], key] = number
            files[key] = {
                "digest": key,
                "path": here,
                "services": [],
                "number": number,
                "parent": files[ancestors[-1]]["number"] if ancestors else None,
            }
            if entry.get("truncated") is not False:
                gaps.append(f"Truncated or unconfirmed branch at {here}")
            if "children" not in entry:
                gaps.append(f"Children missing at {here}")
            visit(entry.get("children", {}), f"{here}/children", (*ancestors, key))

    visit(data.get("file_tree", {}), "/api_response/file_tree", ())
    if root not in files:
        gaps.append("No file tree for the submitted root")
    if data.get("file_count") != len(files):
        gaps.append("File count missing or different from the visible tree")
    return files, edges


def _outputs(response, digest, edges, path, gaps):
    outputs = []
    for field in ("extracted", "supplementary"):
        seen = set()
        if field not in response:
            gaps.append(f"Missing {field} list at {path}")
        for index, entry in enumerate(_items(response.get(field, []))):
            pointer = f"response/{field}/{index}"
            child = _digest(_object(entry).get("sha256"))
            if not child or (field == "extracted" and (digest, child) not in edges):
                gaps.append(f"Unresolved file at {path}/{pointer}")
            if child:
                if child in seen:
                    gaps.append(f"Repeated output at {path}/{pointer}")
                seen.add(child)
            outputs.append(
                {
                    "kind": field.capitalize(),
                    "name": _label(entry.get("name")),
                    "digest": child,
                    "number": edges.get((digest, child))
                    if field == "extracted"
                    else None,
                    "path": pointer,
                }
            )
    return outputs


def _observations(data, files, edges, gaps):
    observations = []
    for field in ("results", "errors"):
        records = _object(data.get(field, {}))
        if len(records) > 100:
            raise ParserFailure("report_limit")
        if not records:
            if field == "results":
                gaps.append("No service results supplied")
            elif "errors" not in data:
                gaps.append("No error inventory supplied")
        for key, record in records.items():
            if not _label(key):
                raise ParserFailure("unsupported_report")
            path = f"/api_response/{field}/" + key.replace("~", "~0").replace("/", "~1")
            digest = _digest(_object(record).get("sha256"))
            response = _object(record.get("response", {}))
            name = _label(response.get("service_name"))
            version = _label(response.get("service_version"))
            # The full response is keyed by file, service, version and cache key.
            # A key alone never supplies a missing service name or version.
            parts = SERVICE_KEYS[field].fullmatch(key)
            if (
                not digest
                or not parts
                or parts[1] != digest
                or (name and parts[2] != name.replace(".", "_"))
                or (version and parts[3] != version.replace(".", "_"))
            ):
                gaps.append(f"Conflicting or missing identity at {path}")
                continue
            if not name:
                gaps.append(f"Service name missing at {path}")
            if not version:
                gaps.append(f"Service version missing at {path}")
            if digest not in files:
                gaps.append(f"Unresolved service input at {path}")
            row = {
                "path": path,
                "digest": digest,
                "number": files.get(digest, {}).get("number"),
                "name": name,
                "version": version,
                "created": _label(record.get("created")),
            }
            observations.append(row)
            if field == "errors":
                row["error"] = _label(record.get("type")) or "Unspecified error"
                row["status"] = _label(response.get("status"))
                gaps.append(f"Service error at {path}")
                continue
            if digest in files and name:
                files[digest]["services"].append(name)
            result = _object(record.get("result", {}))
            row["partial"] = record.get("partial") is not False
            row["stopped"] = record.get("drop_file") is True
            if row["partial"] or row["stopped"] or "sections" not in result:
                gaps.append(f"Partial, stopped or incomplete service result at {path}")
            row["titles"] = [
                _label(_object(section).get("title_text"))
                for section in _items(result.get("sections", []))
            ]
            row["outputs"] = _outputs(response, digest, edges, path, gaps)
            if key.endswith(".e") and (
                row["titles"]
                or row["outputs"]
                or record.get("partial")
                or result.get("score")
            ):
                gaps.append(f"Content conflicts with empty result key at {path}")
    return observations


def parse(operation, content, options):
    envelope = _document(content)
    version = _label(envelope.get("api_server_version"))
    if (
        not version
        or not re.fullmatch(r"v?4\.\d+\.\d+\.(?:stable|dev)?\d+", version)
        or envelope.get("api_status_code") != 200
        or envelope.get("api_error_message") != ""
    ):
        raise ParserFailure("unsupported_report")
    data = _object(envelope.get("api_response"))
    if not any(field in data for field in ("results", "errors", "file_tree")):
        raise ParserFailure("unsupported_report")
    times = _object(data.get("times", {}))
    summary = {
        "version": version,
        "sid": _label(data.get("sid")),
        "state": _label(data.get("state")),
        "submitted": _label(times.get("submitted")),
        "completed": _label(times.get("completed")),
    }
    submitted = _items(data.get("files", []))
    if len(submitted) != 1:
        return summary
    root = _digest(_object(submitted[0]).get("sha256"))
    tree = _object(data.get("file_tree", {}))
    if not root or (
        tree and (set(tree) != {root} or _object(tree[root]).get("sha256") != root)
    ):
        return summary
    metadata = _object(_object(data.get("file_infos", {})).get(root, {}))
    if "sha256" in metadata and metadata["sha256"] != root:
        return summary

    gaps = []
    if summary["state"] != "completed" or not summary["completed"]:
        gaps.append("Submission incomplete or completion time missing")
    if not summary["sid"] or not summary["submitted"]:
        gaps.append("Submission ID or start time missing")
    for field in ("missing_file_keys", "missing_error_keys", "missing_result_keys"):
        if field not in data:
            gaps.append(f"Missing inventory at /api_response/{field}")
        elif keys := _items(data[field]):
            gaps.append(f"{len(keys)} unresolved at /api_response/{field}")
    services = _object(_object(data.get("params", {})).get("services", {}))
    for field in ("selected", "excluded"):
        if field not in services:
            gaps.append(
                f"Service selection missing at /api_response/params/services/{field}"
            )
        summary[field] = [_label(item) for item in _items(services.get(field, []))]
    files, edges = _tree(data, root, gaps)
    observations = _observations(data, files, edges, gaps)
    for item in files.values():
        if not item["services"]:
            gaps.append(f"No named service result for file {item['number']}")
    if data.get("error_count") != len(data.get("errors", {})):
        gaps.append("Error count missing or different from the visible errors")
    details = sum(
        len(row.get("titles", [])) + len(row.get("outputs", [])) for row in observations
    )
    if len(gaps) > 250 or details > 500:
        raise ParserFailure("report_limit")
    size = submitted[0].get("size")
    return summary | {
        "root": root,
        "reported_size": size if type(size) is int and 0 <= size < 2**63 else None,
        "files": list(files.values()),
        "observations": observations,
        "results": sum("error" not in row for row in observations),
        "errors": sum("error" in row for row in observations),
        "gaps": gaps,
    }
