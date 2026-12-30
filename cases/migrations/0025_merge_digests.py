"""Join the digest subscription and earlier case branches in the local preview."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("cases", "0023_in_product_digests"),
        ("cases", "0024_merge_access_and_follow_ups"),
    ]

    operations = []
