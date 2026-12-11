from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("phone", "0030_instagram_evidence")]

    operations = [
        # Repair databases that applied 0030 before it kept the default.
        migrations.RunSQL(
            "ALTER TABLE phone_conversationdeletion "
            "ALTER COLUMN target_kind SET DEFAULT ''",
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
