from django.db import migrations, models
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast


def preserve_automatic_message_leads(apps, schema_editor):
    Case = apps.get_model("cases", "Case")
    Case.objects.using(schema_editor.connection.alias).alias(
        approved_owner=KeyTextTransform("approved_by", "external_analysis_approval")
    ).filter(
        approved_owner=Cast("owner_id", models.TextField()),
        external_ai_enabled=True,
        external_analysis_approval__grants__contains=[
            {"scope": {"use": "message_leads"}}
        ],
    ).update(automatic_message_leads_enabled=True)


class Migration(migrations.Migration):
    dependencies = [("cases", "0018_pending_invitation_match_index")]

    operations = [
        migrations.AddField(
            model_name="case",
            name="automatic_message_leads_enabled",
            field=models.BooleanField(default=False, db_default=False, editable=False),
        ),
        migrations.RunPython(
            preserve_automatic_message_leads, migrations.RunPython.noop
        ),
        migrations.AlterField(
            model_name="case",
            name="external_ai_enabled",
            field=models.BooleanField(default=True, db_default=True, editable=False),
        ),
    ]
