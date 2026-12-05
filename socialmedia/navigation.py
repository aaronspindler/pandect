"""Supported Sherlock scan navigation and case-scoped return parameters."""

import re

from django.urls import reverse

from ui.navigation import PAGE_PATTERN, list_params

SCAN_LIST_FILTERS = {"scan_page": PAGE_PATTERN}
REVIEW_FILTERS = SCAN_LIST_FILTERS | {"results": "all", "result_page": PAGE_PATTERN}
SHERLOCK_SELECTORS = {
    "socialmedia:sherlock_scans": SCAN_LIST_FILTERS,
    "socialmedia:sherlock_scan": REVIEW_FILTERS,
    "socialmedia:sherlock_attach": REVIEW_FILTERS,
    "socialmedia:sherlock_history": REVIEW_FILTERS | {"review_page": PAGE_PATTERN},
}


def scan_params(request, *, review_filters=False):
    selectors = REVIEW_FILTERS if review_filters else SCAN_LIST_FILTERS
    return list_params(request) | {
        key: request.GET[key]
        for key, pattern in selectors.items()
        if key in request.GET and re.fullmatch(pattern, request.GET[key])
    }


def scan_url(request, person, scan=None, *, review_filters=False):
    name = "sherlock_scans" if scan is None else "sherlock_scan"
    args = (
        [person.case_id, person.pk]
        if scan is None
        else [person.case_id, person.pk, scan.pk]
    )
    return reverse(
        f"socialmedia:{name}",
        args=args,
        query=scan_params(request, review_filters=review_filters),
    )
