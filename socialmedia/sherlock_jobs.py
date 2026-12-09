"""Case-scoped requests, publication and review for Sherlock username scans."""

import logging
import re
from datetime import timedelta
from functools import partial
from math import ceil
from urllib.parse import urlsplit

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Now
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from cases.external import external_services_allowed
from cases.permissions import get_case_for_verified_user
from core.evidence.queries import scoped_evidence
from core.usage_budget import CapacityLock, lock_capacity, reserve
from people.models import Person
from socialmedia.models import (
    SherlockCandidate,
    SherlockDecision,
    SherlockScan,
    SherlockScanStatus,
    SherlockSiteResult,
    SherlockSiteStatus,
    SocialAccount,
)

logger = logging.getLogger("core.background.sherlock")
ACTIVE_SCAN_STATUSES = (SherlockScanStatus.QUEUED, SherlockScanStatus.RUNNING)
QUEUE_LIFETIME = timedelta(minutes=30)
MAX_SITE_RESULTS = 1000
_validate_profile_url = URLValidator(schemes=("http", "https"))


def expired_scans(as_of=None):
    return Q(status__in=ACTIVE_SCAN_STATUSES, expires_at__lte=as_of or Now())


def scan_refresh_ms(expires_at):
    return max(1, ceil((expires_at - timezone.now()).total_seconds() * 1000))


def normalize_username(value):
    """Search one literal handle, even when copied with a leading @."""
    username = value.strip().removeprefix("@")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,150}", username) or not re.search(
        r"[A-Za-z0-9]", username
    ):
        raise ValidationError(
            "Enter one username with 1 to 150 letters, numbers, periods, "
            "underscores or hyphens, including at least one letter or number."
        )
    return username


def scan_status(scan, *, as_of=None):
    if scan.status in ACTIVE_SCAN_STATUSES and scan.expires_at <= (
        as_of or timezone.now()
    ):
        return SherlockScanStatus.FAILED
    return scan.status


def scan_error_code(scan, *, as_of=None):
    if (
        scan.status in ACTIVE_SCAN_STATUSES
        and scan_status(scan, as_of=as_of) == "failed"
    ):
        return "interrupted"
    return scan.error_code


def _authorized_person(actor_id, person, *, lock=False):
    case = get_case_for_verified_user(actor_id, person.case_id, edit=True, lock=lock)
    current = get_object_or_404(Person, pk=person.pk, case=case)
    current.case = case
    return current


def _require_external_services(case):
    if not external_services_allowed(case):
        raise ValidationError("External services are unavailable for this case.")


def _scan_permitted(case, revision):
    return external_services_allowed(case) and revision == str(
        case.external_ai_revision
    )


def _new_scan(person, actor, username, now):
    from socialmedia.tasks import process_sherlock_scan

    lock_capacity(CapacityLock.SHERLOCK)
    active = SherlockScan.objects.filter(
        status__in=ACTIVE_SCAN_STATUSES,
        expires_at__gt=now,
    )
    if active.filter(person__case_id=person.case_id).exists():
        raise ValidationError(
            "Wait for the active Sherlock scan in this case to finish."
        )
    if active.exists():
        raise ValidationError("Sherlock is busy. Try again when a scan finishes.")
    for dimension, subject, limit in (
        ("installation", "all", 12),
        ("account", actor.pk, 4),
        ("case", person.case_id, 4),
    ):
        if not reserve(
            f"sherlock-{dimension}", subject, limit=limit, window=timedelta(hours=1)
        ):
            raise ValidationError("Sherlock reached its hourly limit. Try again later.")
    scan = person.sherlock_scans.create(
        requested_by=actor, username=username, expires_at=now + QUEUE_LIFETIME
    )
    process_sherlock_scan.enqueue(str(scan.pk), str(person.case.external_ai_revision))
    return scan


def _expire_active_scan(person, username, now):
    person.sherlock_scans.filter(expired_scans(now), username=username).update(
        status=SherlockScanStatus.FAILED, error_code="interrupted", finished_at=now
    )


@transaction.atomic
def queue_scan(actor, person, username):
    person = _authorized_person(actor.pk, person, lock=True)
    _require_external_services(person.case)
    username = normalize_username(username)
    now = timezone.now()
    _expire_active_scan(person, username, now)
    existing = person.sherlock_scans.filter(
        username=username, status__in=ACTIVE_SCAN_STATUSES
    ).first()
    return existing or _new_scan(person, actor, username, now)


@transaction.atomic
def retry_scan(actor, scan):
    person = _authorized_person(actor.pk, scan.person, lock=True)
    _require_external_services(person.case)
    current = person.sherlock_scans.filter(username=scan.username).first()
    if current is None or current.pk != scan.pk or scan_status(current) != "failed":
        raise ValidationError(
            "Only the latest failed scan for this username can be retried."
        )
    now = timezone.now()
    _expire_active_scan(person, current.username, now)
    return _new_scan(person, actor, current.username, now)


