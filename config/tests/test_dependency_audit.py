import json
from contextlib import redirect_stdout
from io import StringIO
from subprocess import CompletedProcess
from unittest import TestCase
from unittest.mock import patch

from scripts.audit_dependencies import audit


class DependencyAuditTests(TestCase):
    pillow = {
        "name": "pillow",
        "version": "13.0.0",
        "vulns": [{"id": "CVE-2026-137940", "fix_versions": []}],
    }

    def check_report(self, *dependencies, status=1):
        report = json.dumps({"dependencies": dependencies})
        result = CompletedProcess([], status, stdout=report)
        with (
            patch("scripts.audit_dependencies.subprocess.run", return_value=result),
            redirect_stdout(StringIO()) as output,
        ):
            return audit("requirements.txt"), output.getvalue()

    def test_only_unfixed_imagemath_finding_warns(self):
        clean = {"name": "example", "version": "1", "vulns": []}
        self.assertEqual(self.check_report(clean, status=0)[0], 0)
        status, message = self.check_report(clean, self.pillow)
        self.assertEqual(status, 0)
        self.assertIn("::warning::", message)
        self.assertIn("CVE-2026-137940", message)

    def test_fix_or_other_finding_blocks(self):
        fixed = self.pillow["vulns"][0] | {"fix_versions": ["13.1.0"]}
        other = {"id": "another-advisory", "fix_versions": []}
        for change in (
            {"version": "13.0.1"},
            {"name": "another-package"},
            {"vulns": [fixed]},
            {"vulns": [other]},
            {"vulns": [*self.pillow["vulns"], other]},
        ):
            with self.subTest(change=change):
                self.assertNotEqual(self.check_report(self.pillow | change)[0], 0)

    def test_audit_failure_cannot_become_a_warning(self):
        self.assertNotEqual(self.check_report()[0], 0)
        self.assertNotEqual(self.check_report(self.pillow, status=2)[0], 0)
