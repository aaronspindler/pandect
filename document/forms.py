from django import forms

from core.evidence.forms import EvidenceForm
from document.calendar_starts import MAX_DAYS


class DocumentEvidenceForm(EvidenceForm):
    kind_label = "Document"
    original_fields = ("file",)
    type_fields = ("page_count",)


class CalendarWindowForm(forms.Form):
    calendar_from = forms.DateField(
        label="From date",
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    calendar_to = forms.DateField(
        label="Through date",
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    def clean(self):
        dates = super().clean()
        if "calendar_from" in dates and "calendar_to" in dates:
            span = (dates["calendar_to"] - dates["calendar_from"]).days
            if not 0 <= span < MAX_DAYS:
                raise forms.ValidationError(
                    f"Choose 1 to {MAX_DAYS} days in date order."
                )
        return dates

    def window(self):
        if self.is_valid():
            return [self.cleaned_data[key].isoformat() for key in self.fields]
        return []
