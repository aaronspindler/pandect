"""Review alternative calendar readings without moving the recorded event."""

import json
from uuid import UUID
from zoneinfo import available_timezones

from django import forms
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.http import require_http_methods

from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.passages import original_passage_url
from core.evidence.citation_navigation import citation_link
from core.evidence.time_claims import claim_findings, resolved_claims
from text.analysis.event_dates import interpretations, occurrence
from text.models import EventDateReview

ZONES = sorted(available_timezones())


class DateForm(forms.Form):
    decision = forms.ChoiceField(label="Date to accept", widget=forms.RadioSelect)


class ZoneForm(forms.Form):
    timezone = forms.ChoiceField(
        label="Timezone for local times",
        choices=[(zone, zone.replace("_", " ")) for zone in ZONES],
    )


def _references(case, findings, *, correction=False):
    """Resolve one page, including every exact quotation and source version."""
    for finding, row, source in resolved_claims(case, findings):
        if not source:
            continue
        wording = occurrence(source, finding.raw_item, correction=correction)
        if not wording:
            continue
        start, end = wording["anchor"]["start"], wording["anchor"]["end"]
        lead = source.text[max(0, start - 90) : start].rsplit("\n", 1)[-1]
        tail = source.text[end : end + 90].split("\n", 1)[0].rstrip("\r")
        yield {
            "lead": ("…" if len(lead) == 90 else "") + lead,
            "tail": tail + ("…" if len(tail) == 90 else ""),
            "finding": finding,
            "source": source,
            "wording": wording,
            "partial": row["partial"],
            "finding_url": row["url"],
        }


def _link_reference(request, case, reference):
    """Return to the visible quotation when reading its source or finding."""
    source = reference["source"]
    finding_id = reference["finding"].pk
    original = (
        original_passage_url(source, finding_id)
        if source.has_original_text
        else source.original_url
    )
    reference["anchor"] = f"source-{finding_id}"
    origin = f"{request.get_full_path()}#{reference['anchor']}"
    reference["url"] = citation_link(
        original, origin, case.pk, "Back to possible dates"
    )
    reference["exact_url"] = citation_link(
        reference["finding_url"], origin, case.pk, "Back to possible dates"
    )


def _label(candidate):
    if candidate["precision"] == "minute":
        local = candidate["local"].replace("T", " ")
        utc = candidate["utc"].replace("T", " ").removesuffix("+00:00")
        moment = f"{local} ({utc} UTC)"
        if candidate["ambiguous"]:
            moment += " · Repeated local time"
    else:
        moment = candidate["date"] + " · Day only"
        if skipped := candidate.get("skipped_clock"):
            moment += f" · {skipped} does not occur here"
    return f"{moment} · {candidate['basis']}"


def _saved(review, claim, corrections, origin):
    """A missing or changed reference withholds the entire dependent decision."""
    correction = None
    if review.correction_key:
        correction = corrections.get(review.correction_key)
        if not correction:
            return None
    zone = review.snapshot.get("timezone")
    if zone not in ZONES or interpretations(claim, correction, zone) != review.snapshot:
        return None
    choices = [_label(row) for row in review.snapshot["candidates"]]
    if review.selected is not None and review.selected >= len(choices):
        return None
    anchor = f"review-{review.pk}"
    return {
        "review": review,
        "anchor": anchor,
        "correction_url": citation_link(
            correction["finding_url"],
            f"{origin}#{anchor}",
            review.case_id,
            "Back to possible dates",
        )
        if correction
        else None,
        "correction": correction,
        "outcome": choices[review.selected]
        if review.selected is not None
        else "Date cleared",
        "choices": choices,
    }


