from collections import Counter
from pathlib import Path
from subprocess import check_output
from unittest import TestCase


class BrowserInventoryTests(TestCase):
    def test_each_browser_module_is_in_one_make_group(self):
        root = Path(__file__).resolve().parents[2]
        groups = (
            check_output(
                ["make", "--no-print-directory", "browser-test-modules"],
                cwd=root,
                text=True,
            )
            .strip()
            .splitlines()
        )
        self.assertEqual(len(groups), 2)
        files = check_output(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root,
            text=True,
        )
        expected = set()
        for filename in files.split("\0"):
            path = Path(filename)
            if path.parent.name == "tests" and (
                path.name == "browser.py" or path.name.endswith("_browser.py")
            ):
                expected.add(".".join(path.with_suffix("").parts))
        self.assertEqual(
            Counter(module for group in groups for module in group.split()),
            Counter(expected),
        )
