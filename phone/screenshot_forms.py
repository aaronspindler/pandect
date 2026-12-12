"""Review bounded phone screenshots, case people, and source clocks."""

from datetime import datetime
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django import forms
from django.conf import settings
from django.template.defaultfilters import filesizeformat
from django.urls import Resolver404, get_script_prefix, resolve, reverse

from core.evidence.forms import validate_file
from core.evidence.types import KIND_LABELS
from core.evidence.uploads import screenshot_batch_limit, screenshot_file_limit
from phone.analysis.screenshot_messages import verified_local_datetime
from phone.imessage_forms import CREATE_PERSON, IMessagePersonForm
from phone.screenshot_models import SCREENSHOT_APPS
from phone.screenshot_review import MAX_MESSAGE_BYTES


class _ScreenshotPicker(forms.ClearableFileInput):
    allow_multiple_selected = True


class _ScreenshotsField(forms.FileField):
    def clean(self, data, initial=None):
        files = data or []
        if len(files) > settings.PANDECT_MAX_SCREENSHOT_FILES:
            raise forms.ValidationError("Select fewer screenshots for this import.")
        clean = super().clean
        if not files:
            clean(None)
        files = [validate_file(clean(file)) for file in files]
        if any(file.size > screenshot_file_limit() for file in files):
            raise forms.ValidationError("One screenshot exceeds the per-file limit.")
        if sum(file.size for file in files) > screenshot_batch_limit():
            raise forms.ValidationError(
                "These screenshots exceed the total import limit."
            )
        return files


class ScreenshotUploadForm(forms.Form):
    submission_id = forms.UUIDField(initial=uuid4, widget=forms.HiddenInput)
    app = forms.ChoiceField(
        choices=(("", "Choose a messaging app"), *SCREENSHOT_APPS),
        label="Messaging app",
    )
    files = _ScreenshotsField(
        label="Screenshots",
        widget=_ScreenshotPicker(
            attrs={"accept": "image/png,image/jpeg,.png,.jpg,.jpeg"}
        ),
        error_messages={"required": "Choose one or more screenshots."},
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["files"].help_text = (
            f"Choose up to {settings.PANDECT_MAX_SCREENSHOT_FILES} JPEG or PNG files, "
            f"{filesizeformat(screenshot_file_limit())} each and "
            f"{filesizeformat(screenshot_batch_limit())} total."
        )


class ScreenshotRevisionForm(forms.Form):
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)


class ScreenshotGroupMatchForm(ScreenshotRevisionForm):
    target = forms.UUIDField(widget=forms.HiddenInput)
    proof = forms.CharField(max_length=320, widget=forms.HiddenInput)


class ScreenshotPeopleForm(ScreenshotRevisionForm):
    direct_chat = forms.BooleanField(
        label="I confirm these screenshots show one direct chat between these people"
    )

    def __init__(self, *args, case, review, **kwargs):
        super().__init__(*args, **kwargs)
        self.sides = {
            side: IMessagePersonForm(
                self.data if self.is_bound else None,
                case=case,
                preview=review["run"],
                role=side,
                prefix=side,
                initial={"person": review["people"].get(side) or None},
            )
            for side in ("left", "right")
        }

    def clean(self):
        data = super().clean()
        if not all([form.is_valid() for form in self.sides.values()]):
            raise forms.ValidationError("Check the participant details below.")
        people = {}
        for side, form in self.sides.items():
            person = form.cleaned_data["person"]
            if person == CREATE_PERSON:
                people[side] = {
                    "first_name": form.cleaned_data["first_name"],
                    "last_name": form.cleaned_data["last_name"],
                    "phone": form.cleaned_data["phone_number"],
                    "email": form.cleaned_data["email"],
                }
            else:
                people[side] = str(person.pk)
        if isinstance(people["left"], str) and people["left"] == people["right"]:
            raise forms.ValidationError(
                "Choose two different people for a direct chat."
            )
        data["people"] = people
        return data


class ScreenshotOrderForm(ScreenshotRevisionForm):
    def __init__(self, *args, images, **kwargs):
        super().__init__(*args, **kwargs)
        self.images = {}
        for number, entry in enumerate(images, 1):
            image = entry["image"]
            name = f"position_{number}"
            self.images[name] = image.pk
            self.fields[name] = forms.IntegerField(
                label=f"Position for {image.title}",
                min_value=1,
                max_value=len(images),
                initial=number,
            )

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        order = {data[name]: str(image_id) for name, image_id in self.images.items()}
        if len(order) != len(self.images):
            raise forms.ValidationError("Give each screenshot a different position.")
        data["order"] = [order[position] for position in sorted(order)]
        return data


TIME_KINDS = (
    ("", "No sent time on this row"),
    ("screenshot", "Sent time shown in a screenshot"),
    ("evidence", "Sent time from another item in this case"),
    ("estimated_date", "Estimated date"),
    ("estimated_at", "Estimated date and time"),
)


