"""Private originals supplied for an HTML conversation review."""

from uuid import uuid4

from django.conf import settings
from django.db import models, router

from core.storage import new_file_save, original_upload_path


class MessageImportFile(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey("cases.Case", on_delete=models.CASCADE)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    preview = models.ForeignKey("core.AnalysisRun", on_delete=models.CASCADE)
    source_document = models.ForeignKey(
        "document.DocumentEvidence", on_delete=models.CASCADE
    )
    relative_path = models.CharField(max_length=1024)
    file = models.FileField(upload_to=original_upload_path, max_length=500)
    original_filename = models.CharField(max_length=255)
    byte_size = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("preview", "relative_path"), name="phone_import_file_path"
            )
        ]

    def __str__(self):
        return f"Attachment supplied for review {self.preview_id}"

    def save(self, *, using=None, **kwargs):
        using = using or router.db_for_write(type(self), instance=self)
        with new_file_save(self.file, using=using):
            return super().save(using=using, **kwargs)