def _finish_scan(scan_id, status, error_code):
    updated = SherlockScan.objects.filter(pk=scan_id, status=status).update(
        status=SherlockScanStatus.FAILED,
        error_code=error_code,
        finished_at=timezone.now(),
    )
    if updated:
        transaction.on_commit(
            partial(
                logger.warning,
                "Sherlock scan event=outcome target=SherlockScan/%s "
                "status=failed error_code=%s",
                scan_id,
                error_code,
            )
        )


@transaction.atomic
def _claim_scan(scan, revision, *, runtime):
    person = _authorized_person(scan.requested_by_id, scan.person, lock=True)
    current = person.sherlock_scans.select_for_update().filter(pk=scan.pk).first()
    if current is None or current.status != SherlockScanStatus.QUEUED:
        return None
    now = timezone.now()
    if current.expires_at <= now:
        _finish_scan(current.pk, SherlockScanStatus.QUEUED, "interrupted")
        return None
    if not _scan_permitted(person.case, revision):
        _finish_scan(
            current.pk, SherlockScanStatus.QUEUED, "external_services_disabled"
        )
        return None
    current.status = SherlockScanStatus.RUNNING
    current.started_at = now
    current.expires_at = now + timedelta(seconds=runtime + 60)
    current.save(update_fields=("status", "started_at", "expires_at"))
    return current


def _scan_stop_reason(scan, revision):
    try:
        case = get_case_for_verified_user(
            scan.requested_by_id, scan.person.case_id, edit=True
        )
    except PermissionDenied, Http404:
        return "access_removed"
    if not _scan_permitted(case, revision):
        return "external_services_disabled"
    running = SherlockScan.objects.filter(
        pk=scan.pk,
        person_id=scan.person_id,
        person__case=case,
        status=SherlockScanStatus.RUNNING,
        expires_at__gt=timezone.now(),
    ).exists()
    return "" if running else "interrupted"


def safe_profile_url(url):
    """Return a syntactically safe HTTP(S) profile link or an empty value."""
    if not isinstance(url, str) or len(url) > 600 or not url.isascii():
        return ""
    if any(ord(char) <= 32 or ord(char) == 127 for char in url) or "\\" in url:
        return ""
    try:
        parsed = urlsplit(url)
        _validate_profile_url(url)
        if parsed.username is None and parsed.password is None:
            return url
    except ValidationError, ValueError:
        pass
    return ""


def _validated_outcomes(version, catalogue, outcomes):
    if (
        not isinstance(version, str)
        or not re.fullmatch(r"[0-9A-Za-z_.+-]{1,64}", version)
        or not isinstance(catalogue, str)
        or not re.fullmatch(r"[0-9a-f]{64}", catalogue)
        or not isinstance(outcomes, list)
        or not 0 < len(outcomes) <= MAX_SITE_RESULTS
    ):
        raise ValueError("Invalid Sherlock run metadata.")
    seen = set()
    validated = []
    for row in outcomes:
        site, state, url = row["site"], row["status"], row["profile_url"]
        if (
            not isinstance(site, str)
            or not site.strip()
            or len(site) > 80
            or not site.isprintable()
            or site in seen
            or state not in SherlockSiteStatus.values
            or not isinstance(url, str)
            or (state != SherlockSiteStatus.FOUND and url != "")
        ):
            raise ValueError("Invalid Sherlock site result.")
        seen.add(site)
        if state == SherlockSiteStatus.FOUND and not safe_profile_url(url):
            state = SherlockSiteStatus.FAILED
            url = ""
        validated.append({"site": site, "status": state, "profile_url": url})
    return validated


@transaction.atomic
def _publish_scan(scan, revision, version, catalogue, outcomes):
    person = _authorized_person(scan.requested_by_id, scan.person, lock=True)
    current = person.sherlock_scans.select_for_update().get(pk=scan.pk)
    if (
        not _scan_permitted(person.case, revision)
        or current.status != SherlockScanStatus.RUNNING
        or scan_status(current) == "failed"
    ):
        return False

    found = {
        (row["site"], row["profile_url"])
        for row in outcomes
        if row["status"] == "found"
    }
    existing = {
        (candidate.site, candidate.profile_url): candidate
        for candidate in person.sherlock_candidates.filter(
            profile_url__in={url for _, url in found}
        )
    }
    new_keys = found - existing.keys()
    new = {
        key: SherlockCandidate(
            person=person, site=key[0], profile_url=key[1], username=scan.username
        )
        for key in new_keys
    }
    SherlockCandidate.objects.bulk_create(new.values())
    candidates = existing | new
    SherlockSiteResult.objects.bulk_create(
        [
            SherlockSiteResult(
                scan=current,
                site=row["site"],
                status=row["status"],
                candidate=candidates.get((row["site"], row["profile_url"])),
                is_new=(row["site"], row["profile_url"]) in new_keys,
            )
            for row in outcomes
        ]
    )
    current.status = SherlockScanStatus.COMPLETE
    current.sherlock_version = version
    current.catalogue = catalogue
    current.finished_at = timezone.now()
    current.save(
        update_fields=("status", "sherlock_version", "catalogue", "finished_at")
    )
    transaction.on_commit(
        partial(
            logger.info,
            "Sherlock scan event=outcome target=SherlockScan/%s status=complete",
            current.pk,
        )
    )
    return True