class ScreenshotMessageForm(ScreenshotRevisionForm):
    text = forms.CharField(
        label="Message text",
        required=False,
        max_length=MAX_MESSAGE_BYTES,
        widget=forms.Textarea(attrs={"rows": 4}),
        strip=False,
    )
    side = forms.ChoiceField(
        label="Sender", choices=(("unknown", "Needs confirmation"),), required=False
    )
    text_confirmed = forms.BooleanField(
        required=False,
        label="I checked the words against the screenshot",
        help_text="Confirm visible text before approving a cropped or unclear message.",
    )
    time_kind = forms.ChoiceField(
        label="Basis for sent time", choices=TIME_KINDS, required=False
    )
    local_datetime = forms.CharField(
        label="Date and time",
        required=False,
        max_length=32,
        widget=forms.DateTimeInput(attrs={"type": "datetime-local", "step": "1"}),
    )
    estimated_date = forms.DateField(
        label="Estimated date",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    time_zone = forms.CharField(
        label="Time zone",
        widget=forms.TextInput(attrs={"list": "timezones"}),
        required=False,
        max_length=64,
        help_text="Use an IANA time zone such as America/Toronto.",
    )
    time_source = forms.CharField(
        label="Link to evidence for the sent time",
        required=False,
        max_length=2048,
        help_text=(
            "Paste an evidence link from this case when using another source. "
            "Leave blank when the sent time is shown in this screenshot."
        ),
    )
    excluded = forms.BooleanField(
        required=False, label="Exclude this message from the import"
    )

    def __init__(self, *args, case, host, row, people, **kwargs):
        self.case = case
        self.host = host
        initial = kwargs.setdefault("initial", {})
        initial.update(
            {
                key: row[key]
                for key in (
                    "text",
                    "side",
                    "text_confirmed",
                    "excluded",
                    "time_kind",
                    "time_zone",
                )
            }
        )
        if row["time_kind"] == "estimated_date":
            initial["estimated_date"] = row["time_value"]
        else:
            initial["local_datetime"] = row["time_value"] or (
                verified_local_datetime(row["local_datetime"], row["time_label"])
                if row.get("local_datetime")
                else ""
            )
        if row["time_source_kind"] and row["time_source_id"]:
            initial["time_source"] = reverse(
                "core:evidence:detail",
                args=(case.pk, row["time_source_kind"], row["time_source_id"]),
            )
        super().__init__(*args, **kwargs)
        self.fields["side"].choices = (
            ("unknown", "Needs confirmation"),
            *(
                (side, label + (f" · {people[side]}" if side in people else ""))
                for side, label in (("left", "Incoming"), ("right", "Outgoing"))
            ),
        )

    def source_reference(self, source):
        try:
            url = urlsplit(source)
            prefix = get_script_prefix()
            if (
                not url.path.startswith(prefix)
                or url.scheme not in ("", "http", "https")
                or (url.netloc and url.netloc.casefold() != self.host.casefold())
            ):
                raise ValueError
            match = resolve("/" + url.path.removeprefix(prefix))
            kind = match.kwargs.get("kind")
            if (
                match.view_name != "core:evidence:detail"
                or match.kwargs.get("case_id") != self.case.pk
                or kind not in KIND_LABELS
            ):
                raise ValueError
        except Resolver404, ValueError:
            self.add_error("time_source", "Enter an evidence link from this case.")
            return "", ""
        return kind, str(match.kwargs["evidence_id"])

    def clean_text(self):
        text = self.cleaned_data["text"]
        if len(text.encode()) > MAX_MESSAGE_BYTES:
            raise forms.ValidationError("Keep the message within the text limit.")
        return text

    def clean(self):
        data = super().clean()
        basis = data.get("time_kind", "")
        value = zone = source_kind = source_id = ""
        if basis == "estimated_date":
            if date := data.get("estimated_date"):
                value = date.isoformat()
            elif not self.has_error("estimated_date"):
                self.add_error("estimated_date", "Enter an estimated date.")
        elif basis in {"estimated_at", "screenshot", "evidence"}:
            entered = data.get("local_datetime", "")
            try:
                moment = datetime.fromisoformat(entered)
                if "T" not in entered or len(entered) < 16 or moment.tzinfo is not None:
                    raise ValueError
            except ValueError:
                self.add_error(
                    "local_datetime", "Enter a date and time from the chosen source."
                )
            else:
                value = moment.isoformat()
            zone = data.get("time_zone", "")
            try:
                ZoneInfo(zone)
            except ValueError, ZoneInfoNotFoundError:
                self.add_error("time_zone", "Enter a valid IANA time zone.")
            source = data.get("time_source", "")
            if basis in {"screenshot", "evidence"} and source:
                source_kind, source_id = self.source_reference(source)
                if basis == "screenshot" and source_kind and source_kind != "image":
                    self.add_error(
                        "time_source", "Choose an image for a screenshot time."
                    )
            elif basis == "evidence":
                self.add_error(
                    "time_source", "Link the case evidence used for this sent time."
                )
        data["message"] = {
            "text": data.get("text", ""),
            "side": data.get("side") or "unknown",
            "text_confirmed": data.get("text_confirmed", False),
            "excluded": data.get("excluded", False),
            "time_kind": basis,
            "time_value": value,
            "time_zone": zone,
            "time_source_kind": source_kind,
            "time_source_id": source_id,
        }
        return data


class ScreenshotMatchForm(ScreenshotRevisionForm):
    decision = forms.ChoiceField(
        label="Overlap decision",
        choices=(
            ("match", "These are the same message"),
            ("separate", "These are separate messages"),
            ("", "Keep this suggestion in review"),
        ),
        required=False,
        widget=forms.RadioSelect,
    )
