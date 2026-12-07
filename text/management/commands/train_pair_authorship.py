"""Train and evaluate the local pairwise verifier on an explicitly labeled corpus."""

import json
import os
import tempfile
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from text.analysis.pair_methods import LocalStyleEmbedding
from text.analysis.pair_training import (
    DEFAULT_MAX_FALSE_MATCH_RATE,
    InsufficientCorpus,
    load_json,
    train_verifier,
)


class Command(BaseCommand):
    help = (
        "Fit a local pair verification artifact and report author-held-out evaluation."
    )
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument(
            "corpus", help="JSON corpus with verified author and context labels."
        )
        parser.add_argument(
            "output", help="Private JSON artifact destination (new file)."
        )
        parser.add_argument("--seed", type=int, default=1729)
        parser.add_argument("--max-pairs", type=int, default=200)
        parser.add_argument("--bundle-size", type=int, choices=(1, 2, 4, 8), default=1)
        parser.add_argument(
            "--max-false-match-rate", type=float, default=DEFAULT_MAX_FALSE_MATCH_RATE
        )
        parser.add_argument("--embedding-directory")
        parser.add_argument("--embedding-revision")

    def handle(self, *args, **options):
        if bool(options["embedding_directory"]) != bool(options["embedding_revision"]):
            raise CommandError(
                "Supply both the local embedding directory and its revision."
            )
        output = Path(options["output"])
        if output.exists():
            raise CommandError("Choose a new artifact destination.")
        try:
            corpus = load_json(options["corpus"], 32 * 1024 * 1024)
            embedding = None
            if options["embedding_directory"]:
                embedding = LocalStyleEmbedding(
                    options["embedding_directory"], options["embedding_revision"]
                )
            artifact = train_verifier(
                corpus,
                seed=options["seed"],
                max_pairs=options["max_pairs"],
                embedding=embedding,
                max_false_match_rate=options["max_false_match_rate"],
                bundle_size=options["bundle_size"],
            )
            # Keep the model private and make it visible only after the complete
            # artifact has been written. An existing file must survive any retry.
            with tempfile.NamedTemporaryFile(mode="w", dir=output.parent) as temporary:
                json.dump(artifact, temporary, allow_nan=False, separators=(",", ":"))
                temporary.flush()
                os.link(temporary.name, output)
        except InsufficientCorpus as exc:
            self.stdout.write(
                json.dumps(
                    {
                        "corpus": {
                            k: corpus[k]
                            for k in ("population", "version", "language", "provenance")
                        },
                        "status": "insufficient_evidence",
                        "artifact_created": False,
                        "validated": False,
                        "reason": str(exc),
                        "evaluation": exc.evaluation,
                    },
                    indent=2,
                    allow_nan=False,
                )
            )
            return
        except (OSError, TypeError, ValueError, RecursionError, ImportError) as exc:
            raise CommandError(f"Pair verifier training failed: {exc}") from exc
        self.stdout.write(
            json.dumps(
                {
                    "corpus": artifact["corpus"],
                    "validated": artifact["model"]["validated"],
                    "reason": artifact["model"]["reason"],
                    "evaluation": artifact["evaluation"],
                },
                indent=2,
                allow_nan=False,
            )
        )
