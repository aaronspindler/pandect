from django.db import migrations, models
from django.db.models.functions import Upper


class Migration(migrations.Migration):
    dependencies = [("phone", "0025_conversation_pair_revision_order")]

    operations = [
        migrations.AddConstraint(
            model_name="callimportsource",
            constraint=models.UniqueConstraint(
                "case", Upper("label"), name="phone_call_source_label_fold"
            ),
        ),
        migrations.RemoveConstraint(
            model_name="callimportsource",
            name="phone_call_import_source_label",
        ),
    ]
