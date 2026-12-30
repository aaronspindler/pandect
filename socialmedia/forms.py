from django import forms
from django.core.signing import BadSignature, Signer
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from people.choices import set_record_choices
from people.models import Person
from socialmedia.models import SocialAccount
from ui.forms import SignedRevisionForm

REVISION_SALT = "people.social-account-revision"


def social_account_revision(account):
    return Signer(salt=REVISION_SALT).sign(
        f"{account.pk}:{account.updated_at.isoformat()}"
    )


class SocialAccountForm(SignedRevisionForm):
    stale_message = "This social account has newer saved details. Review them below."

    class Meta:
        model = SocialAccount
        fields = ("platform", "username", "source")
        labels = {"source": "Source / citation"}
        help_texts = {
            "platform": "For example, Instagram or Mastodon.",
            "username": "As reported, including any leading @.",
        }
        widgets = {
            "username": forms.TextInput(
                attrs={"autocomplete": "off", "autocapitalize": "none"}
            ),
        }

    @classmethod
    def revision_for(cls, instance):
        return social_account_revision(instance)

    def clean_revision(self):
        revision = self.cleaned_data["revision"]
        message = "Reload this form before saving changes."
        try:
            saved_value = Signer(salt=REVISION_SALT).unsign(revision)
        except BadSignature as error:
            raise forms.ValidationError(message) from error
        account_id, _, updated_at = saved_value.partition(":")
        if account_id != str(self.instance.pk):
            raise forms.ValidationError(message)
        self.stale = updated_at != self.instance.updated_at.isoformat()
        return revision

    def clean(self):
        cleaned = super().clean()
        platform = cleaned.get("platform")
        username = cleaned.get("username")
        if (
            platform
            and username
            and SocialAccount.objects.filter(
                person=self.instance.person, platform=platform, username=username
            )
            .exclude(pk=self.instance.pk)
            .exists()
        ):
            self.add_error("username", "This person already has this social account.")
        return cleaned


class SocialAccountDeleteForm(forms.Form):
    revision = forms.CharField(widget=forms.HiddenInput)
    confirm = forms.BooleanField(
        label="I understand this permanently removes this social account."
    )


class TelegramReviewForm(forms.Form):
    revision = forms.CharField(widget=forms.HiddenInput)
    person = forms.ModelChoiceField(
        label="Related person",
        queryset=Person.objects.none(),
        required=False,
        empty_label="Leave unlinked",
        help_text=(
            "A link records relevance to the person. "
            "It does not establish authorship or ownership."
        ),
    )
    reason = forms.CharField(
        label="Reason for this decision",
        max_length=500,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    confirm = forms.BooleanField(
        label="I checked this entry against the original JSON."
    )

    def __init__(self, data=None, *, actor, capture, row, latest):
        super().__init__(data)
        self.earliest = capture.document.created_at
        if latest:
            self.earliest = max(self.earliest, latest.reviewed_at)
        names = set_record_choices(
            self.fields["person"],
            Person.objects.filter(case_id=capture.case_id).only(
                "first_name", "last_name", "phone_number", "email", "created_at"
            ),
        )
        # Bind the exact occurrence, visible roster and current decision to this reader.
        value = (
            actor.pk,
            capture.case_id,
            capture.pk,
            capture.document.sha256,
            row,
            latest.pk if latest else None,
            names,
        )
        self.initial["revision"] = Signer(salt="telegram-review").signature(str(value))
        self.stale = self.is_bound and not constant_time_compare(
            self.data.get("revision", ""), self.initial["revision"]
        )
        if self.stale:
            self.data = self.data.copy()
            self.data["revision"] = self.initial["revision"]
            self.data.pop("confirm", None)

    def clean(self):
        data = super().clean()
        if self.stale:
            raise forms.ValidationError(
                "Review the latest decision, source and people before saving again."
            )
        person = data.get("person")
        # Record exactly the instant checked under the write lock.
        self.reviewed_at = timezone.now()
        if self.reviewed_at < self.earliest or (
            person and self.reviewed_at < person.created_at
        ):
            raise forms.ValidationError(
                "A record is dated ahead of the server clock. Ask the operator "
                "to check the time before saving again."
            )
        return data
