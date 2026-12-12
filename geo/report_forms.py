"""Case-scoped vehicle filters for deterministic location reports."""

from datetime import UTC, datetime, time, timedelta
from itertools import pairwise

from django import forms
from django.utils import timezone

from core.analysis.report_forms import BaseReportForm
from people.choices import record_labels


def _vehicle_choices(case):
    return [
        ("", "All vehicles"),
        *record_labels(case.vehicles.all()).items(),
    ]


def trip_day_intervals(day):
    """Return the UTC intervals whose local date is day, including split days."""
    zone = timezone.get_current_timezone()
    cuts = set()
    for boundary in (day, day + timedelta(days=1)):
        midnight = datetime.combine(boundary, time.min, zone)
        early, late = sorted(
            midnight.replace(fold=fold).astimezone(UTC) for fold in (0, 1)
        )
        cuts.update((early, late))
        if early != late:
            # A clock change skipped or repeated midnight. The date can also
            # change at the transition itself, between the two UTC candidates.
            before = early.astimezone(zone).utcoffset()
            while (seconds := (late - early) // timedelta(seconds=1)) > 1:
                middle = early + timedelta(seconds=seconds // 2)
                if middle.astimezone(zone).utcoffset() == before:
                    early = middle
                else:
                    late = middle
            cuts.add(late)
    return [
        (start, end)
        for start, end in pairwise(sorted(cuts))
        if start.astimezone(zone).date() == day
    ]


class VehicleReportForm(BaseReportForm):
    vehicle_id = forms.ChoiceField(required=False, label="Vehicle")

    def __init__(self, *args, case, **kwargs):
        super().__init__(*args, case=case, **kwargs)
        self.fields["vehicle_id"].choices = _vehicle_choices(case)


class TripMapForm(forms.Form):
    vehicle_id = forms.ChoiceField(required=False, label="Vehicle")
    day = forms.DateField(
        required=False,
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    def __init__(self, *args, case, day_view=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["vehicle_id"].choices = _vehicle_choices(case)
        zone_name = timezone.get_current_timezone_name()
        label = "Date" if day_view else "Jump to date"
        self.fields["day"].label = f"{label} ({zone_name})"
        self.fields["day"].required = day_view and "day" in self.data
        self.day_intervals = None

    def clean_day(self):
        day = self.cleaned_data["day"]
        if day is not None:
            try:
                self.day_intervals = trip_day_intervals(day)
            except OverflowError as error:
                raise forms.ValidationError(
                    "Choose a date with a valid start and end in this timezone."
                ) from error
        return day
