"""Accelerate literal search without rewriting stored evidence or its checksums."""

from django.db import migrations

INDEXES = (
    ("message_body_literal", "phone_textmessageevidence", "body"),
    ("text_body_literal", "text_textevidence", "body"),
    ("extraction_text_literal", "core_extractedpassage", "text"),
)


def check_indexes(apps, schema_editor):
    # A failed concurrent build can leave an invalid relation behind. Never
    # let IF NOT EXISTS turn that interruption into a successful migration.
    with schema_editor.connection.cursor() as cursor:
        for name, table, field in INDEXES:
            cursor.execute(
                """
                SELECT indisvalid, pg_get_indexdef(indexrelid, 1, true), opcname
                FROM pg_index JOIN pg_opclass ON oid = indclass[0]
                WHERE indexrelid = %s::regclass AND indrelid = %s::regclass
                    AND indnkeyatts = 1 AND indpred IS NULL
                """,
                [name, table],
            )
            if cursor.fetchone() != (
                True,
                f"casefold({field} COLLATE pg_unicode_fast)",
                "gin_trgm_ops",
            ):
                raise RuntimeError(
                    f"Check invalid or conflicting index {name} before retrying."
                )


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("core", "0067_search_delivery")]

    # pg_trgm was installed in core.0007. The expression matches exact.fold,
    # including on installations initialized with the libc default collation.
    operations = [
        migrations.RunSQL(
            f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{name}" ON "{table}" USING gin '
            f'(casefold("{field}" COLLATE "pg_unicode_fast") gin_trgm_ops)',
            f'DROP INDEX CONCURRENTLY "{name}"',
        )
        for name, table, field in INDEXES
    ] + [migrations.RunPython(check_indexes, migrations.RunPython.noop)]
