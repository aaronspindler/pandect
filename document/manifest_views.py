"""Review one small CSV with explicit, case-scoped traveler choices."""

import json
from collections import Counter
from datetime import timedelta
from time import monotonic

from django import forms
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.http import require_http_methods

from cases.permissions import (
    case_context,
    get_case_for_verified_user,
    get_case_with_role,
)
from config.access import product_login_required
from core.analysis.errors import AnalysisError
from core.analysis.sources import Source
from core.evidence.citation_navigation import citation_link
from core.evidence.queries import scoped_evidence
from core.parsers import preview_slot, read_source
from core.usage_budget import reserve_request
from people.choices import record_labels

from .models import TravelerLink, TravelManifest
from .travel_manifest import MAX_BYTES, VERSION, explain, interpret, parse

MAX_PEOPLE = 100


def _document(case, pk, *, submit, can_edit):
    document = get_object_or_404(
        scoped_evidence(case, "document").select_related("travelmanifest__reviewed_by"),
        pk=pk,
        original_filename__iendswith=".csv",
    )
    saved = getattr(document, "travelmanifest", None)
    if saved and saved.case_id != case.pk:
        raise Http404
    if not saved and not can_edit:
        raise Http404
    if document.is_archived and (submit or not saved):
        raise Http404
    return document, saved


def _read(document, actor):
    if document.byte_size > MAX_BYTES:
        raise ValidationError("Travel manifests support up to 32 KiB.")
    if not reserve_request(
        "travel-manifests",
        actor.pk,
        document.case_id,
        installation_limit=144,
        account_limit=36,
        case_limit=72,
        window=timedelta(minutes=1),
    ):
        raise ValidationError("Too many manifest previews. Try again in a minute.")
    try:
        with preview_slot(actor.pk, document.case_id):
            content, _ = read_source(
                Source(str(document.pk), "document", document),
                maximum=MAX_BYTES,
                deadline=monotonic() + 5,
            )
            return parse(content)
    except AnalysisError as error:
        if error.code == "preview_busy":
            raise ValidationError("Verification is busy. Try again shortly.") from None
        raise ValidationError(
            "The original CSV could not be verified. Check the retained file."
        ) from None


class ManifestForm(forms.Form):
    confirm = forms.BooleanField(
        label="I checked the columns, calendar dates, UTC offsets and person links."
    )

    def __init__(self, data, rows, labels):
        super().__init__(data)
        choices = [
            ("include", "Include without a person link"),
            ("hold", "Hold this row"),
        ]
        choices.extend((key, f"Link to {name}") for key, name in labels.items())
        for number, row in enumerate(rows, 2):
            if row["status"] == "Included":
                self.fields[f"row-{number}"] = forms.ChoiceField(
                    label=f"Decision for row {number}",
                    choices=choices,
                    initial="include",
                )

    def clean(self):
        cleaned = super().clean()
        for key in self.data:
            if key.startswith("row-") and (
                key not in self.fields or len(self.data.getlist(key)) != 1
            ):
                raise ValidationError("Choose once for each eligible row only.")
        return cleaned


def _review(request, document, rows, context):
    people = list(
        document.case.people.only(
            "id",
            "case_id",
            "first_name",
            "last_name",
            "phone_number",
            "email",
            "created_at",
            "updated_at",
        )[: MAX_PEOPLE + 1]
    )
    if len(people) > MAX_PEOPLE:
        people = []
        context["large_roster"] = True
    labels = record_labels(people)
    form = ManifestForm(
        request.POST if request.method == "POST" else None, rows, labels
    )
    revision = salted_hmac(
        "travel-manifest",
        json.dumps(
            [
                str(request.user.pk),
                str(document.case_id),
                str(document.pk),
                document.sha256,
                str(document.edited_at),
                str(document.archive_changed_at),
                VERSION,
                labels,
                [str(person.updated_at) for person in people],
            ]
        ),
        algorithm="sha256",
    ).hexdigest()
    context.update(form=form, revision=revision)
    if not form.is_bound:
        return 200
    if not constant_time_compare(request.POST.get("revision", ""), revision):
        form.data = form.data.copy()
        form.data.pop("confirm", None)
        form.add_error(
            None,
            "The source or people changed. Check the latest preview and confirm again.",
        )
        return 409
    if not form.is_valid():
        return 400

    manifest = TravelManifest(
        case=document.case,
        document=document,
        source_sha256=document.sha256,
        reviewed_by=request.user,
        rows=list(rows),
    )
    by_id = {str(person.pk): person for person in people}
    links = []
    for number, row in enumerate(rows, 2):
        choice = form.cleaned_data.get(f"row-{number}")
        if choice == "hold":
            manifest.rows[number - 2] = interpret(row["cells"], hold=True)
        elif choice in by_id:
            links.append(
                TravelerLink(manifest=manifest, source_row=number, person=by_id[choice])
            )
    try:
        with transaction.atomic():
            manifest.save()
            # Person objects came from the locked case's roster. Validate each
            # row against this review, then insert the complete set together.
            for link in links:
                link.clean()
            TravelerLink.objects.bulk_create(links)
    except ValidationError as error:
        form.add_error(None, error.messages[0])
        return 400
    return 302


