from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0060_analysis_review_latest_item")]

    operations = [
        migrations.AddIndex(
            model_name="hostedsearchitem",
            index=models.Index(
                fields=["id"],
                condition=models.Q(status="delete"),
                name="hosted_pending_delete",
            ),
        ),
    ]
