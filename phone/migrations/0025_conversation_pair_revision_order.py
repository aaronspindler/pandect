from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("phone", "0024_screenshot_source_clock_index")]

    operations = [
        migrations.AddConstraint(
            model_name="conversationpairrevision",
            constraint=models.CheckConstraint(
                condition=models.Q(first_person_id__lte=models.F("second_person_id")),
                name="phone_pair_revision_order",
            ),
        ),
    ]
