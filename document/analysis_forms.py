"""Investigators explicitly pair one report with one inventory."""

import re

from django import forms

from core.analysis.form_base import BaseAnalysisForm
from core.analysis.sources import selection, source_id


class DocumentAnalysisForm(BaseAnalysisForm):
    report = forms.MultipleChoiceField(label="PDF report")
    inventory = forms.MultipleChoiceField(label="IPED inventory")
    reference = forms.MultipleChoiceField(label="Reference file", required=False)
    rows = forms.CharField(
        label="IPED rows to check",
        required=False,
        max_length=640,
        help_text=(
            "Leave blank for all rows or enter comma-separated numbers. "
            "The header is row 1."
        ),
    )
    reference_row = forms.IntegerField(
        label="IPED row for the reference file",
        required=False,
        min_value=2,
        max_value=129,
        help_text="Enter a row only if you supplied its original for comparison.",
    )
    confirmed = forms.BooleanField(
        label=(
            "I checked that this inventory covers the report and its Bookmark "
            "or Marcador field identifies exhibits."
        ),
    )

    roles = ("report", "inventory", "reference")
    options = ("rows", "reference_row", "confirmed")
    operation_fields = {"exhibit_inventory": roles + options}
    task_fields_by_operation = {"exhibit_inventory": options}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for role in self.roles:
            self.fields[role].choices = self.fields["sources"].choices

    def clean_rows(self):
        text = self.cleaned_data["rows"]
        if not text:
            return []
        numbers = [part.strip() for part in text.split(",")]
        if any(not re.fullmatch("[0-9]{1,3}", number) for number in numbers):
            raise forms.ValidationError("Use comma-separated row numbers.")
        return [int(number) for number in numbers]

    def clean(self):
        data = super().clean()
        for role in self.roles:
            if len(data.get(role, [])) > 1:
                self.add_error(role, "Choose only one file for this role.")
        return data

    def parameter_values(self):
        return {
            role: source_id(selection(self.cleaned_data[role][0]))
            for role in self.roles
            if self.cleaned_data[role]
        } | {name: self.cleaned_data[name] for name in self.options}
