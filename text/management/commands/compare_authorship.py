"""Compare local writing manifests with the same methods as case analysis."""

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from text.analysis.pair_comparison import compare_documents
from text.analysis.pair_linguistics import prepare_document
from text.analysis.pair_methods import (
    MAX_BUNDLE_DOCS,
    MAX_DOCUMENT_CHARS,
    LocalStyleEmbedding,
)
from text.analysis.pair_report import human_report
from text.analysis.pair_training import load_artifact


def example_manifest():
    return {
        "left": [
            {
                "id": "inspection-note",
                "text": (
                    "> Your note says everything is fine.\n"
                    "I can't sign the form today. The blue copy is missing, and "
                    "I can't find the photograph of the gate. Please leave the "
                    "folder on the desk so we can check both records in the morning."
                ),
            }
        ],
        "right": [
            {
                "id": "dispatch-note",
                "text": (
                    "I cannot release the keys today. I cannot see the second "
                    "signature in "
                    "the register, and the evening driver is already "
                    "outside. Please ask the "
                    "clerk to check the receipt before we close the office."
                ),
            }
        ],
    }


def read_bundle(rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_BUNDLE_DOCS:
        raise ValueError("Supply a nonempty document list for each side.")
    docs = []
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) - {"id", "text", "exclusions"}
            or not isinstance(row.get("text"), str)
            or len(row["text"]) > MAX_DOCUMENT_CHARS
        ):
            raise ValueError(
                "Supply each document's id, bounded text, and optional exclusions."
            )
        docs.append(
            prepare_document(
                row["id"], row["text"], exclusions=row.get("exclusions", ())
            )
        )
    return docs


class Command(BaseCommand):
    help = "Compare two documents or bundles locally, preserving original positions."
    requires_system_checks = []

    def add_arguments(self, parser):
        inputs = parser.add_mutually_exclusive_group(required=True)
        inputs.add_argument(
            "--manifest",
            type=Path,
            help="JSON containing left and right document lists",
        )
        inputs.add_argument(
            "--example", action="store_true", help="Use the built-in synthetic example"
        )
        parser.add_argument("--format", choices=("text", "json"), default="text")
        parser.add_argument(
            "--model", help="Local JSON artifact from train_pair_authorship"
        )
        parser.add_argument("--population")
        parser.add_argument("--language")
        parser.add_argument("--genres", nargs=2, metavar=("LEFT", "RIGHT"))
        parser.add_argument("--base-rate", type=float)
        parser.add_argument(
            "--independent-sources",
            action="store_true",
            help="Confirm independent documents from separate conversations",
        )
        parser.add_argument(
            "--homogeneous-bundles",
            action="store_true",
            help="Confirm that documents within each bundle share a topic and genre",
        )
        parser.add_argument(
            "--reference-other-writers",
            action="store_true",
            help="Confirm the corpus contains other writers from a relevant population",
        )
        parser.add_argument(
            "--embedding-directory", help="Explicitly prepared local model snapshot"
        )
        parser.add_argument(
            "--embedding-revision", help="Full model revision of the local snapshot"
        )

    def handle(self, **options):
        try:
            if options["example"]:
                manifest = example_manifest()
            else:
                with options["manifest"].open("rb") as stream:
                    raw = stream.read(1_500_001)
                if len(raw) > 1_500_000:
                    raise ValueError("The manifest exceeds the input limit.")
                manifest = json.loads(raw)
            if not isinstance(manifest, dict) or set(manifest) != {"left", "right"}:
                raise ValueError("Supply left and right document lists.")
            directory, revision = (
                options["embedding_directory"],
                options["embedding_revision"],
            )
            if bool(directory) != bool(revision):
                raise ValueError(
                    "Supply both the local embedding directory and its revision."
                )
            report = compare_documents(
                read_bundle(manifest["left"]),
                read_bundle(manifest["right"]),
                artifact=load_artifact(options["model"]) if options["model"] else None,
                population=options["population"],
                language=options["language"],
                genres=options["genres"] or (),
                base_rate=options["base_rate"],
                independent_sources=options["independent_sources"],
                homogeneous_bundles=options["homogeneous_bundles"],
                reference_other_writers=options["reference_other_writers"],
                embedding=LocalStyleEmbedding(directory, revision)
                if directory
                else None,
            )
        except (OSError, TypeError, KeyError, ValueError, RecursionError) as error:
            raise CommandError(f"Cannot compare these inputs. {error}") from error
        return (
            json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
            if options["format"] == "json"
            else human_report(report)
        )
