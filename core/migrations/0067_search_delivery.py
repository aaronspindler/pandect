import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0066_hosted_search_r2_source"),
        ("cases", "0020_search_rebuild"),
    ]

    operations = [
        migrations.AddField(
            model_name="hostedsearchindex",
            name="cleanup_requested",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.AddField(
            model_name="hostedsearchitem",
            name="upload_failures",
            field=models.PositiveSmallIntegerField(db_default=0, default=0),
        ),
        migrations.AddField(
            model_name="hostedsearchitem",
            name="upload_retry_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="hostedsearchindex",
            name="progressed_at",
            field=models.DateTimeField(editable=False, null=True),
        ),
        migrations.AddField(
            model_name="hostedsearchsource",
            name="group_leader",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="group_members",
                to="core.hostedsearchsource",
            ),
        ),
    ]
