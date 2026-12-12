"""Shared checks for the standalone CI, deployment and release commands."""

import os
import re
from urllib.request import HTTPRedirectHandler

GITHUB_API = "https://api.github.com"
LATEST_ROLLOUT = "deployments?environment=production&task=pandect-rollout&per_page=1"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
SHA_PATTERN = re.compile(r"[0-9a-f]{40}")
RUN_NUMBER = re.compile(r"[1-9][0-9]{0,19}")
REPOSITORY = re.compile(
    r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}"
)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def immutable_image(repository, image):
    prefix = f"ghcr.io/{repository.lower()}@sha256:"
    return (
        isinstance(image, str)
        and image.startswith(prefix)
        and re.fullmatch(r"[0-9a-f]{64}", image.removeprefix(prefix)) is not None
    )


def rollout_identity(record):
    """Validate the common deployment fields before command-specific checks."""
    return (
        isinstance(record, dict)
        and type(record.get("id")) is int
        and record["id"] > 0
        and record.get("task") == "pandect-rollout"
        and record.get("environment") == "production"
        and isinstance(record.get("sha"), str)
        and SHA_PATTERN.fullmatch(record["sha"]) is not None
        and record.get("ref") == record["sha"]
    )


class WorkflowInputs:
    """Read the current runner environment using the command's own failure type."""

    def __init__(self, error):
        self.error = error

    def required(self, name):
        value = os.environ.get(name)
        if not value:
            raise self.error(f"Set {name} in the workflow environment.")
        return value

    def runner_file(self, name):
        path = os.path.realpath(self.required(name))
        root = os.path.realpath(self.required("RUNNER_TEMP"))
        if not path.startswith(root + os.sep):
            raise self.error(f"{name} must stay inside RUNNER_TEMP.")
        return path

    def github_base(self):
        if self.required("GITHUB_API_URL").rstrip("/") != GITHUB_API:
            raise self.error("Only the public GitHub API is supported.")
        repository = self.required("GITHUB_REPOSITORY")
        if not REPOSITORY.fullmatch(repository):
            raise self.error("Invalid GitHub repository identity.")
        return f"{GITHUB_API}/repos/{repository}"

    def run_number(self, name):
        value = self.required(name)
        if not RUN_NUMBER.fullmatch(value):
            raise self.error(f"Invalid {name} identity.")
        return value

    def rollout_payload(self, image, version, *, attempt):
        return {
            "ci_run_id": self.run_number("CI_RUN_ID"),
            "ci_run_attempt": self.run_number("CI_RUN_ATTEMPT"),
            "cd_run_id": self.run_number("GITHUB_RUN_ID"),
            "cd_run_attempt": self.run_number(attempt),
            "image": image,
            "version": version,
        }
