from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("core", "0051_supersede_search_refresh")]

    operations = [
        migrations.RemoveIndex(
            model_name="chatturn",
            name="chat_completed_topics",
        ),
    ]
