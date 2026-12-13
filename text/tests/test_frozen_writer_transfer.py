import hashlib
import json
import subprocess
import sys
from contextlib import chdir
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from django.test import SimpleTestCase

from scripts import evaluate_frozen_writer_transfer as transfer
from scripts import prepare_persuasion_writer_transfer as persuasion
from scripts import prepare_wiki_writer_transfer as wiki
from scripts.evaluate_writer_recovery import Search


def manifest(label, count):
    return {
        "version": label,
        "population": "Generated messages for testing",
        "language": "English",
        "provenance": "synthetic",
        "documents": [
            {
                "id": f"{label}-{i}",
                "author": f"{label}-writer-{i}",
                "conversation": f"{label}-chat-{i}",
                "recipient": f"{label}-reader-{i}",
                "topic": "synthetic",
                "genre": "chat",
                "text": f"{label} word {i}",
            }
            for i in range(count)
        ],
    }


class FrozenWriterTransferTests(SimpleTestCase):
    def test_preparation_commands_start_before_django_setup(self):
        for module in (wiki, persuasion):
            with self.subTest(command=module.__name__):
                result = subprocess.run(
                    [sys.executable, "-m", module.__name__, "--help"],
                    cwd=Path(__file__).resolve().parents[2],
                    env={},
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("--output-dir", result.stdout)

    def test_preparation_rejects_indirect_inputs_before_reading_or_writing(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        study = root / "study"
        study.mkdir()
        (root / "outside.json").write_text("{}")
        sibling = root / "study-copy"
        sibling.mkdir()
        (sibling / "source.json").write_text("{}")
        (study / "archive.zip").touch()
        (study / "source.json").symlink_to(root / "outside.json")
        (study / "linked").symlink_to(root, target_is_directory=True)
        (study / "valid.json").write_text("{}")
        with (
            chdir(study),
            patch("text.analysis.pair_training.load_json", return_value={}) as load,
        ):
            for archive, source, argument in (
                ("archive.zip", "../outside.json", "--source"),
                ("archive.zip", "../study-copy/source.json", "--source"),
                ("archive.zip", "linked/outside.json", "--source"),
                ("archive.zip", "source.json", "--source"),
                ("archive.zip", ".", "--source"),
                ("missing.zip", "valid.json", "archive"),
            ):
                args = ["prepare", archive, "--source", source, "--output-dir", "out"]
                with (
                    self.subTest(archive=archive, source=source),
                    patch("sys.argv", args),
                    patch("sys.stderr", StringIO()) as errors,
                ):
                    with self.assertRaises(SystemExit) as exit_status:
                        wiki.main()
                    self.assertEqual(exit_status.exception.code, 2)
                    self.assertIn(f"argument {argument}", errors.getvalue())
            load.assert_not_called()
            self.assertFalse(Path("out").exists())

    def test_preparation_checks_both_digests_before_writing_numbered_rosters(self):
        source = manifest("source", 1)
        roster = manifest("café", 1)
        root = Path(self.enterContext(TemporaryDirectory()))
        study = root / "study"
        study.mkdir()
        path = study / "source.json"
        path.write_text(json.dumps(source))
        archive = root / "data.zip"
        with ZipFile(archive, "w") as data:
            data.writestr("study.json", "{}")
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        model = {"source_sha256": transfer._digest(source)}
        for module, builder, prefix in (
            (wiki, "rosters", "cga-wiki"),
            (persuasion, "prepare", "persuasion-transfer"),
        ):
            destination = root / prefix
            args = [
                "prepare",
                str(archive),
                "--source",
                path.name,
                "--output-dir",
                str(destination),
            ]
            with (
                self.subTest(prefix=prefix),
                chdir(study),
                patch("sys.argv", args),
                patch("sys.stderr", StringIO()),
                patch("sys.stdout", StringIO()),
                patch.object(module, builder, return_value=[roster]) as prepare,
            ):
                with self.assertRaises(SystemExit):
                    module.main()
                with patch.object(transfer, "frozen_model", return_value=model):
                    with self.assertRaises(SystemExit):
                        module.main()
                    prepare.assert_not_called()
                    self.assertFalse(destination.exists())
                    with patch.object(module, "ARCHIVE_SHA256", digest):
                        module.main()
                self.assertEqual(prepare.call_args.args[1], source["documents"])
                output = destination / f"{prefix}-1.json"
                self.assertEqual(
                    output.read_text(), json.dumps(roster, ensure_ascii=False) + "\n"
                )

    def test_model_is_exact_and_modified_cutoff_is_rejected(self):
        frozen = transfer.frozen_model()
        self.assertEqual(frozen["cutoff"], 3.1452554792101637)
        self.assertEqual(len(frozen["features"]), len(frozen["model"]["coef"]))
        self.assertEqual(frozen["variant"], "raw_and_style")
        with TemporaryDirectory() as directory:
            path = Path(directory, "changed.json")
            path.write_text(json.dumps(frozen | {"cutoff": 3.145255}))
            with patch.object(transfer, "MODEL_FILE", path):
                with self.assertRaisesRegex(ValueError, "parameters or provenance"):
                    transfer.frozen_model()
        with self.assertRaisesRegex(ValueError, "original PhotoBook"):
            transfer.evaluate(manifest("source", 1), [])

    def test_synthetic_roster_is_suppressed_and_overlap_fails_before_scoring(self):
        source = manifest("source", 1)
        source["archive_sha256"] = "example-archive"
        target = manifest("external", 12)
        frozen = transfer.frozen_model() | {"source_sha256": transfer._digest(source)}
        with (
            patch.object(transfer, "frozen_model", return_value=frozen),
            patch.object(transfer, "_observations", side_effect=AssertionError),
        ):
            result = transfer.evaluate(source, [target])
            self.assertNotIn("pooled", result)
            self.assertNotIn("all_sizes", result["targets"][0])
            with self.assertRaisesRegex(ValueError, "source archive"):
                transfer.evaluate(
                    source, [target | {"archive_sha256": "example-archive"}]
                )
            target["documents"][0]["text"] = source["documents"][0]["text"]
            with self.assertRaisesRegex(ValueError, "copy-linked"):
                transfer.evaluate(source, [target])

    def test_inference_only_paired_transitions_and_incomplete_feature_coverage(self):
        source = manifest("source", 1)
        target = manifest("external", 12)
        target["provenance"] = "attributed"
        frozen = transfer.frozen_model() | {"source_sha256": transfer._digest(source)}
        high = [500, 0, 0, 0, 0, 0, 0, 0]
        low = [0] * 8
        trials = [
            Search("a", 2, True, "a", {"a": high, "b": low}, True),
            Search("a", 4, True, "b", {"a": high, "b": low}, True),
            Search("a", 8, True, "a", {"a": high, "b": high}, True),
            Search("a", 2, False, None, {"b": high, "c": low}, True),
            Search("a", 4, False, "b", {}, True),
            Search("a", 8, False, None, {}, False),
        ]
        with (
            patch.object(transfer, "frozen_model", return_value=frozen),
            patch.object(transfer, "_observations", return_value=trials),
            patch("scripts.evaluate_writer_recovery._fit", side_effect=AssertionError),
            patch(
                "scripts.evaluate_writer_recovery._choose", side_effect=AssertionError
            ),
        ):
            result = transfer.evaluate(source, [target])
        all_sizes = result["pooled"]["all_sizes"]
        self.assertEqual(
            all_sizes["correct_leads"], {"retained": 1, "gained": 1, "lost": 1}
        )
        self.assertEqual(all_sizes["absent_false_v4_selected"], [1, 1])
        self.assertEqual(all_sizes["transitions"]["absent_abstain_to_false"], 1)
        self.assertEqual(all_sizes["transitions"]["absent_false_to_abstain"], 1)
        self.assertEqual(all_sizes["transitions"]["absent_attempted"], 3)
        self.assertEqual(all_sizes["transitions"]["absent_rankable"], 2)
        self.assertEqual(all_sizes["frozen_scorable"], {"present": 3, "absent": 1})
        self.assertEqual(
            result["pooled"]["by_size"]["8"]["absent_false_v4_selected"], [0, 0]
        )
