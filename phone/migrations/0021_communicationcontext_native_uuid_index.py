from django.db import migrations, models
from django.db.models.functions import Lower


class Migration(migrations.Migration):
    dependencies = [("phone", "0020_html_staged_images")]

    operations = [
        migrations.AddIndex(
            model_name="communicationcontext",
            index=models.Index(
                "case", Lower("native_message_id"), name="communication_case_id_fold"
            ),
        ),
    ]
