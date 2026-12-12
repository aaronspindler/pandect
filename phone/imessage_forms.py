"""Explicit source time and participant choices for one message conversation."""

import re
from uuid import UUID, uuid4, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django import forms
from django.core.paginator import Paginator
from django.db.models import Q
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.text import Truncator

from core.evidence.forms import validate_file
from document.models import DocumentEvidence
from people.choices import record_labels
from people.models import Person
from phone.message_csv import import_file_limit

CREATE_PERSON = "create"


class _RetainedExportField(forms.ModelChoiceField):
    def label_from_instance(self, document):
        details = [Truncator(document.title).chars(60)]
        if document.original_filename != document.title:
            details.append(Truncator(document.original_filename).chars(60))
        if document.source:
            details.append(Truncator(document.source).chars(40))
        retained = date_format(timezone.localdate(document.created_at), "j M Y")
        details.extend((f"Added {retained}", str(document.pk)[:8]))
        return " · ".join(details)


class IMessageUploadForm(forms.Form):
    submission_id = forms.UUIDField(initial=uuid4, widget=forms.HiddenInput)
    file = forms.FileField(
        required=False,
        label="Message CSV",
        help_text="Use a supported iMessage or WhatsApp CSV export.",
        error_messages={"required": "Choose a CSV."},
        widget=forms.ClearableFileInput(attrs={"accept": ".csv,text/csv"}),
    )
    document = _RetainedExportField(
        queryset=DocumentEvidence.objects.none(),
        required=False,
        label="Retained CSV",
        empty_label="Choose a retained document",
    )
    title = forms.CharField(required=False, max_length=255, label="New CSV title")
    source = forms.CharField(
        required=False, max_length=255, label="New CSV source name or citation"
    )
    timezone = forms.CharField(
        max_length=64,
        label="Export timezone",
        widget=forms.TextInput(attrs={"list": "timezones"}),
        help_text=(
            "Confirm the timezone used for Message Date in this export, "
            "such as America/Toronto."
        ),
    )
    confirm_timezone = forms.BooleanField(
        label="I confirm this is the export's timezone"
    )
    start_date = forms.DateField(
        required=False,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    end_date = forms.DateField(
        required=False,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    def __init__(self, *args, case, source_format="csv", filters=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.source_label = source_format.upper()
        if source_format == "html":
            self.fields["file"].label = "Conversation HTML"
            self.fields[
                "file"
            ].help_text = (
                "Choose a conversation HTML export. Supply attachments during review."
            )
            self.fields["file"].widget.attrs["accept"] = ".html,.htm,text/html"
            self.fields["file"].error_messages["required"] = (
                "Choose a conversation HTML file."
            )
            self.fields["document"].label = "Retained HTML"
            self.fields["title"].label = "New HTML title"
            self.fields["source"].label = "New HTML source name or citation"
        documents = DocumentEvidence.objects.filter(case=case, is_archived=False)
        self.has_retained_documents = documents.exists()
        self.fields["file"].required = not self.has_retained_documents
        filters = filters or {}
        self.document_query = filters.get("document_query", "")[:200].strip()
        self.other_files = filters.get("other_files") == "1"
        candidates = documents
        if not self.other_files:
            if source_format == "html":
                candidates = candidates.filter(
                    Q(original_filename__iendswith=".html")
                    | Q(original_filename__iendswith=".htm")
                )
            else:
                candidates = candidates.filter(original_filename__iendswith=".csv")
        if self.document_query:
            candidates = candidates.filter(
                Q(title__icontains=self.document_query)
                | Q(original_filename__icontains=self.document_query)
                | Q(source__icontains=self.document_query)
            )
        self.document_page = Paginator(
            candidates.order_by("-created_at", "pk"), 25
        ).get_page(filters.get("document_page"))
        choices = Q(pk__in=self.document_page.object_list.values("pk"))
        # A selected export can have an unusual name or move to a later page.
        if selected := self["document"].value():
            try:
                choices |= Q(pk=UUID(str(selected)))
            except ValueError:
                pass
        self.fields["document"].queryset = documents.filter(choices).order_by(
            "-created_at", "pk"
        )

    def clean_file(self):
        original = validate_file(self.cleaned_data.get("file"))
        if original and not original.size:
            raise forms.ValidationError(f"Choose a nonempty {self.source_label} file.")
        if original and original.size > import_file_limit():
            raise forms.ValidationError(
                f"Choose a {self.source_label} file within the import size limit."
            )
        return original

    def clean_document(self):
        document = self.cleaned_data.get("document")
        if document and document.byte_size > import_file_limit():
            raise forms.ValidationError(
                f"Choose a {self.source_label} file within the import size limit."
            )
        return document

    def clean_timezone(self):
        value = self.cleaned_data["timezone"]
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError, ValueError:
            raise forms.ValidationError(
                "Enter an IANA timezone, such as America/Toronto."
            ) from None
        return value

    def clean(self):
        data = super().clean()
        if (
            not self.has_error("file")
            and not self.has_error("document")
            and bool(data.get("file")) == bool(data.get("document"))
        ):
            self.add_error(
                None,
                f"Upload one {self.source_label} or choose one retained document.",
            )
        if data.get("document") and (data.get("title") or data.get("source")):
            self.add_error(None, "Title and source details apply only to a new upload.")
        if (
            data.get("start_date")
            and data.get("end_date")
            and data["end_date"] < data["start_date"]
        ):
            self.add_error(
                "end_date", "The end date must be on or after the start date."
            )
        return data


class _PersonChoiceField(forms.ModelChoiceField):
    def to_python(self, value):
        if value == CREATE_PERSON:
            return value
        return super().to_python(value)


class IMessagePersonForm(forms.Form):
    detail_fields = ("first_name", "last_name", "phone_number", "email")

    person = _PersonChoiceField(
        queryset=Person.objects.none(),
        label="Person",
        empty_label="Choose a person",
        widget=forms.Select(attrs={"data-imessage-create": CREATE_PERSON}),
    )
    first_name = forms.CharField(required=False, max_length=150)
    last_name = forms.CharField(required=False, max_length=150)
    phone_number = forms.CharField(
        required=False,
        max_length=64,
        help_text="Optional when a name or email identifies the person record.",
        widget=forms.TextInput(attrs={"inputmode": "tel"}),
    )
    # A draft email must not block native submission when picking an existing person.
    email = forms.EmailField(
        required=False,
        max_length=254,
        widget=forms.TextInput(attrs={"inputmode": "email"}),
    )

    @classmethod
    def person_labels(cls, case):
        return record_labels(Person.objects.filter(case=case).only(*cls.detail_fields))

    def __init__(
        self, *args, case, preview, role, sender_identifier="", labels=None, **kwargs
    ):
        self.preview = preview
        self.role = role
        super().__init__(*args, **kwargs)
        field = self.fields["person"]
        field.queryset = Person.objects.filter(case=case)
        if labels is None:
            labels = self.person_labels(case)
        field.choices = [
            ("", field.empty_label),
            *labels.items(),
            (CREATE_PERSON, "Create a person"),
        ]
        if self.is_bound and not self.creating_person:
            self.data = self.data.copy()
            for name in self.detail_fields:
                self.data.pop(self.add_prefix(name), None)
        if not self.is_bound and not labels:
            self.fields["person"].initial = CREATE_PERSON
        if len(sender_identifier) <= 64 and re.fullmatch(
            r"[+\d(). -]+", sender_identifier
        ):
            self.fields["phone_number"].initial = sender_identifier

    def clean(self):
        data = super().clean()
        if data.get("person") == CREATE_PERSON and not any(
            data.get(key) for key in self.detail_fields
        ):
            self.add_error(
                "first_name", "Enter a name, phone number, or email for the new person."
            )
        return data

    @property
    def creating_person(self):
        return self["person"].value() == CREATE_PERSON

    def specification(self):
        person = self.cleaned_data["person"]
        if person != CREATE_PERSON:
            return {"id": str(person.pk), "create": None}
        return {
            "id": str(uuid5(self.preview.pk, self.role)),
            "create": {key: self.cleaned_data[key] for key in self.detail_fields},
        }


class IMessageConfirmForm(forms.Form):
    direct_chat = forms.BooleanField(
        label="I confirm this export is a direct conversation between these two people"
    )
    group_chat = forms.BooleanField(
        label="I confirm this export contains one group conversation"
    )
    confirm = forms.BooleanField(
        label="Import the ready messages with these people and the confirmed timezone",
        help_text=(
            "New people are created only if the message import completes. "
            "Excluded rows stay in the retained source and review."
        ),
    )

    def __init__(self, *args, is_group=False, **kwargs):
        super().__init__(*args, **kwargs)
        del self.fields["direct_chat" if is_group else "group_chat"]
