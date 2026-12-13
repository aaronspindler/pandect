"""Case-scoped vehicle filters for deterministic location reports."""

from django import forms
from django.utils import timezone

from core.analysis.report_forms import BaseReportForm
from core.evidence.queries import local_day_intervals
from people.choices import record_labels


def _vehicle_choices(case):
    return [
        ("", "All vehicles"),
        *record_labels(case.vehicles.all()).items(),
    ]


def trip_day_intervals(day):
    return local_day_intervals(day, timezone.get_current_timezone())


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
