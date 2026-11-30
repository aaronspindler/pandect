import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

import core.storage


class Migration(migrations.Migration):
    dependencies = [
        ("phone", "0019_message_image_attachments"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name="MessageImportFile",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                (
                    "uploaded_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                ("relative_path", models.CharField(max_length=1024)),
                (
                    "file",
                    models.FileField(
                        max_length=500, upload_to=core.storage.original_upload_path
                    ),
                ),
                ("original_filename", models.CharField(max_length=255)),
                ("byte_size", models.PositiveBigIntegerField()),
                ("sha256", models.CharField(max_length=64)),
                (
                    "case",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to="cases.case"
                    ),
                ),
                (
                    "preview",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        to="core.analysisrun",
                    ),
                ),
                (
                    "source_document",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        to="document.documentevidence",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("preview", "relative_path"),
                        name="phone_import_file_path",
                    )
                ]
            },
        )
    ]
