from django.db import migrations, models
from django.db.models.functions import Upper


class Migration(migrations.Migration):
    dependencies = [("cases", "0017_case_deletion_work")]

    operations = [
        migrations.AddIndex(
            model_name="caseinvitation",
            index=models.Index(
                Upper("email"),
                models.F("case"),
                condition=models.Q(accepted_at__isnull=True, revoked_at__isnull=True),
                name="cases_pending_email_match",
            ),
        ),
    ]