def process_scan(scan_id, revision=None):
    scan = SherlockScan.objects.select_related("person").filter(pk=scan_id).first()
    if scan is None:
        return "unavailable"
    try:
        from socialmedia.sherlock_runner import SHERLOCK_SCAN_TIMEOUT, run_sherlock
    except ImportError:
        _finish_scan(scan_id, SherlockScanStatus.QUEUED, "scan_failed")
        return "failed"
    try:
        scan = _claim_scan(scan, revision, runtime=SHERLOCK_SCAN_TIMEOUT)
    except PermissionDenied, Http404:
        _finish_scan(scan_id, SherlockScanStatus.QUEUED, "access_removed")
        return "failed"
    if scan is None:
        return "unavailable"

    error_code = _scan_stop_reason(scan, revision)
    if not error_code:
        try:
            version, catalogue, outcomes = run_sherlock(
                scan.username,
                still_authorized=lambda: not _scan_stop_reason(scan, revision),
            )
            validated = _validated_outcomes(version, catalogue, outcomes)
            if _publish_scan(scan, revision, version, catalogue, validated):
                return "complete"
        except PermissionDenied, Http404:
            error_code = "access_removed"
        except Exception:
            error_code = _scan_stop_reason(scan, revision) or "scan_failed"
        else:
            error_code = _scan_stop_reason(scan, revision) or "interrupted"
    _finish_scan(scan.pk, SherlockScanStatus.RUNNING, error_code)
    return "failed"


def _citation(case, decision, kind, evidence_id):
    if not kind and not evidence_id:
        return {}
    if decision != SherlockDecision.ATTACHED or not kind or not evidence_id:
        raise ValidationError(
            "Choose a supporting case item for the account you are attaching."
        )
    try:
        item = (
            scoped_evidence(case, kind)
            .filter(pk=evidence_id, is_archived=False)
            .values("title", "sha256")
            .first()
        )
    except Http404, ValidationError, ValueError:
        item = None
    if item is None:
        raise ValidationError("Choose an active evidence item from this case.")
    return {
        "evidence_kind": kind,
        "evidence_id": evidence_id,
        "evidence_title": item["title"],
        "evidence_sha256": item["sha256"] or "",
    }


def _account_for(candidate):
    accounts = candidate.person.social_accounts
    exact = accounts.filter(
        platform=candidate.site, username=candidate.username
    ).first()
    if exact is not None:
        return exact
    equivalent = list(
        accounts.filter(
            platform__iexact=candidate.site,
            username__in=(candidate.username, "@" + candidate.username),
        )[:2]
    )
    if len(equivalent) == 1:
        return equivalent[0]
    if equivalent:
        raise ValidationError(
            "This person has more than one saved account for this site and username. "
            "Review their social accounts before attaching another."
        )
    return SocialAccount.objects.create(
        person=candidate.person, platform=candidate.site, username=candidate.username
    )


@transaction.atomic
def review_candidate(
    actor,
    scan,
    candidate_id,
    decision,
    *,
    expected_status,
    expected_review_id=None,
    evidence_kind="",
    evidence_id=None,
):
    person = _authorized_person(actor.pk, scan.person, lock=True)
    candidate = get_object_or_404(
        person.sherlock_candidates.select_for_update(of=("self",)),
        pk=candidate_id,
        site_results__scan__pk=scan.pk,
        site_results__scan__person=person,
        site_results__scan__status=SherlockScanStatus.COMPLETE,
        site_results__status=SherlockSiteStatus.FOUND,
    )
    latest = candidate.reviews.first()
    if candidate.status != expected_status or (
        (str(latest.pk) if latest else "") != (str(expected_review_id or ""))
    ):
        raise ValidationError(
            "Review the newer decision before making another change.", code="stale"
        )

    allowed = {
        SherlockDecision.PENDING: (
            SherlockDecision.ATTACHED,
            SherlockDecision.DISMISSED,
        ),
        SherlockDecision.DISMISSED: (SherlockDecision.PENDING,),
        SherlockDecision.ATTACHED: ()
        if candidate.social_account_id
        else (SherlockDecision.ATTACHED,),
    }
    if decision not in allowed[candidate.status]:
        raise ValidationError(
            "This action is unavailable for the current decision.", code="stale"
        )

    citation = _citation(person.case, decision, evidence_kind, evidence_id)
    candidate.social_account = (
        _account_for(candidate) if decision == SherlockDecision.ATTACHED else None
    )
    candidate.status = decision
    candidate.save(update_fields=("status", "social_account"))
    candidate.reviews.create(
        scan=scan, reviewed_by=actor, decision=decision, **citation
    )
    return candidate
