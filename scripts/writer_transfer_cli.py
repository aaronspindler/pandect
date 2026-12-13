"""Validate pinned study inputs before writing the selected writer rosters."""

import argparse
import hashlib
import json
import os
from pathlib import Path
from zipfile import ZipFile


def _study_file(parser, argument, path):
    if not path.is_file(follow_symlinks=False):
        parser.error(
            f"argument {argument} needs a regular file. File symlinks are unsupported."
        )
    # An absolute argument explicitly selects its directory. Include the
    # separator so a sibling with the same name prefix cannot match.
    root = os.path.realpath(path.parent) if path.is_absolute() else os.getcwd()
    resolved = os.path.realpath(path)
    if resolved.startswith(os.path.join(root, "")):
        return Path(resolved)
    parser.error(
        f"argument {argument} needs an absolute path outside the working directory."
    )


def write_rosters(prepare, *, description, archive_sha256, archive_label, prefix):
    import django

    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("archive", type=Path)
    parser.add_argument(
        "--source", type=Path, required=True, help="Original PhotoBook manifest."
    )
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    archive_path = _study_file(parser, "archive", args.archive)
    source_path = _study_file(parser, "--source", args.source)

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.tests.settings")
    django.setup()
    from scripts.evaluate_frozen_writer_transfer import frozen_model
    from scripts.evaluate_writer_recovery import _digest
    from text.analysis.pair_training import load_json

    source = load_json(source_path, 32 * 1024 * 1024)
    if _digest(source) != frozen_model()["source_sha256"]:
        parser.error("Supply the original PhotoBook source for the copy audit.")
    with archive_path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != archive_sha256:
            parser.error(f"Supply the documented {archive_label}.")
        with ZipFile(stream) as archive:
            args.output_dir.mkdir(parents=True, exist_ok=True)
            for i, result in enumerate(prepare(archive, source["documents"]), 1):
                path = args.output_dir / f"{prefix}-{i}.json"
                path.write_text(
                    json.dumps(result, ensure_ascii=False) + "\n", encoding="utf-8"
                )
                print(path)
