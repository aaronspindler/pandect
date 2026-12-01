"""Validate inputs from the case transfer workflow."""

from django import forms


class PrepareExportForm(forms.Form):
    inventory = forms.CharField(max_length=2048, widget=forms.HiddenInput)

    def __init__(self, *args, needs_acknowledgment=False, **kwargs):
        super().__init__(*args, **kwargs)
        if needs_acknowledgment:
            self.fields["acknowledged"] = forms.BooleanField(
                label="I reviewed the work that will stay on this installation."
            )


class UploadPackageForm(forms.Form):
    package = forms.FileField(
        widget=forms.FileInput(attrs={"accept": ".pandect"}),
        label="Case package",
    )


class UnlockPackageForm(forms.Form):
    recovery_code = forms.CharField(
        max_length=120,
        label="Recovery code",
        widget=forms.PasswordInput(
            attrs={
                "autocomplete": "off",
                "autocapitalize": "off",
                "spellcheck": "false",
            }
        ),
    )


class ConfirmImportForm(forms.Form):
    digest = forms.CharField(max_length=64, widget=forms.HiddenInput)
    name = forms.CharField(label="Case name", max_length=255)


class AcknowledgeExportForm(forms.Form):
    digest = forms.CharField(max_length=64, widget=forms.HiddenInput)
    acknowledged = forms.BooleanField(
        label="I reviewed the updated list of work that will stay here."
    )
