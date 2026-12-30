"""Collect readings of every nonblank row for confirmation before saving."""

from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone

from .assignments import (
    RESOURCE_KINDS,
    classify,
    cutoff,
    event_window,
    pin,
    source_lines,
)


class AssignmentForm(forms.Form):
    kind = forms.ChoiceField(label="Resource type", choices=RESOURCE_KINDS)
    resource = forms.CharField(label="Resource as reported", max_length=100)
    at = forms.CharField(label="Event start", max_length=19)
    until = forms.CharField(label="Event end, exclusive", required=False, max_length=19)
    event_offset = forms.CharField(label="Image clock offset", max_length=6)
    schedule_offset = forms.CharField(label="Schedule offset", max_length=6)
    report_offset = forms.CharField(label="Report offset", max_length=6)
    through = forms.CharField(
        label="Available by (UTC)",
        max_length=19,
        required=False,
        help_text=(
            "Use YYYY-MM-DD HH:MM:SS to exclude later additions or restorations. "
            "Leave empty to use active records now."
        ),
    )

    def clean_through(self):
        value = self.cleaned_data["through"]
        through = cutoff(value)
        if through and through > timezone.now():
            raise ValidationError("Choose a cutoff in the past.")
        return value


class LineForm(forms.Form):
    use = forms.ChoiceField(
        label="How does this line relate?",
        choices=[
            ("", "Choose a reading"),
            ("assignment", "Assignment for this resource"),
            ("other", "Different resource or heading"),
            ("unknown", "Unclear"),
        ],
    )
    name = forms.CharField(label="Assignee", required=False, max_length=100)
    role = forms.CharField(label="Role", required=False, max_length=100)
    start = forms.CharField(label="Start", required=False, max_length=19)
    end = forms.CharField(label="End", required=False, max_length=19)

    def clean(self):
        data = super().clean()
        if data.get("use") == "assignment":
            for key in ("name", "role", "start", "end"):
                if key in data and not data[key]:
                    self.add_error(key, "Required for an assignment.")
        return data


def _suggest(quote):
    """Offer five explicit columns for confirmation without interpreting prose."""
    parts = [part.strip() for part in quote.split("|")]
    if (
        len(parts) != 5
        or not all(parts)
        or any(
            len(value) > limit
            for value, limit in zip(parts, (100, 100, 100, 19, 19), strict=True)
        )
    ):
        return "", {}
    resource, name, role, start, end = parts
    return resource, {"name": name, "role": role, "start": start, "end": end}


def review_forms(data, review):
    groups = []
    resources = set()
    for key, label in (("schedule", "Schedule"), ("report", "Report")):
        item = getattr(review, key)
        lines = source_lines(item.body)
        for line in lines:
            resource, initial = _suggest(line["quote"])
            resources.add(resource)
            line["form"] = LineForm(
                data, prefix=f"{key}-{line['number']}", initial=initial
            )
        groups.append({"key": key, "label": label, "source": item, "lines": lines})
    initial = {}
    if len(resources) == 1 and "" not in resources:
        initial["resource"] = resources.pop()
        for group in groups:
            for line in group["lines"]:
                line["form"].initial["use"] = "assignment"
    return AssignmentForm(data, initial=initial), groups


def prepare(review, form, groups):
    lines_valid = all(
        [line["form"].is_valid() for group in groups for line in group["lines"]]
    )
    if not form.is_valid() or not lines_valid:
        return False
    clock = form.cleaned_data.copy()
    review.kind = clock.pop("kind")
    review.resource = clock.pop("resource")
    review.snapshot = {
        "method": "assignment-v1",
        "clock": clock,
        "sources": [
            pin(item) for item in (review.event, review.schedule, review.report)
        ],
    }
    try:
        event = event_window(clock["at"], clock["until"], clock["event_offset"])
    except ValidationError as exc:
        form.add_error(None, exc)
        return False
    for group in groups:
        key = group["key"]
        offset = clock[key + "_offset"]
        rows = []
        for line in group["lines"]:
            field = line["form"]
            row = field.cleaned_data
            if row["use"] != "assignment":
                row = {"use": row["use"]}
            try:
                classify([row], offset, event)
            except ValidationError as exc:
                field.add_error(None, exc)
                lines_valid = False
            rows.append(row)
        review.snapshot[key] = rows
    return lines_valid
