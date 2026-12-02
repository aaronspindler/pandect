from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0056_chat_match_exact_span")]

    operations = [
        migrations.AddField(
            model_name="caseanalysisbatch",
            name="source_checkpoint",
            field=models.JSONField(editable=False, null=True),
        ),
        migrations.RunSQL(
            """
            UPDATE core_caseanalysisbatch
               SET source_checkpoint = scope -> '_cursor',
                   scope = scope - '_cursor'
             WHERE jsonb_typeof(scope) = 'object' AND scope ? '_cursor'
            """,
            """
            UPDATE core_caseanalysisbatch
               SET scope = scope || jsonb_build_object('_cursor', source_checkpoint)
             WHERE source_checkpoint IS NOT NULL
            """,
        ),
    ]
