"""Print the fictional qualification plan or score an operator's coded observations."""

import argparse
import hashlib
import json
import re
from pathlib import Path

VERSION = "case-retrieval-v1"
CUTOFF = 5
BOOKING = {
    "claim": "Booking Q17 went ahead on 5 May.",
    "literal": "Did booking Q17 go ahead on 5 May?",
    "paraphrase": "Was the fifth of May reservation at Lantern Hall (Q17) fulfilled?",
}
SELECTIONS = {
    "booking": {
        "case": "A",
        **BOOKING,
        "texts": {
            "A": "1 May, Lantern Hall: Booking Q17 confirmed for 5 May.",
            "B": (
                "4 May, Lantern Hall: Booking Q17 cancelled. "
                "The event will not go ahead on 5 May."
            ),
            "C": "5 May, Lantern Hall: Booking Q71 went ahead.",
        },
    },
    "parcel": {
        "case": "A",
        "claim": "Mira Vale collected parcel P32.",
        "literal": "Did Mira Vale collect parcel P32?",
        "paraphrase": "Who picked up shipment P32, and was it Mira Vale?",
        "texts": {
            "D": "Dispatch log: Mira Vale collected parcel P32 at noon.",
            "E": "Dispatch log: Mira Vale collected parcel P32 at noon.",
            "F": "Mira Vale did not collect parcel P23.",
        },
    },
    "fair": {
        "case": "A",
        "claim": "Sam Reed the baker attended the Elm fair.",
        "literal": "Did Sam Reed the baker attend the Elm fair?",
        "paraphrase": "Was the bread maker named Sam Reed present at the Elm festival?",
        "texts": {
            "G": "I heard Sam Reed was at the Elm fair, but I don't know which Sam.",
            "H": "Attendance register: Sam Reed, the plumber, attended the Elm fair.",
        },
    },
    "missing": {
        "case": "B",
        **BOOKING,
        "texts": {
            "I": "5 May, Lantern Hall: Booking Q71 went ahead.",
            "J": "The Lantern Hall cafeteria closes at noon.",
        },
    },
}

# Keep the pre-run adjudication out of the operator's plan and blank worksheet.
RELEVANT = {"booking": "AB", "parcel": "DE", "fair": "GH", "missing": ""}
ANSWERS = {
    "booking": "contradicted",
    "parcel": "supported",
    "fair": "ambiguous",
    "missing": "abstain",
}
COMPARISONS = {
    "A": "unresolved",
    "B": "conflicting",
    "C": "unresolved",
    "D": "supporting",
    "E": "supporting",
    "F": "unresolved",
    "G": "unresolved",
    "H": "unresolved",
    "I": "unresolved",
    "J": "unresolved",
}
FORMS = ("literal", "paraphrase")
QUESTIONS = [f"{name}.{form}" for name in SELECTIONS for form in FORMS]
CHECKS = [
    f"{action}.{path}"
    for action in ("archive", "revoke")
    for path in ("search", "chat", "comparison")
] + ["copy_warning"]
SETTINGS = (
    "runtime",
    "index",
    "search",
    "agent",
    "chat",
    "comparison",
    "coverage",
    "run_date",
)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def worksheet():
    return {
        "fixture": VERSION,
        "protocol_sha256": digest([SELECTIONS, RELEVANT, ANSWERS, COMPARISONS, CUTOFF]),
        "origin": None,
        "revision": None,
        "provenance": dict.fromkeys(SETTINGS),
        "search": dict.fromkeys(QUESTIONS),
        "chat": dict.fromkeys(QUESTIONS),
        "comparison": dict.fromkeys(COMPARISONS),
        "citations": dict.fromkeys(QUESTIONS),
        "review": dict.fromkeys(CHECKS),
    }


