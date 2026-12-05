import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from config.tests.browser_artifacts import (
    artifact_directory,
    capture_browser_failure,
    capture_png,
)


class BrowserArtifactTests(TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[2] / "data/validation"
        self.root.mkdir(parents=True, exist_ok=True)

    def test_default_and_nested_override_stay_in_validation(self):
        root = self.root
        with TemporaryDirectory(dir=root) as temporary:
            with patch.dict(os.environ, {"PANDECT_BROWSER_ARTIFACTS": temporary}):
                self.assertEqual(
                    artifact_directory("unused"), Path(temporary).resolve()
                )
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(
                    artifact_directory(Path(temporary).name), Path(temporary)
                )

    def test_absolute_traversal_sibling_and_symlink_escapes_are_rejected(self):
        root = self.root
        with TemporaryDirectory(dir=root) as temporary, TemporaryDirectory() as outside:
            link = Path(temporary) / "outside"
            link.symlink_to(outside, target_is_directory=True)
            for path in (
                outside,
                root / "../escape",
                str(root) + "-sibling",
                link / "new",
            ):
                with (
                    self.subTest(path=str(path)),
                    patch.dict(os.environ, {"PANDECT_BROWSER_ARTIFACTS": str(path)}),
                    self.assertRaises(ValueError),
                ):
                    artifact_directory("unused")
            self.assertFalse((Path(outside) / "new").exists())

    def test_passing_capture_is_opt_in_and_failure_is_preserved(self):
        page = Mock()
        page.is_closed.return_value = False
        with patch.dict(os.environ, {}, clear=True):
            capture_png(page, path="passing.png")
            page.screenshot.assert_not_called()
            with (
                self.assertRaisesRegex(AssertionError, "original error"),
                capture_browser_failure(page, "failure.png"),
            ):
                raise AssertionError("original error")
            page.screenshot.assert_called_once_with(path="failure.png", timeout=5000)
        with patch.dict(os.environ, {"PANDECT_BROWSER_CAPTURE": "1"}):
            capture_png(page, path="passing.png")
            page.screenshot.assert_called_with(path="passing.png")
