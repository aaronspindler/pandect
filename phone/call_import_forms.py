"""Case-scoped form choices for a call history CSV and its reviewed rows."""

from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django import forms

from core.evidence.forms import validate_file
from people.choices import record_labels, set_record_choices
from people.models import Person
from phone.call_history import phone_matches
from phone.models import CallImportSource
from phone.presentation import call_party_labels


class CallHistoryUploadForm(forms.Form):
    submission_id = forms.UUIDField(initial=uuid4, widget=forms.HiddenInput)
    file = forms.FileField(
        label="Call history CSV",
        widget=forms.ClearableFileInput(attrs={"accept": ".csv,text/csv"}),
    )

    def __init__(self, *args, byte_limit, **kwargs):
        super().__init__(*args, **kwargs)
        self.byte_limit = byte_limit

    def clean_file(self):
        file = validate_file(self.cleaned_data["file"])
        if not 0 < file.size <= self.byte_limit:
            raise forms.ValidationError(
                "Choose a nonempty CSV within the displayed size limit."
            )
        return file


class CallHistorySourceForm(forms.Form):
    submission_id = forms.UUIDField(initial=uuid4, widget=forms.HiddenInput)
    source = forms.ModelChoiceField(
        queryset=CallImportSource.objects.none(),
        required=False,
        label="Source line or account",
        empty_label="Choose an existing source",
        help_text="Reuse the same source for each export from this line or account.",
    )
    source_label = forms.CharField(
        max_length=255,
        required=False,
        label="New source label",
        help_text="For a new line or account, enter a label such as Work phone.",
    )
    timezone = forms.CharField(
        max_length=100,
        label="Export timezone",
        widget=forms.TextInput(attrs={"list": "timezones"}),
        required=False,
        help_text=(
            "Enter the timezone used for the Date column, such as America/Toronto."
        ),
    )

    def __init__(self, *args, case, default_timezone, **kwargs):
        super().__init__(*args, initial={"timezone": default_timezone}, **kwargs)
        self.fields["source"].queryset = CallImportSource.objects.filter(case=case)
        self.has_sources = self.fields["source"].queryset.exists()
        if not self.has_sources:
            self.fields["source_label"].required = True

    def clean_timezone(self):
        value = self.cleaned_data["timezone"] or self.initial["timezone"]
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError, ValueError:
            raise forms.ValidationError(
                "Enter an IANA timezone, such as America/Toronto."
            ) from None
        return value

    def clean(self):
        values = super().clean()
        if "source" in values and "source_label" in values:
            if bool(values["source"]) == bool(values["source_label"]):
                self.add_error(
                    None, "Choose an existing source or enter one new source label."
                )
        return values


