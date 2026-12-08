from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from scripts import writer_dataset_rosters as study
from text.analysis.pair_linguistics import prepare_document


def roster(
    name, text, *, author=None, recipient=None, conversation=None, exclusions=()
):
    row = SimpleNamespace(
        document=prepare_document(name, text, exclusions=exclusions),
        author=author or name,
        recipient=recipient or name + "-recipient",
        conversation=conversation or name + "-thread",
    )
    return SimpleNamespace(name=name, rows=[row])


class DatasetRosterTests(SimpleTestCase):
    def test_wrong_manifests_fail_before_any_observations(self):
        with patch.object(study, "load_json", return_value={"version": "changed"}):
            with self.assertRaisesRegex(ValueError, "documented photobook"):
                study.load_rosters(".", "nus.json")

    def test_global_audit_checks_authored_text_threads_and_recorded_participants(self):
        first = roster("first", "black mountains")
        for other, reason in (
            (roster("second", "red ships", author="first"), "authors"),
            (
                roster("second", "red ships", conversation="first-thread"),
                "conversations",
            ),
            (roster("second", "red ships", recipient="first"), "participants"),
            (roster("second", "BLACK MOUNTAINS!"), "copy-linked passages"),
        ):
            with (
                self.subTest(reason=reason),
                self.assertRaisesRegex(ValueError, reason),
            ):
                study._audit({"one": [first], "two": [other]})
        # An unscored dialogue partner can occur twice within one source
        # corpus. The two authored references and conversations remain disjoint.
        study._audit({"one": [first, roster("other", "red ships", recipient="first")]})

    def test_copy_check_includes_text_hidden_by_corpus_only_annotations(self):
        first = roster(
            "one",
            "black mountains",
            exclusions=[{"start": 0, "end": 5, "reason": "Benchmark topic"}],
        )
        second = roster("two", "BLACK MOUNTAINS!")
        self.assertEqual(
            study.copy_groups([first.rows[0].document, second.rows[0].document]), [0, 1]
        )
        with self.assertRaisesRegex(ValueError, "copy-linked passages"):
            study._audit({"dataset": [first, second]})
