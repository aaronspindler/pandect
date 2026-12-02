from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0059_passage_result_item_index")]

    operations = [
        migrations.AddIndex(
            model_name="analysisreview",
            index=models.Index(
                fields=["result", "item_index", "-created_at", "id"],
                name="analysis_review_latest_item",
            ),
        ),
    ]
