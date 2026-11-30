from uuid import uuid4

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("image", "0003_scoped_submissions"),
        ("phone", "0018_daily_report_activity"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="textmessageevidence", name="message_body_present"
        ),
        migrations.AddField(
            model_name="textmessageevidence",
            name="image_source_anchor",
            field=models.UUIDField(editable=False, null=True),
        ),
        migrations.AlterField(
            model_name="textmessageevidence",
            name="body",
            field=models.TextField(blank=True),
        ),
        migrations.AddConstraint(
            model_name="textmessageevidence",
            constraint=models.CheckConstraint(
                condition=(
                    (~models.Q(body="") & models.Q(image_source_anchor__isnull=True))
                    | models.Q(body="", image_source_anchor__isnull=False)
                ),
                name="message_text_or_image_source",
            ),
        ),
        migrations.CreateModel(
            name="MessageImageAttachment",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                (
                    "context",
                    models.ForeignKey(
                        on_delete=models.CASCADE,
                        related_name="image_attachments",
                        to="phone.communicationcontext",
                    ),
                ),
                (
                    "image",
                    models.ForeignKey(
                        on_delete=models.CASCADE,
                        related_name="message_attachments",
                        to="image.imageevidence",
                    ),
                ),
                ("part", models.PositiveIntegerField()),
                ("path", models.TextField()),
                (
                    "kind",
                    models.CharField(
                        choices=[("photo", "Photo"), ("sticker", "Sticker")],
                        max_length=8,
                    ),
                ),
            ],
            options={
                "ordering": ("context_id", "part"),
                "constraints": [
                    models.UniqueConstraint(
                        fields=("context", "part"), name="message_image_part_once"
                    ),
                ],
            },
        ),
    ]
