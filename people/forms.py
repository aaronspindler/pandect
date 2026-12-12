from django import forms
from django.utils.crypto import constant_time_compare

from cases.deletion import deletion_inventory
from people.models import Person
from socialmedia.models import SherlockReview, SherlockSiteResult
from ui.forms import SignedRevisionForm


class PersonForm(SignedRevisionForm):
    revision_salt = "people.edit-revision"
    stale_message = (
        "This person has newer saved details. Review them below before "
        "saving your proposed changes."
    )

    class Meta:
        model = Person
        fields = (
            "first_name",
            "last_name",
            "phone_number",
            "email",
            "address",
        )
        widgets = {
            "first_name": forms.TextInput(attrs={"autocomplete": "off"}),
            "last_name": forms.TextInput(attrs={"autocomplete": "off"}),
            "phone_number": forms.TextInput(attrs={"inputmode": "tel"}),
            "address": forms.Textarea(attrs={"rows": 3}),
        }
        help_texts = {
            "phone_number": "Preserve the source's formatting and extensions.",
        }


class PersonDeleteForm(forms.Form):
    revision = forms.CharField(widget=forms.HiddenInput)
    confirm = forms.BooleanField(
        label="I understand this permanently deletes this person record."
    )

    def __init__(self, *args, person, **kwargs):
        super().__init__(*args, **kwargs)
        reviews = SherlockReview.objects.filter(
            candidate__person=person, scan__person=person
        )
        results = SherlockSiteResult.objects.filter(scan__person=person)
        self.counts, self.initial["revision"] = deletion_inventory(
            "people.delete",
            (
                person.pk,
                person.updated_at,
                person.first_name,
                person.last_name,
                person.email,
                person.phone_number,
                person.address,
                person.notes,
            ),
            (
                ("accounts", person.social_accounts, ("updated_at",)),
                ("places", person.points_of_interest, ("updated_at",)),
                ("scans", person.sherlock_scans, ("status",)),
                (
                    "profiles",
                    person.sherlock_candidates,
                    ("status", "social_account_id"),
                ),
                ("results", results, ("status",)),
                ("reviews", reviews, ("decision", "evidence_id")),
            ),
        )
        self.stale = False
        if self.is_bound and not self.data.get("revision"):
            self.data = self.data.copy()
            self.data.pop("confirm", None)
            self.data["revision"] = self.initial["revision"]

    def clean_revision(self):
        value = self.cleaned_data["revision"]
        if not constant_time_compare(value, self.initial["revision"]):
            self.stale = True
            self.data = self.data.copy()
            self.data["revision"] = self.initial["revision"]
            self.data.pop("confirm", None)
            raise forms.ValidationError(
                "This person or the records to remove have changed. "
                "Review the current details and confirm again."
            )
        return value