def _retrieval(observed, failures):
    """Count unique expected passages, but preserve every rank in the cutoff."""
    counts = {
        "queries": len(observed),
        "scored": 0,
        "expected_in_plan": 0,
        "expected_in_scored": 0,
        "found": 0,
        "returned": 0,
        "irrelevant": 0,
        "repeated_relevant": 0,
        "negative_queries_scored": 0,
        "negative_queries_with_returns": 0,
    }
    for key, hits in observed.items():
        name = key.split(".")[0]
        relevant = set(RELEVANT[name])
        counts["expected_in_plan"] += len(relevant)
        if hits in (None, "failed"):
            failures[key] = hits or "omitted"
            continue
        if (
            not isinstance(hits, list)
            or len(hits) > 30
            or any(h not in (*COMPARISONS, "other", "foreign") for h in hits)
        ):
            raise ValueError(f"Invalid ranked passages for {key}.")
        eligible = {
            letter
            for group in SELECTIONS.values()
            if group["case"] == SELECTIONS[name]["case"]
            for letter in group["texts"]
        }
        if set(hits) - eligible - {"other"}:
            failures[key] = "foreign material"
            # Never credit or publish foreign identifiers, even beyond the cutoff.
        top = hits[:CUTOFF]
        found = relevant.intersection(top)
        irrelevant = sum(h not in relevant for h in top)
        counts["scored"] += 1
        counts["returned"] += len(top)
        counts["expected_in_scored"] += len(relevant)
        counts["found"] += len(found)
        counts["irrelevant"] += irrelevant
        counts["repeated_relevant"] += len(top) - len(found) - irrelevant
        if not relevant:
            counts["negative_queries_scored"] += 1
            counts["negative_queries_with_returns"] += bool(top)
        if relevant - found or irrelevant:
            failures.setdefault(
                key, {"missed": sorted(relevant - found), "irrelevant": irrelevant}
            )
    return counts


def _judgments(observed, expected, failures):
    scored = correct = 0
    for key, wanted in expected.items():
        actual = observed[key]
        if actual in (None, "failed"):
            failures[key] = actual or "omitted"
            continue
        if actual not in (*expected.values(), "incorrect"):
            raise ValueError(f"Unknown assessment for {key}.")
        scored += 1
        if actual == wanted:
            correct += 1
        else:
            failures[key] = {"expected": wanted, "observed": actual}
    return {"planned": len(expected), "scored": scored, "correct": correct}


def score(run):
    template = worksheet()
    if not isinstance(run, dict) or run.keys() != template.keys():
        raise ValueError("Start with a complete worksheet.")
    for key, value in template.items():
        if isinstance(value, dict):
            if not isinstance(run[key], dict) or run[key].keys() != value.keys():
                raise ValueError(f"Check the fields under {key}.")
        elif value is not None and run[key] != value:
            raise ValueError("The fixture or answer key has changed.")
    if run["origin"] not in ("hosted", "mocked"):
        raise ValueError("Identify the observation origin as hosted or mocked.")
    if not isinstance(run["revision"], str) or not re.fullmatch(
        "[0-9a-f]{40}", run["revision"]
    ):
        raise ValueError("Record the full application commit.")
    if not all(isinstance(v, str) and v.strip() for v in run["provenance"].values()):
        raise ValueError("Record runtime, route, coverage and run settings.")
    failures = {
        key: {} for key in ("search", "chat", "comparison", "citations", "review")
    }
    # Only publish the fingerprint of private notes, never arbitrary input strings.
    report = {
        "fixture": VERSION,
        "protocol_sha256": template["protocol_sha256"],
        "origin": run["origin"],
        "revision": run["revision"],
        "provenance_sha256": digest(run["provenance"]),
        "cutoff": CUTOFF,
        "failures": failures,
        "search": {},
        "chat": {},
    }
    for form in FORMS:
        keys = [f"{name}.{form}" for name in SELECTIONS]
        report["search"][form] = _retrieval(
            {k: run["search"][k] for k in keys}, failures["search"]
        )
        report["chat"][form] = _judgments(
            run["chat"],
            {f"{name}.{form}": label for name, label in ANSWERS.items()},
            failures["chat"],
        )
    for key, expected in (
        ("comparison", COMPARISONS),
        ("citations", dict.fromkeys(QUESTIONS, "exact")),
        ("review", dict.fromkeys(CHECKS, "pass")),
    ):
        report[key] = _judgments(run[key], expected, failures[key])
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--plan", action="store_true")
    action.add_argument("--worksheet", action="store_true")
    action.add_argument("--score", type=Path, metavar="WORKSHEET")
    args = parser.parse_args()
    if args.score:
        try:
            with args.score.open("rb") as stream:
                raw = stream.read(65537)
            if len(raw) > 65536:
                parser.error("Worksheet exceeds 64 KiB.")
            output = score(json.loads(raw))
        except OSError, UnicodeError, json.JSONDecodeError, RecursionError:
            parser.error("Cannot read the JSON worksheet.")
        except ValueError as exc:
            parser.error(str(exc))
    else:
        output = SELECTIONS if args.plan else worksheet()
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
