from uuid import UUID

from django import forms

from core.evidence.types import KIND_LABELS
from socialmedia.sherlock_jobs import normalize_username


class SherlockScanForm(forms.Form):
    saved_username = forms.ChoiceField(label="Saved username", required=False)
    new_username = forms.CharField(
        label="New username",
        required=False,
        max_length=151,
        widget=forms.TextInput(
            attrs={
                "autocomplete": "off",
                "autocapitalize": "none",
                "spellcheck": "false",
            }
        ),
    )

    def __init__(self, *args, person, **kwargs):
        super().__init__(*args, **kwargs)
        usernames = list(
            person.social_accounts.order_by("username")
            .values_list("username", flat=True)
            .distinct()
        )
        if usernames:
            self.fields["saved_username"].choices = [
                ("", "Choose a saved username"),
                *((username, username) for username in usernames),
            ]
        else:
            del self.fields["saved_username"]
            self.fields["new_username"].required = True
            self.fields["new_username"].label = "Username"

    def clean(self):
        cleaned = super().clean()
        if self.errors:
            return cleaned
        saved = cleaned.get("saved_username", "")
        typed = cleaned.get("new_username", "")
        if bool(saved) == bool(typed):
            self.add_error(
                "new_username", "Choose a saved username or enter a new one."
            )
        else:
            try:
                cleaned["username"] = normalize_username(typed or saved)
            except forms.ValidationError as error:
                self.add_error("new_username" if typed else "saved_username", error)
        return cleaned


class SherlockEvidenceForm(forms.Form):
    evidence = forms.CharField(label="Supporting evidence", max_length=64)

    def clean_evidence(self):
        value = self.cleaned_data["evidence"]
        kind, _, identifier = value.partition(":")
        if kind in KIND_LABELS:
            try:
                return kind, UUID(identifier)
            except ValueError:
                pass
        raise forms.ValidationError("Choose evidence from this case.")
