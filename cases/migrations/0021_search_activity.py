"""Invalidate a scan on changes to searchable context, independent of UI activity."""

from importlib import import_module

from django.db import migrations, models

change_triggers = import_module("cases.migrations.0004_case_activity").change_triggers


class Migration(migrations.Migration):
    dependencies = [
        ("cases", "0020_search_rebuild"),
        ("geo", "0015_attempt_progress"),
        ("phone", "0033_attempt_progress"),
        ("core", "0068_exact_search_trigrams"),
    ]
    operations = [
        migrations.AddField(
            model_name="caseactivity",
            name="search",
            field=models.BigIntegerField(db_default=0),
        ),
        *change_triggers(
            "search_notes",
            ("core_importantnote",),
            (),
            "changed JOIN core_importantitem i ON i.id = changed.item_id",
            # Additions are counted separately so an annotation can refer to
            # the earlier search it annotates. Edits and removals always fence it.
            on_edit=("search",),
        ),
        # Failed extractions publish no result rows. Their failure changes
        # the coverage shown even for a search with no matching text.
        *change_triggers(
            "search_extraction_failures",
            ("core_analysisrun",),
            ("search",),
            "changed WHERE status = 'failed' AND operation IN "
            "('native_text', 'ocr', 'plate_ocr', 'transcription')",
        ),
        *change_triggers(
            "search_places",
            ("geo_pointofinterest",),
            ("search",),
            "changed JOIN people_person p ON p.id = changed.person_id",
        ),
        *change_triggers(
            "search_trips",
            ("geo_vehicletripstate", "geo_vehicletrip"),
            ("search",),
        ),
        *change_triggers(
            "message_contexts",
            (
                "phone_communicationcontext",
                "phone_screenshotmessagecontext",
                "phone_screenshotmessagesource",
            ),
            ("evidence",),
        ),
    ]
