"""Preserve supplied material without opening a URL or deciding account ownership."""

from urllib.parse import urlsplit
from uuid import UUID

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import F, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone

from .models import PublicCapture, SherlockSiteResult
from .navigation import profile_review_url
from .telegram import MAX_BYTES, ChannelError, public_address, read_channel

KINDS = {"text": "Excerpt", "image": "Screenshot", "document": "Document"}


def validate_public_url(url):
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme in ("http", "https")
            and parsed.hostname
            and parsed.username is None
            and "\\" not in url
            and all(char.isprintable() and not char.isspace() for char in url)
        ):
            return
    except ValueError:
        pass
    raise ValidationError("Enter an HTTP or HTTPS URL without credentials.")


def _excerpt(body):
    text = body.strip()
    if not text or (
        text.lower().startswith(("http://", "https://")) and len(text.split()) == 1
    ):
        raise ValidationError("Supply the actual excerpt, not just an address.")


def _channel_problem(case):
    from core.analysis.reprocessing import analysis_scope

    if settings.PANDECT_MEDIA_BACKEND != "filesystem":
        return "This offline import needs local storage for evidence files."
    scope = analysis_scope(case, ["document"])
    if scope["search_revision"] or scope["external_grants"]:
        return (
            "This case can send documents or their details to external services. "
            "Ask the owner to disable them before importing a channel."
        )
    return ""


def validate_channel(form):
    """Check the supplied document after Django validates its original file."""
    if form.telegram_problem:
        raise ValidationError(form.telegram_problem)
    upload = form.cleaned_data["file"]
    if not upload.name.lower().endswith(".json") or upload.size > MAX_BYTES:
        raise ValidationError("Select a single public channel JSON file up to 512 KiB.")
    try:
        upload.seek(0)
        read_channel(upload.read(MAX_BYTES + 1))
    except ChannelError as error:
        raise ValidationError(str(error)) from None
    finally:
        upload.seek(0)


def _channel_url(value):
    if not public_address(value):
        raise ValidationError("Use a public address such as https://t.me/channelname.")


def configure_form(form, *, telegram=False):
    if "body" in form.fields:
        form.fields["body"].validators.append(_excerpt)
    form.fields["source_url"].required = True
    form.fields["source_url"].validators.append(validate_public_url)
    form.fields[
        "source_url"
    ].help_text = (
        "Use the address of the profile or post you collected. Pandect won’t open it."
    )
    form.fields["collected_at"].required = True
    form.fields["claimed_author"] = forms.CharField(
        label="Author as shown",
        max_length=255,
        required=False,
    )
    form.fields["published_at"] = forms.DateTimeField(
        label=f"Published at ({timezone.get_current_timezone_name()})",
        required=False,
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}),
        help_text="Leave blank if the publication time is unknown.",
    )
    form.fields["permission"] = forms.BooleanField(
        label=(
            "I supplied the original excerpt or snapshot and have permission "
            "to retain and share it."
        ),
    )
    if telegram:
        form.telegram_problem = _channel_problem(form.instance.case)
        form.fields[
            "file"
        ].help_text = (
            "Single public channel · result.json · Up to 512 KiB and 500 entries."
        )
        form.fields["source_url"].validators.append(_channel_url)
        form.fields[
            "source_url"
        ].help_text = (
            "Enter the https://t.me/ channel or post address without parameters."
        )
        form.fields["permission"].label = (
            "I checked that this is a public channel and have permission to retain "
            "and share the entire export in this case."
        )
        for field in ("claimed_author", "published_at", "page_count"):
            form.fields[field].disabled = True


def lead(case, selector):
    if selector in {"manual", "telegram"}:
        return None
    try:
        key = UUID(selector)
    except ValueError:
        raise Http404 from None
    return get_object_or_404(
        SherlockSiteResult.objects.select_related("candidate", "scan__person"),
        pk=key,
        scan__person__case=case,
        scan__status="complete",
        status="found",
        candidate__person_id=F("scan__person_id"),
        candidate__site=F("site"),
    )


def review_url(request, hit):
    return profile_review_url(request, hit.scan.person, hit.scan, hit.candidate)


def provenance(form, hit):
    return {
        "hit": hit,
        **{
            name: form.cleaned_data[name]
            for name in (
                "source_url",
                "collected_at",
                "claimed_author",
                "published_at",
            )
        },
    }


def for_original(case, kind, item):
    if kind not in KINDS:
        return None
    capture = (
        PublicCapture.objects.filter(case=case, **{kind: item})
        .select_related("hit__scan__person", "hit__candidate")
        .first()
    )
    if capture and kind == "document":
        capture.telegram = item.original_filename.lower().endswith(
            ".json"
        ) and public_address(capture.source_url)
    if capture and capture.hit_id:
        hit = capture.hit
        if (
            hit.scan.person.case_id != case.pk
            or not hit.candidate_id
            or hit.candidate.person_id != hit.scan.person_id
        ):
            return None
        capture.history_url = reverse(
            "socialmedia:sherlock_history",
            args=[case.pk, hit.scan.person_id, hit.scan_id, hit.candidate_id],
            query={"results": "all"},
        )
    return capture


def profile_captures(case):
    return PublicCapture.objects.filter(
        Q(text__case=case) | Q(image__case=case) | Q(document__case=case),
        case=case,
        hit__candidate__person_id=F("hit__scan__person_id"),
        hit__scan__person__case=case,
    )
