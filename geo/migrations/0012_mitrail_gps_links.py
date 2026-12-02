"""Retain corroborating GPS rows without altering the original observations."""

from importlib import import_module
from uuid import uuid4

import django.core.validators
import django.db.models.deletion
from django.db import migrations, models

change_triggers = import_module("cases.migrations.0004_case_activity").change_triggers


class Migration(migrations.Migration):
    dependencies = [("geo", "0011_trip_address_register_positions")]

    operations = [
        migrations.CreateModel(
            name="VehicleLocationGpsLink",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("source_row", models.PositiveIntegerField()),
                ("observation_sha256", models.CharField(max_length=64)),
                (
                    "latitude",
                    models.DecimalField(
                        max_digits=9,
                        decimal_places=6,
                        validators=[
                            django.core.validators.MinValueValidator(-90),
                            django.core.validators.MaxValueValidator(90),
                        ],
                    ),
                ),
                (
                    "longitude",
                    models.DecimalField(
                        max_digits=9,
                        decimal_places=6,
                        validators=[
                            django.core.validators.MinValueValidator(-180),
                            django.core.validators.MaxValueValidator(180),
                        ],
                    ),
                ),
                ("timezone", models.CharField(max_length=100)),
                (
                    "observation_time_offset_minutes",
                    models.SmallIntegerField(default=0),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "case",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to="cases.case"
                    ),
                ),
                (
                    "document",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="mitrail_gps_links",
                        to="document.documentevidence",
                    ),
                ),
                (
                    "observation",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="mitrail_gps_link",
                        to="geo.vehiclelocationevidence",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("document", "source_row"),
                        name="geo_mitrail_gps_document_row",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(source_row__gte=2),
                        name="geo_mitrail_gps_source_row",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(latitude__gte=-90, latitude__lte=90),
                        name="geo_mitrail_gps_latitude_range",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(longitude__gte=-180, longitude__lte=180),
                        name="geo_mitrail_gps_longitude_range",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(observation_sha256__regex=r"^[0-9a-f]{64}$"),
                        name="geo_mitrail_gps_observation_digest",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            observation_time_offset_minutes__gte=-1440,
                            observation_time_offset_minutes__lte=1440,
                        ),
                        name="geo_mitrail_gps_time_offset_range",
                    ),
                ]
            },
        ),
        *change_triggers(
            "mitrail_gps", ("geo_vehiclelocationgpslink",), ("evidence", "work")
        ),
    ]