def _decision(request, case, claim, correction, proposal, current):
    """Bind the choice to the exact proposal and the most recent decision."""
    finding = claim["finding"]
    reference = (correction or claim)["finding"]
    revision = salted_hmac(
        "event-date-review",
        json.dumps(
            [
                str(request.user.pk),
                str(case.pk),
                str(finding.pk),
                str(reference.pk),
                str(current.pk) if current else None,
                proposal,
            ],
            sort_keys=True,
        ),
        algorithm="sha256",
    ).hexdigest()
    choices = [(str(i), _label(row)) for i, row in enumerate(proposal["candidates"])]
    if current and current.selected is not None:
        choices.append(("clear", "Clear the accepted date"))
    form = DateForm(request.POST if request.method == "POST" else None)
    form.fields["decision"].choices = choices
    status = 200
    if form.is_bound:
        if not constant_time_compare(request.POST.get("revision", ""), revision):
            form.add_error(
                None,
                "The dates or decision changed. Review the current readings.",
            )
            status = 409
        elif not form.is_valid():
            status = 400
        else:
            selected = form.cleaned_data["decision"]
            if current:
                EventDateReview.objects.filter(pk=current.pk, case=case).update(
                    current=False
                )
            EventDateReview.objects.create(
                case=case,
                result_id=finding.result_id,
                item_index=finding.item_index,
                reference_result_id=reference.result_id,
                reference_index=reference.item_index,
                snapshot=proposal,
                selected=None if selected == "clear" else int(selected),
                reviewed_by=request.user,
            )
            messages.success(
                request, "Date cleared." if selected == "clear" else "Date accepted."
            )
            return {}, 302
    return {"form": form, "choices": choices, "revision": revision}, status


@product_login_required
@require_http_methods(["GET", "HEAD", "POST"])
@transaction.atomic
def date_review(request, case_id, finding_id):
    saving = request.method == "POST"
    case = get_case(request.user, case_id, edit=saving, lock=saving)
    dates = claim_findings(case, {}, dates_only=True)
    claim = next(_references(case, dates.filter(pk=finding_id)), None)
    if not claim:
        raise Http404("Date reference unavailable.")
    finding = claim["finding"]
    reviews = EventDateReview.objects.filter(
        case=case, result_id=finding.result_id, item_index=finding.item_index
    ).select_related("reviewed_by__historical_attribution")
    current = reviews.filter(current=True).first()
    history = Paginator(reviews.filter(current=False), 10).get_page(
        request.GET.get("reviews")
    )
    corrections = dates.filter(raw_item__values__dated_correction=True).exclude(
        sources__evidence_id=claim["source"].item.pk
    )
    selected = request.GET.get("correction")
    wanted = Q(pk__in=[])
    if selected:
        try:
            wanted |= Q(pk=UUID(selected))
        except ValueError:
            raise Http404("Correction unavailable.") from None
    for review in [current, *history]:
        if review and review.correction_key:
            wanted |= Q(
                result_id=review.reference_result_id, item_index=review.reference_index
            )
    checked = {
        (row["finding"].result_id, row["finding"].item_index): row
        for row in _references(case, corrections.filter(wanted), correction=True)
    }
    saved = (
        _saved(current, claim, checked, request.get_full_path()) if current else None
    )
    correction = None
    if selected:
        correction = next(
            (row for row in checked.values() if str(row["finding"].pk) == selected),
            None,
        )
        if not correction:
            raise Http404("Correction unavailable.")
    elif selected is None and saved:
        correction = saved["correction"]
    zone = request.GET.get(
        "timezone",
        saved["review"].snapshot["timezone"]
        if saved
        else timezone.get_current_timezone_name(),
    )
    if zone not in ZONES:
        raise Http404("Timezone unavailable.")
    proposal = interpretations(claim, correction, zone)
    context, status = _decision(request, case, claim, correction, proposal, current)
    origin = {
        key: request.GET[key]
        for key in ("type", "person", "page", "originals_page")
        if key in request.GET
    }
    origin["view"] = (
        "references" if request.GET.get("view") == "references" else "unplaced"
    )
    if status == 302:
        return redirect(
            reverse(
                "core:evidence:date_review", args=[case.pk, finding_id], query=origin
            )
        )
    if "compare" in request.GET:
        page = Paginator(corrections, 10).get_page(request.GET["compare"])
        context["options"] = list(_references(case, page, correction=True))
        context["page"] = page
    _link_reference(request, case, claim)
    if correction:
        _link_reference(request, case, correction)
    history_query = request.GET.copy()
    history_query["reviews"] = history.number
    history_origin = f"{request.path}?{history_query.urlencode()}"
    return render(
        request,
        "core/evidence/date_review.html",
        case_context(case, request.user)
        | context
        | {
            "nav_section": "chronology",
            "back_url": reverse(
                "core:evidence:chronology",
                args=[case.pk],
                query=origin,
                fragment=f"date-{finding_id}",
            ),
            "claim": claim,
            "proposal": proposal,
            "correction": correction,
            "zone_form": ZoneForm(initial={"timezone": zone}),
            "origin": origin,
            "saved": saved,
            "unavailable": current and not saved,
            "history": history,
            "earlier": [
                _saved(review, claim, checked, history_origin) for review in history
            ],
        },
        status=status,
    )
