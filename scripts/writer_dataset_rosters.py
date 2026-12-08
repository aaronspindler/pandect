"""Fixed input rosters for the four-dataset writer-search study."""

from dataclasses import dataclass
from pathlib import Path

from scripts.evaluate_writer_recovery import _digest, _read
from text.analysis.pair_corpus import partition, source_groups
from text.analysis.pair_linguistics import copy_groups, prepare_document
from text.analysis.pair_training import load_json

# Canonical digest of the ordered manifest digests from the archived benchmarks.
MANIFEST_SETS = {
    "photobook": "7bc2c761c6d498dc14563898db74c503f1e68fbb81a72b9f250a0f3c00d3a82a",
    "wiki": "bf6e3d9a68a1caf6528513933369778d10cadf0a433ae76206c3696aacdce115",
    "persuasion": "1d33b7cb13f10c94faee4a4d588d4b799816e063b4c571d7b5e052d069797eb7",
    "nus": "c6e995d475fef31d9277dfe05eddc422da475c8a9540dd6884ddea1e4060f51b",
}
# Freeze membership of the earlier seed-1729 splits of the two original corpora.
SPLIT_MEMBERSHIP = {
    "photobook": "26c689642a10bac61b3bf24d179ac00c09ea52b46c14d93e49bb954584e85cbb",
    "nus": "3785678b76acb8824f026200ce69cc4119b0311312aa439ee943df624e1d328f",
}


@dataclass
class Roster:
    name: str
    roles: tuple[str, ...]
    rows: list
    groups: dict
    manifest_sha256: str
    archive_sha256: str
    version: str

    def metadata(self):
        return {
            "name": self.name,
            "roles": list(self.roles),
            "manifest_sha256": self.manifest_sha256,
            "archive_sha256": self.archive_sha256,
            "version": self.version,
            "writers": len({r.author for r in self.rows}),
            "conversations": len({r.conversation for r in self.rows}),
            "documents": len(self.rows),
        }


def _audit(datasets):
    # Each unique roster contributes once. Wiki and Persuasion rosters have a
    # source role and also serve as test rosters only in their own held-out fold.
    seen_writers, seen_ids, seen_threads, seen_people = set(), set(), set(), set()
    docs, owners = [], []
    for rosters in datasets.values():
        people = set()
        for roster in rosters:
            rows = roster.rows
            for seen, current, label in (
                (seen_writers, {r.author for r in rows}, "authors"),
                (seen_ids, {r.document.id for r in rows}, "document IDs"),
                (seen_threads, {r.conversation for r in rows}, "conversations"),
            ):
                if not current.isdisjoint(seen):
                    raise ValueError(f"Rosters overlap {label}.")
                seen.update(current)
            people.update(r.author for r in rows)
            people.update(r.recipient for r in rows)
            docs.extend(r.document for r in rows)
            owners.extend([roster.name] * len(rows))
        if not people.isdisjoint(seen_people):
            raise ValueError("Datasets overlap recorded participants.")
        seen_people.update(people)

    # The corpus can specify additional benchmark-only exclusion spans. Check
    # both their retained text and the originals read by the case search.
    for documents in (docs, [prepare_document(d.id, d.text) for d in docs]):
        groups = copy_groups(documents)
        if any(owners[i] != owners[g] for i, g in enumerate(groups)):
            raise ValueError("Rosters overlap copy-linked passages.")


def load_rosters(directory, nus_manifest):
    """Load exact cohort versions and audit all boundaries before measuring."""
    directory = Path(directory)
    files = {
        "photobook": [directory / "photobook.json"]
        + [directory / f"photobook-confirmation-{i}.json" for i in range(1, 6)],
        "wiki": [directory / f"cga-wiki-{i}.json" for i in range(1, 6)],
        "persuasion": [
            directory / f"persuasion-transfer-{i}.json" for i in range(1, 3)
        ],
        "nus": [Path(nus_manifest)],
    }
    result = {}
    for dataset, paths in files.items():
        manifests = [load_json(path, 32 * 1024 * 1024) for path in paths]
        digests = [_digest(m) for m in manifests]
        if _digest(digests) != MANIFEST_SETS[dataset]:
            raise ValueError(f"Supply the documented {dataset} manifest set.")
        rosters = []
        for number, (manifest, digest) in enumerate(
            zip(manifests, digests, strict=True), 1
        ):
            meta, examples = _read(manifest)
            if dataset in SPLIT_MEMBERSHIP and number == 1:
                splits, groups = partition(examples, 1729)
                ids = {
                    split: sorted(r.document.id for r in rows)
                    for split, rows in splits.items()
                }
                if _digest(ids) != SPLIT_MEMBERSHIP[dataset]:
                    raise ValueError(f"The documented {dataset} partition changed.")
                for split, rows in splits.items():
                    role = "fit" if split == "training" else split
                    rosters.append(
                        Roster(
                            f"{dataset}-{role}",
                            (role,),
                            rows,
                            groups,
                            digest,
                            manifest["archive_sha256"],
                            meta["version"],
                        )
                    )
            else:
                roles = ("test",)
                if dataset in ("wiki", "persuasion"):
                    roles = ("fit" if number % 2 else "calibration", "test")
                rosters.append(
                    Roster(
                        meta["version"],
                        roles,
                        examples,
                        source_groups(examples),
                        digest,
                        manifest["archive_sha256"],
                        meta["version"],
                    )
                )
        result[dataset] = rosters
    _audit(result)
    return result