class CallHistorySelectionForm(forms.Form):
    reviewed_attempt = forms.UUIDField(widget=forms.HiddenInput)

    def __init__(self, *args, batch, view, groups, rows, people, **kwargs):
        super().__init__(*args, **kwargs)
        self.groups = groups
        self.rows = rows
        self.initial["reviewed_attempt"] = batch.attempt_id
        selection = batch.selection
        person_labels = record_labels(people)
        person_choices = list(person_labels.items())
        group_people = selection.get("group_people", {})
        row_people = selection.get("row_people", {})
        if view == "people":
            source_match = None
            if number := selection.get("carrier_number"):
                match = phone_matches(people).get(number)
                source_match = person_labels.get(match)
            self.fields["source_person"] = forms.ChoiceField(
                label=f"Person for {batch.source_label}",
                choices=[("", "Leave source unlinked"), *person_choices],
                required=False,
                initial=selection.get("source_person") or "",
                help_text=f"Check the unique phone match · {source_match}"
                if source_match
                else "",
            )
            for group in groups:
                identifier = group["identifier"]
                suggestion = (
                    group["automatic_person"]
                    if identifier not in group_people
                    else None
                )
                pending = identifier not in group_people and not suggestion
                group["pending"] = pending
                empty = (
                    [
                        ("", "No selection yet"),
                        ("unlinked", "Leave participant unlinked"),
                    ]
                    if pending
                    else [("", "Leave participant unlinked")]
                )
                self.fields[group["field_name"]] = forms.ChoiceField(
                    label=f"Person for {identifier}",
                    choices=[*empty, *person_choices],
                    required=False,
                    initial=group_people.get(identifier, suggestion) or "",
                    help_text=(
                        "Suggested from a case person's phone number."
                        if suggestion
                        else "Multiple people have this number."
                        if pending and group["ambiguous"]
                        else ""
                    ),
                )
        if view == "overlaps" and rows:
            bulk_overlap = {None: "", True: "keep", False: "skip"}[
                selection.get("overlap_keep")
            ]
            self.fields["overlap_keep"] = forms.ChoiceField(
                label="Choice for all possible overlaps",
                choices=[
                    ("", "Choose how to handle overlaps"),
                    ("keep", "Keep calls separately"),
                    ("skip", "Skip possible overlaps"),
                ],
                initial=bulk_overlap,
            )
        for row in rows:
            if not row.issue and view == "rows":
                group_person = person_labels.get(group_people.get(row.identifier))
                self.fields[f"person_{row.number}"] = forms.ChoiceField(
                    label=f"Person for row {row.number}",
                    choices=[
                        (
                            "inherit",
                            f"Use group choice · {group_person or 'Unlinked'}",
                        ),
                        ("", "Leave this participant unlinked"),
                        *person_choices,
                    ],
                    required=False,
                    initial=row_people.get(str(row.number), "inherit") or "",
                )
            if row.overlap_candidates and view in {"rows", "overlaps"}:
                overlap = selection.get("overlap_rows", {}).get(str(row.number))
                self.fields[f"overlap_{row.number}"] = forms.ChoiceField(
                    label=f"Overlap choice for row {row.number}",
                    choices=[
                        ("", "Use the choice for all overlaps"),
                        ("keep", "Keep this call separately"),
                        ("skip", "Skip this possible overlap"),
                    ],
                    required=False,
                    initial="" if overlap is None else "keep" if overlap else "skip",
                )

    def choices(self):
        data = self.cleaned_data
        parameters = {
            "group_people": {
                group["identifier"]: None
                if data[name] == "unlinked"
                else data[name] or None
                for group in self.groups
                if (name := group["field_name"]) in self.data
                and (data[name] or not group["pending"])
            },
            "row_people": {
                str(row.number): data[name] or None
                for row in self.rows
                if (name := f"person_{row.number}") in self.fields and name in self.data
            },
            "overlap_rows": {
                str(row.number): {"": None, "keep": True, "skip": False}[data[name]]
                for row in self.rows
                if (name := f"overlap_{row.number}") in self.fields
                and name in self.data
            },
        }
        if "source_person" in self.fields and "source_person" in self.data:
            parameters["source_person"] = data["source_person"] or None
        if "overlap_keep" in self.fields and "overlap_keep" in self.data:
            parameters["overlap_keep"] = data["overlap_keep"] == "keep"
        return parameters


class LinkCallPersonForm(forms.Form):
    role = forms.ChoiceField(label="Party to link")
    person = forms.ModelChoiceField(queryset=Person.objects.none(), label="Case person")

    def __init__(self, *args, case, item, **kwargs):
        super().__init__(*args, **kwargs)
        sender, recipient = call_party_labels(item, reported_only=True)
        roles = [
            (role, f"{label} · {party}")
            for role, label, party in (
                ("sender", "Caller", sender),
                ("recipient", "Recipient", recipient),
            )
            if getattr(item, f"{role}_id") is None
        ]
        self.fields["role"].choices = roles
        if len(roles) == 1:
            self.fields["role"].initial = roles[0][0]
        set_record_choices(
            self.fields["person"],
            Person.objects.filter(case=case).order_by("last_name", "first_name", "pk"),
        )
