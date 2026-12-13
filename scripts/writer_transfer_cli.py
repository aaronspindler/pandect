"""Validate pinned study inputs before writing the selected writer rosters."""

import argparse
import hashlib
import json
import os
from pathlib import Path
from zipfile import ZipFile


def write_rosters(prepare, *, description, archive_sha256, archive_label, prefix):
    import django

    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--source", required=True, help="Original PhotoBook manifest.")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.tests.settings")
    django.setup()
    from scripts.evaluate_frozen_writer_transfer import frozen_model
    from scripts.evaluate_writer_recovery import _digest
    from text.analysis.pair_training import load_json

    source = load_json(args.source, 32 * 1024 * 1024)
    if _digest(source) != frozen_model()["source_sha256"]:
        parser.error("Supply the original PhotoBook source for the copy audit.")
    with args.archive.open("rb") as stream:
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
