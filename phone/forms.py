from uuid import uuid4

from django import forms
from django.conf import settings
from django.template.defaultfilters import filesizeformat
from django.utils.formats import date_format

from core.evidence.forms import EvidenceForm, validate_file, validate_text
from people.choices import record_labels, set_record_choices
from ui.forms import localize_datetime_labels


class ConversationDayForm(forms.Form):
    day = forms.DateField(input_formats=["%Y-%m-%d"], widget=forms.Select)

    def set_days(self, days):
        self.has_dates = bool(days)
        self.fields["day"].widget.choices = [
            ("", "Choose a date"),
            *((day.isoformat(), date_format(day, "j M Y")) for day in days),
        ]


class ConversationSearchForm(forms.Form):
    q = forms.CharField(
        label="Search messages",
        max_length=200,
        required=False,
        help_text="Literal text in this conversation",
        widget=forms.SearchInput,
    )


class VoiceNoteForm(forms.Form):
    sender = forms.ChoiceField(label="Sender and recipient")
    occurred_at = forms.DateTimeField(
        label="Sent at (UTC)",
        required=False,
        widget=forms.DateTimeInput(attrs={"type": "datetime-local", "step": "1"}),
        help_text="Leave blank if the sent time is unknown.",
    )
    file = forms.FileField(label="Original recording")
    submission_id = forms.UUIDField(initial=uuid4, widget=forms.HiddenInput)

    def __init__(self, *args, first, second, **kwargs):
        super().__init__(*args, **kwargs)
        labels = record_labels([first, second])
        first_label, second_label = labels[str(first.pk)], labels[str(second.pk)]
        self.fields["sender"].choices = (
            ("", "Choose who sent the voice note"),
            (str(first.pk), f"{first_label} to {second_label}"),
            (str(second.pk), f"{second_label} to {first_label}"),
        )
        self.fields["file"].help_text = (
            f"Up to {filesizeformat(settings.PANDECT_MAX_FILE_BYTES)}. "
            "Supported WAV and M4A recordings play here. "
            "Other formats can be downloaded."
        )
        localize_datetime_labels(self)

    def clean_file(self):
        return validate_file(self.cleaned_data["file"])


class CommunicationEvidenceForm(EvidenceForm):
    def configure_original_fields(self, kind):
        if self.instance._state.adding:
            self.fields["submission_id"].required = True
            for name in ("sender", "recipient"):
                self.fields[name].required = True
                set_record_choices(
                    self.fields[name],
                    self.fields[name].queryset.filter(case_id=self.instance.case_id),
                )
                self.fields[name].help_text = (
                    "Choose a person in this case. This reports an association, "
                    "not verified identity."
                )
            self.fields["occurred_at"].label = (
                "Sent at (UTC)" if kind == "text-message" else "Call started at (UTC)"
            )
            self.fields["occurred_at"].widget = forms.DateTimeInput(
                attrs={"type": "datetime-local", "step": "1"},
                format="%Y-%m-%dT%H:%M:%S",
            )
            self.fields[
                "occurred_at"
            ].help_text = "Time reported by the source; leave blank if unknown."
            if kind == "text-message":
                self.fields["body"].label = "Original message"
                self.fields["body"].required = True
            else:
                if "file" in self.fields:
                    self.fields["file"].label = "Audio file"
                    self.fields["file"].help_text += (
                        " The original recording is retained without verification "
                        "of its format. Later recordings are new attachments."
                    )
                    transcript = self.fields["transcript"]
                    transcript.help_text += (
                        f" Up to {filesizeformat(settings.PANDECT_MAX_TEXT_BYTES)}."
                    )
                    transcript.widget.attrs["rows"] = 12
                self.fields["duration"].help_text = (
                    "Reported duration, such as 00:01:30. "
                    "Leave blank if unknown; zero is valid."
                )


class CallContentForm(forms.Form):
    transcript = forms.CharField(
        required=False,
        strip=False,
        widget=forms.Textarea(attrs={"rows": 12, "spellcheck": "false"}),
        help_text=(
            "Supplied transcript, retained as entered. "
            "Later corrections are additional attachments."
        ),
    )
    file = forms.FileField(
        required=False,
        label="Audio file",
        help_text="The recording format is declared by the uploader.",
    )

    def clean_transcript(self):
        return validate_text(self.cleaned_data["transcript"])

    def clean_file(self):
        return validate_file(self.cleaned_data["file"])


class CallAttachmentForm(CallContentForm):
    submission_id = forms.UUIDField(initial=uuid4, widget=forms.HiddenInput)

    def clean(self):
        cleaned = super().clean()
        if (
            not self.errors
            and not cleaned.get("transcript")
            and not cleaned.get("file")
        ):
            raise forms.ValidationError("Supply a transcript, an audio file, or both.")
        return cleaned


class TextMessageEvidenceForm(CommunicationEvidenceForm):
    kind_label = "Text message"
    original_fields = ("sender", "recipient", "occurred_at", "body")
    type_fields = ()


class PhoneCallEvidenceForm(CommunicationEvidenceForm, CallContentForm):
    kind_label = "Phone call"
    original_fields = ("sender", "recipient", "occurred_at", "duration")
    type_fields = ()


class FaceTimeEvidenceForm(CommunicationEvidenceForm, CallContentForm):
    kind_label = "FaceTime"
    original_fields = ("sender", "recipient", "occurred_at", "duration")
    type_fields = ()
