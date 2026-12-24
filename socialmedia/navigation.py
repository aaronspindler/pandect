"""Supported Sherlock scan navigation and case-scoped return parameters."""

import re

from django.urls import reverse

from ui.navigation import PAGE_PATTERN, list_params

RESULTS_PER_PAGE = 25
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


def profile_review_url(request, person, scan, candidate, *, show_all=False):
    """Find a profile in the current result order after an intervening review."""
    params = scan_params(request)
    earlier = scan.site_results.filter(
        status="found", candidate__person=person, site__lt=candidate.site
    )
    if show_all or request.GET.get("results") == "all" or candidate.status != "pending":
        params["results"] = "all"
    else:
        earlier = earlier.filter(candidate__status="pending")
    page = earlier.count() // RESULTS_PER_PAGE + 1
    if page > 1 or "result_page" in request.GET:
        params["result_page"] = page
    return reverse(
        "socialmedia:sherlock_scan",
        args=[person.case_id, person.pk, scan.pk],
        query=params,
        fragment=f"profile-{candidate.pk}",
    )
