"""Generated, reduced Assemblyline v4 full submission responses. No scanned files."""

from hashlib import sha256

ORIGINAL = b"Synthetic supply list\n3 sets of hinges\n"
ROOT = sha256(ORIGINAL).hexdigest()
CHILD = sha256(b"Synthetic enclosure").hexdigest()
EXTRA = sha256(b"Synthetic preview").hexdigest()
OPEN = f"{ROOT}.Envelope.v2_1.c0"
FIRST = f"{CHILD}.Print.v3_0.c0"
SECOND = f"{CHILD}.Ledger.v1_2.c0"


def service(digest, name, version, title):
    return {
        "sha256": digest,
        "created": "2026-08-03T17:23:28Z",
        "partial": False,
        "drop_file": False,
        "response": {
            "service_name": name,
            "service_version": version,
            "extracted": [],
            "supplementary": [],
        },
        "result": {"sections": [{"title_text": title}]},
    }


def submission():
    parent = service(ROOT, "Envelope", "2.1", "One enclosed document")
    parent["response"]["extracted"] = [{"name": "enclosure.txt", "sha256": CHILD}]
    parent["response"]["supplementary"] = [{"name": "viewer.txt", "sha256": EXTRA}]
    child_node = {"sha256": CHILD, "children": {}, "truncated": False}
    return {
        "api_server_version": "4.6.0.stable1",
        "api_status_code": 200,
        "api_error_message": "",
        "api_response": {
            "sid": "synthetic-pier-702",
            "state": "completed",
            "times": {
                "submitted": "2026-08-03T17:23:07Z",
                "completed": "2026-08-03T17:24:01Z",
            },
            "files": [{"name": "supplies.txt", "sha256": ROOT, "size": len(ORIGINAL)}],
            "params": {
                "services": {
                    "selected": ["Envelope", "Print", "Ledger"],
                    "excluded": ["Optical"],
                }
            },
            "results": {
                OPEN: parent,
                FIRST: service(CHILD, "Print", "3.0", "Signature reported"),
                SECOND: service(CHILD, "Ledger", "1.2", "No signature reported"),
            },
            "error_count": 0,
            "errors": {},
            "file_count": 2,
            "file_tree": {
                ROOT: {
                    "sha256": ROOT,
                    "children": {CHILD: child_node},
                    "truncated": False,
                }
            },
            "file_infos": {digest: {"sha256": digest} for digest in (ROOT, CHILD)},
            "missing_file_keys": [],
            "missing_result_keys": [],
            "missing_error_keys": [],
        },
    }
