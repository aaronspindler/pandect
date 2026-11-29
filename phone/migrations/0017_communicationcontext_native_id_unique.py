from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("phone", "0016_screenshotimportreview_screenshotmessagecontext_and_more"),
    ]

    operations = [
        migrations.RemoveIndex(
            model_name="communicationcontext", name="communication_case_native_id"
        ),
        migrations.AddIndex(
            model_name="communicationcontext",
            index=models.Index(
                fields=["case", "native_message_id"],
                name="communication_case_native_id",
            ),
        ),
        migrations.AddField(
            model_name="communicationcontext",
            name="native_id_unique",
            field=models.BooleanField(editable=False, null=True),
        ),
    ]