def _saved(request, saved, rows, context):
    saved.clean()
    if [row["cells"] for row in saved.rows] != [row["cells"] for row in rows]:
        raise ValidationError("The published rows no longer match the original CSV.")
    links = {}
    for link in saved.links.select_related("person").defer(
        "person__address", "person__notes"
    ):
        link.clean()
        links[link.source_row] = link.person
    if request.method == "POST":
        prior = {}
        for number, (raw, stored) in enumerate(zip(rows, saved.rows, strict=True), 2):
            if raw["status"] == "Included":
                decision = "hold" if stored["status"] == "Held" else "include"
                prior[f"row-{number}"] = [
                    str(links[number].pk) if number in links else decision
                ]
        choices = {
            key: values
            for key, values in request.POST.lists()
            if key.startswith("row-")
        }
        if saved.reviewed_by_id == request.user.pk and choices == prior:
            return 302
        context["conflict"] = (
            "This manifest was already published. Your changes were not saved."
        )
    context.update(saved=saved, links=links)
    return 409 if context.get("conflict") else 200


def _display(request, case, rows, context):
    form = context.get("form")
    entries = []
    counts = Counter()
    for number, row in enumerate(rows, 2):
        entry = dict(row, number=number, fields=list(explain(row)))
        counts[row["status"]] += 1
        if form and row["status"] == "Included":
            entry["choice"] = form[f"row-{number}"]
        if person := context.get("links", {}).get(number):
            entry["person"] = person
            entry["person_url"] = citation_link(
                reverse("people:detail", args=[case.pk, person.pk]),
                request.path + f"#row-{number}",
                case.pk,
                "Back to travel manifest",
            )
        entries.append(entry)
    context.update(
        entries=entries,
        included=counts["Included"],
        held=counts["Held"],
        rejected=counts["Rejected"],
    )


@product_login_required
@require_http_methods(["GET", "POST"])
def travel_manifest(request, case_id, evidence_id):
    submit = request.method == "POST"
    case, role = get_case_with_role(request.user, case_id, edit=submit)
    document, _ = _document(
        case, evidence_id, submit=submit, can_edit=role in ("owner", "editor")
    )
    problem = ""
    try:
        rows = _read(document, request.user)
    except ValidationError as error:
        problem = error.messages[0]

    # Keep file I/O outside the case lock. Recheck even after a failed read.
    with transaction.atomic():
        case = get_case_for_verified_user(
            request.user.pk, case_id, edit=submit, lock=submit
        )
        context = case_context(case, request.user)
        fresh, saved = _document(
            case, evidence_id, submit=submit, can_edit=context["can_edit"]
        )
        if (fresh.sha256, fresh.byte_size, fresh.file.name) != (
            document.sha256,
            document.byte_size,
            document.file.name,
        ):
            raise Http404
        context.update(
            document=fresh,
            profile=VERSION,
            problem=problem,
            original=reverse(
                "core:evidence:detail", args=[case.pk, "document", fresh.pk]
            ),
        )
        if problem:
            status = 409
        elif saved:
            try:
                status = _saved(request, saved, rows, context)
            except ValidationError as error:
                context["problem"] = error.messages[0]
                status = 409
        else:
            status = _review(request, fresh, rows, context)
        if status == 302:
            return redirect("core:evidence:travel_manifest", case_id, evidence_id)
    if not context["problem"]:
        _display(request, case, saved.rows if saved else rows, context)
    return render(request, "document/travel_manifest.html", context, status=status)
