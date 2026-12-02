from django.db import migrations, models
from django.db.models.functions import Length


class Migration(migrations.Migration):
    dependencies = [("core", "0055_chat_source_pending_order")]

    operations = [
        migrations.AddConstraint(
            model_name="chatmatch",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    end__gt=models.F("start"),
                    end=models.F("start") + Length("quote"),
                ),
                name="chat_match_exact_span",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="chatmatch",
            name="chat_match_range",
        ),
    ]
