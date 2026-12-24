"""Audit the locked requirements, keeping the unshipped ImageMath fix visible."""

import json
import subprocess
import sys


def audit(requirements):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip_audit",
            "--strict",
            "--require-hashes",
            "--disable-pip",
            "--format=json",
            "--desc=off",
            "-r",
            requirements,
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 1 or not result.stdout:
        return result.returncode

    findings = [
        (package["name"], package["version"], issue["id"], issue["fix_versions"])
        for package in json.loads(result.stdout)["dependencies"]
        for issue in package["vulns"]
    ]
    if findings == [("pillow", "13.0.0", "CVE-2026-137940", [])]:
        print(
            "::warning::Pillow 13.0.0 CVE-2026-137940 has no published fix. "
            "Ruff blocks ImageMath imports. Upgrade when a fix is available."
        )
        return 0
    for name, version, advisory, fixes in findings:
        print(name, version, advisory, "Fix versions", ", ".join(fixes) or "none")
    return result.returncode


if __name__ == "__main__":
    sys.exit(audit(sys.argv[1]))
