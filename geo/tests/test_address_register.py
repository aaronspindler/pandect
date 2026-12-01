import csv
import sqlite3
from contextlib import closing
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings

from geo.address_register import (
    address_register_revision,
    civic_address,
    lookup_address,
    normalize_postal_code,
    parse_civic_address,
)


class AddressRegisterTests(SimpleTestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.source = Path(directory) / "addresses.csv"
        self.locations = Path(directory) / "locations.csv"
        self.index = Path(directory) / "address-register.sqlite3"
        self.release = "2026-06-26"
        self.address = {
            "LOC_GUID": str(uuid4()),
            "ADDR_GUID": str(uuid4()),
            "APT_NO_LABEL": "",
            "CIVIC_NO": "123",
            "CIVIC_NO_SUFFIX": "",
            "OFFICIAL_STREET_NAME": "Sample",
            "OFFICIAL_STREET_TYPE": "RD",
            "OFFICIAL_STREET_DIR": "N",
            "PROV_CODE": "35",
            "CSD_ENG_NAME": "Sample Township",
            "CSD_FRE_NAME": "Sample Township",
            "MAIL_STREET_NAME": "Sample",
            "MAIL_STREET_TYPE": "RD",
            "MAIL_STREET_DIR": "N",
            "MAIL_MUN_NAME": "Sample Postal Town",
            "MAIL_PROV_ABVN": "ON",
            "MAIL_POSTAL_CODE": "K1A0A1",
            "BG_X": "1234567",
        }
        self.location = {
            "LOC_GUID": self.address["LOC_GUID"],
            "BG_LATITUDE": "45.1",
            "BG_LONGITUDE": "-75.1",
            "BF_REPPOINT_LATITUDE": "45.2",
            "BF_REPPOINT_LONGITUDE": "-75.2",
        }
        self.enterContext(
            override_settings(PANDECT_ADDRESS_REGISTER_PATH=str(self.index))
        )

    def build(self, *rows, locations=()):
        with self.source.open("w", encoding="utf-8-sig", newline="") as source:
            writer = csv.DictWriter(source, fieldnames=self.address)
            writer.writeheader()
            writer.writerows(rows)
        location_args = []
        if locations:
            with self.locations.open("w", encoding="utf-8-sig", newline="") as source:
                writer = csv.DictWriter(source, fieldnames=self.location)
                writer.writeheader()
                writer.writerows(locations)
            location_args = ["--locations", str(self.locations)]
        call_command(
            "build_address_register",
            str(self.source),
            *location_args,
            output=self.index,
            release=self.release,
            stdout=StringIO(),
        )

    def lookup(self, original):
        return lookup_address(parse_civic_address(original))

    def test_builds_a_readable_register_for_civic_and_mailing_addresses(self):
        self.build(self.address, self.address)
        original = (
            "123 Sample Road North, Sample Township, Ontario, CAN, K1B 0B2 [Stale]"
        )
        result = self.lookup(original)
        self.assertEqual(result.status, "matched")
        self.assertEqual(result.release, self.release)
        self.assertEqual(result.revision, address_register_revision())
        self.assertEqual(result.reference, self.address["ADDR_GUID"])
        self.assertEqual(result.postal_code, "K1A 0A1")
        self.assertEqual(
            result.query, "123 sample road n, sample township, ON, CAN, K1A 0A1"
        )
        self.assertIn(
            "Statistics Canada, National Address Register, 2026-06-26",
            result.attribution,
        )
        mailing = self.lookup(
            "123 Sample Rd. N., Sample Postal Town, ON K1A 0A1, Canada"
        )
        self.assertEqual(mailing.status, "matched")
        self.assertEqual(mailing.reference, result.reference)
        self.assertEqual(
            self.lookup("123 Sample Rd S, Sample Township, ON").status, "no_match"
        )

    def test_compares_civic_and_mailing_street_and_municipality_as_complete_variants(
        self,
    ):
        self.build(self.address | {"MAIL_STREET_NAME": "Postal Example"})
        self.assertEqual(
            self.lookup("123 Postal Example Rd N, Sample Postal Town, ON").status,
            "matched",
        )
        self.assertEqual(
            self.lookup("123 Postal Example Rd N, Sample Township, ON").status,
            "no_match",
        )

    def test_omitting_a_unit_does_not_select_a_building_unit(self):
        self.build(
            self.address,
            self.address
            | {"APT_NO_LABEL": "12", "ADDR_GUID": str(uuid4()), "MAIL_POSTAL_CODE": ""},
            self.address | {"APT_NO_LABEL": "13", "ADDR_GUID": str(uuid4())},
        )
        self.assertEqual(
            self.lookup("123 Sample Rd N, Sample Township, ON").status, "ambiguous"
        )
        self.assertEqual(
            self.lookup("12-123 Sample Rd N, Sample Township, ON").status, "no_match"
        )
        self.assertEqual(
            self.lookup("13-123 Sample Rd N, Sample Township, ON").status, "matched"
        )
        self.assertEqual(
            self.lookup("14-123 Sample Rd N, Sample Township, ON").status, "no_match"
        )

    def test_unique_requires_one_reference_even_when_postal_codes_agree(self):
        self.build(self.address, self.address | {"ADDR_GUID": str(uuid4())})
        result = self.lookup("123 Sample Rd N, Sample Township, ON")
        self.assertEqual(result.status, "ambiguous")
        self.assertEqual(result.postal_code, "")
        self.assertEqual(result.query, "")

    def test_building_coordinates_join_by_location_as_a_separate_reference(self):
        self.build(self.address)
        previous = address_register_revision()
        self.build(self.address, locations=[self.location, self.location])
        result = self.lookup("123 Sample Rd N, Sample Postal Town, ON")
        self.assertNotEqual(result.revision, previous)
        self.assertEqual(result.status, "matched")
        self.assertEqual(result.postal_code, "K1A 0A1")
        self.assertEqual(result.reference, self.address["ADDR_GUID"])
        self.assertEqual(result.location_reference, self.location["LOC_GUID"])
        self.assertEqual((result.latitude, result.longitude), (45.1, -75.1))

    def test_coordinate_can_be_retained_when_the_postal_code_is_missing(self):
        self.build(self.address | {"MAIL_POSTAL_CODE": ""}, locations=[self.location])
        result = self.lookup("123 Sample Rd N, Sample Township, ON")
        self.assertEqual(result.status, "no_match")
        self.assertEqual(result.reference, self.address["ADDR_GUID"])
        self.assertEqual(result.location_reference, self.location["LOC_GUID"])
        self.assertEqual((result.latitude, result.longitude), (45.1, -75.1))
        self.assertEqual(result.query, "")

    def test_all_matching_units_must_share_the_building_point(self):
        first_unit = self.address | {"APT_NO_LABEL": "1"}
        second_unit = self.address | {"APT_NO_LABEL": "2", "ADDR_GUID": str(uuid4())}
        self.build(first_unit, second_unit, locations=[self.location])
        result = self.lookup("123 Sample Rd N, Sample Township, ON")
        self.assertEqual(result.status, "ambiguous")
        self.assertEqual(result.location_reference, self.location["LOC_GUID"])
        self.assertEqual(result.query, "")

        other_location = self.location | {"LOC_GUID": str(uuid4())}
        self.build(
            first_unit,
            second_unit | {"LOC_GUID": other_location["LOC_GUID"]},
            locations=[self.location, other_location],
        )
        result = self.lookup("123 Sample Rd N, Sample Township, ON")
        self.assertEqual(result.status, "ambiguous")
        self.assertIsNone(result.location_reference)
        self.assertEqual(
            self.lookup("1-123 Sample Rd N, Sample Township, ON").location_reference,
            self.location["LOC_GUID"],
        )

    def test_blank_or_conflicting_locations_cannot_supply_a_point(self):
        blockface_only = self.location | {"BG_LATITUDE": "", "BG_LONGITUDE": ""}
        other_location = self.location | {"LOC_GUID": str(uuid4())}
        self.build(
            self.address,
            self.address | {"CIVIC_NO": "456", "LOC_GUID": other_location["LOC_GUID"]},
            locations=[blockface_only, other_location],
        )
        result = self.lookup("123 Sample Rd N, Sample Township, ON")
        self.assertEqual(result.status, "matched")
        self.assertIsNone(result.location_reference)
        self.assertIsNone(result.latitude)

        self.build(
            self.address,
            self.address | {"CIVIC_NO": "456", "LOC_GUID": other_location["LOC_GUID"]},
            locations=[
                self.location,
                other_location,
                self.location | {"BG_LATITUDE": "50"},
            ],
        )
        self.assertIsNone(
            self.lookup("123 Sample Rd N, Sample Township, ON").location_reference
        )

    def test_conflicting_building_ids_preserve_an_agreed_postal_record(self):
        other_location = self.location | {"LOC_GUID": str(uuid4())}
        self.build(
            self.address,
            self.address | {"LOC_GUID": other_location["LOC_GUID"]},
            self.address,
            self.address | {"CIVIC_NO": "456", "ADDR_GUID": str(uuid4())},
            locations=[self.location, other_location],
        )
        result = self.lookup("123 Sample Rd N, Sample Township, ON")
        self.assertEqual(result.status, "matched")
        self.assertEqual(result.postal_code, "K1A 0A1")
        self.assertIsNone(result.location_reference)

    def test_existing_postal_only_index_is_readable(self):
        revision = uuid4().hex
        with closing(sqlite3.connect(self.index)) as database, database:
            database.executescript("""
                CREATE TABLE metadata (version INTEGER, release TEXT, revision TEXT);
                CREATE TABLE address (number TEXT, street TEXT, municipality TEXT,
                    province TEXT, unit TEXT, reference TEXT, postal TEXT);
                """)
            database.execute(
                "INSERT INTO metadata VALUES (1, ?, ?)", (self.release, revision)
            )
            database.execute(
                "INSERT INTO address VALUES ('123', 'sample road n', "
                "'sample township', 'ON', '', ?, 'K1A 0A1')",
                (self.address["ADDR_GUID"],),
            )
        result = self.lookup("123 Sample Rd N, Sample Township, ON")
        self.assertEqual(result.status, "matched")
        self.assertEqual(result.postal_code, "K1A 0A1")
        self.assertEqual(result.revision, revision)
        self.assertIsNone(result.location_reference)

    def test_invalid_or_unjoined_location_input_retains_the_previous_index(self):
        self.build(self.address)
        previous = address_register_revision()
        with self.assertRaisesMessage(CommandError, "Invalid location record"):
            self.build(self.address, locations=[self.location | {"BG_LATITUDE": "nan"}])
        with self.assertRaisesMessage(
            CommandError, "No address records link to usable building coordinates"
        ):
            self.build(
                self.address, locations=[self.location | {"LOC_GUID": str(uuid4())}]
            )
        self.assertEqual(address_register_revision(), previous)

    def test_unsupported_unit_still_counts_when_the_original_has_no_unit(self):
        self.build(
            self.address,
            self.address | {"APT_NO_LABEL": "Suite A/B", "ADDR_GUID": str(uuid4())},
        )
        result = self.lookup("123 Sample Rd N, Sample Township, ON")
        self.assertEqual(result.status, "ambiguous")

    def test_recognizes_french_street_prefix_and_civic_suffix(self):
        self.build(
            self.address
            | {
                "CIVIC_NO_SUFFIX": "A",
                "OFFICIAL_STREET_NAME": "Échantillon",
                "OFFICIAL_STREET_TYPE": "Rue",
                "OFFICIAL_STREET_DIR": "O",
                "PROV_CODE": "24",
                "CSD_ENG_NAME": "",
                "CSD_FRE_NAME": "Fictif",
                "MAIL_STREET_NAME": "Échantillon",
                "MAIL_STREET_TYPE": "Rue",
                "MAIL_STREET_DIR": "O",
                "MAIL_MUN_NAME": "Fictif",
                "MAIL_PROV_ABVN": "QC",
                "MAIL_POSTAL_CODE": "G1A 0A1",
            }
        )
        self.assertEqual(
            self.lookup("123 A rue Échantillon Ouest, Fictif, Québec").status, "matched"
        )
        self.assertEqual(
            self.lookup("123 rue Échantillon Ouest, Fictif, Québec").status, "no_match"
        )

    def test_disabled_unavailable_and_unsupported_are_distinct(self):
        with override_settings(PANDECT_ADDRESS_REGISTER_PATH=""):
            self.assertEqual(
                self.lookup("123 Sample Rd N, Sample Township, ON").status, "disabled"
            )
        self.assertEqual(
            self.lookup("123 Sample Rd N, Sample Township, ON").status, "unavailable"
        )
        self.assertEqual(
            self.lookup("Free form without a civic address").status, "unsupported"
        )
        self.assertFalse(self.index.exists())
        self.index.write_text("bad index")
        self.assertEqual(
            self.lookup("123 Sample Rd N, Sample Township, ON").status, "unavailable"
        )

    def test_invalid_input_does_not_replace_last_index(self):
        self.build(self.address)
        previous = address_register_revision()
        self.source.write_text("LOC_GUID,Coordinates\nmissing,malformed\n")
        with self.assertRaisesMessage(
            CommandError, "lacks required Address register columns"
        ):
            call_command(
                "build_address_register",
                str(self.source),
                output=self.index,
                release=self.release,
            )
        self.assertEqual(address_register_revision(), previous)
        self.assertEqual(
            self.lookup("123 Sample Rd N, Sample Township, ON").status, "matched"
        )

    def test_address_normalization_requires_complete_supported_components(self):
        reference = civic_address(
            number="123 A",
            street="Sample Rd. North",
            municipality="Sample Township",
            province="CA-ON",
            unit="12",
            postal_code="k1a0a1",
        )
        original = parse_civic_address(
            "Unit 12, 123A Sample Road N, Sample Township, ON, K1A 0A1"
        )
        self.assertIsNotNone(original)
        self.assertEqual(original, reference)
        self.assertIsNone(parse_civic_address("12 Sample Rd, Sample Township"))
        self.assertIsNone(
            parse_civic_address("Unit 13, 12-123 Sample Rd, Sample Township, ON")
        )
        self.assertIsNone(parse_civic_address("12 Sample Rd, Sample Township, TX, USA"))
        self.assertEqual(normalize_postal_code("k1a0a1"), "K1A 0A1")
        self.assertEqual(normalize_postal_code("K1A OO1"), "")
