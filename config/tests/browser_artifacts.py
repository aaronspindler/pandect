"""Keep synthetic browser captures inside the ignored validation directory."""

import os
from contextlib import contextmanager, suppress
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError


def artifact_directory(subdirectory):
    root = Path(__file__).resolve().parents[2] / "data/validation"
    root = root.resolve()
    path = os.path.realpath(
        os.environ.get("PANDECT_BROWSER_ARTIFACTS", root / subdirectory)
    )
    if not path.startswith(str(root) + os.sep):
        raise ValueError("PANDECT_BROWSER_ARTIFACTS must stay inside data/validation.")
    directory = Path(path)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def capture_png(target, **options):
    if os.environ.get("PANDECT_BROWSER_CAPTURE") == "1":
        target.screenshot(**options)


def capture_failure_png(page, path):
    if not page.is_closed():
        with suppress(PlaywrightError, OSError):
            page.screenshot(path=str(path), timeout=5000)


@contextmanager
def capture_browser_failure(page, path):
    try:
        yield
    except Exception:
        capture_failure_png(page, path)
        raise
