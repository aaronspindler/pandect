import csv
import sqlite3
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from geo.address_register import build_address_register


class Command(BaseCommand):
    help = "Build a local postal lookup index from Statistics Canada Address CSV files."

    def add_arguments(self, parser):
        parser.add_argument("addresses", nargs="+", type=Path)
        parser.add_argument(
            "--release", required=True, help="Release date (YYYY-MM-DD)"
        )
        parser.add_argument("--output", required=True, type=Path)

    def handle(self, *args, **options):
        try:
            count = build_address_register(
                options["addresses"], options["output"], release=options["release"]
            )
        except (OSError, ValueError, csv.Error, sqlite3.Error) as error:
            raise CommandError(str(error)) from error
        self.stdout.write(f"Indexed {count:,} address variants.")
