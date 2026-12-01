"""Build and read a local index of Canadian addresses and building points."""

import csv
import re
import sqlite3
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID, uuid4

from django.conf import settings

from geo.coordinates import coordinate

_PROVINCE_NAMES = (
    ("10", "NL", "Newfoundland and Labrador", "Terre-Neuve-et-Labrador"),
    ("11", "PE", "Prince Edward Island", "Île-du-Prince-Édouard"),
    ("12", "NS", "Nova Scotia", "Nouvelle-Écosse"),
    ("13", "NB", "New Brunswick", "Nouveau-Brunswick"),
    ("24", "QC", "Quebec", "Québec"),
    ("35", "ON", "Ontario"),
    ("46", "MB", "Manitoba"),
    ("47", "SK", "Saskatchewan"),
    ("48", "AB", "Alberta"),
    ("59", "BC", "British Columbia", "Colombie-Britannique"),
    ("60", "YT", "Yukon"),
    ("61", "NT", "Northwest Territories", "Territoires du Nord-Ouest"),
    ("62", "NU", "Nunavut"),
)
_PROVINCES = {
    alias.casefold(): abbreviation
    for number, abbreviation, *names in _PROVINCE_NAMES
    for alias in (number, abbreviation, *names)
}
_STREET_TYPES = {
    "ave": "avenue",
    "blvd": "boulevard",
    "boul": "boulevard",
    "ch": "chemin",
    "cir": "circle",
    "cres": "crescent",
    "ct": "court",
    "dr": "drive",
    "hwy": "highway",
    "ln": "lane",
    "pkwy": "parkway",
    "pl": "place",
    "rd": "road",
    "rte": "route",
    "sq": "square",
    "st": "street",
    "terr": "terrace",
    "trl": "trail",
}
_DIRECTIONS = {
    "north": "n",
    "nord": "n",
    "east": "e",
    "est": "e",
    "south": "s",
    "sud": "s",
    "west": "w",
    "ouest": "w",
    "o": "w",
    "northeast": "ne",
    "northwest": "nw",
    "no": "nw",
    "southeast": "se",
    "southwest": "sw",
    "so": "sw",
}
_CARDINALS = {"n", "e", "s", "w", "ne", "nw", "se", "sw", *_DIRECTIONS}
_FRENCH_PREFIXES = {
    "autoroute",
    "avenue",
    "boulevard",
    "chemin",
    "côte",
    "impasse",
    "montée",
    "place",
    "promenade",
    "rang",
    "route",
    "rue",
    "terrasse",
}
_POSTAL_PATTERN = (
    r"[ABCEGHJ-NPRSTVXY][0-9][ABCEGHJ-NPRSTV-Z] ?[0-9][ABCEGHJ-NPRSTV-Z][0-9]"
)
_CIVIC_LINE = re.compile(
    r"(?:(?P<unit>[a-z0-9]+)-)?(?P<number>[0-9]{1,9}[a-z]?)"
    r"(?: (?P<suffix>[a-cf-mp-rt-vx-z]))? (?P<street>.+)"
)
_UNIT_LABEL = re.compile(r"(?:unit|apt\.?|apartment|suite) ([\w-]+)|# ?([\w-]+)")
_COUNTRY_NAMES = {"ca", "can", "canada"}
_POSTAL_INDEX_SCHEMA = 1
_INDEX_SCHEMA = 2
_REQUIRED_FIELDS = {
    "ADDR_GUID",
    "APT_NO_LABEL",
    "CIVIC_NO",
    "CIVIC_NO_SUFFIX",
    "OFFICIAL_STREET_NAME",
    "OFFICIAL_STREET_TYPE",
    "OFFICIAL_STREET_DIR",
    "PROV_CODE",
    "CSD_ENG_NAME",
    "CSD_FRE_NAME",
    "MAIL_STREET_NAME",
    "MAIL_STREET_TYPE",
    "MAIL_STREET_DIR",
    "MAIL_MUN_NAME",
    "MAIL_PROV_ABVN",
    "MAIL_POSTAL_CODE",
}
_LOCATION_FIELDS = {"LOC_GUID", "BG_LATITUDE", "BG_LONGITUDE"}


def _text(value):
    if not isinstance(value, str):
        return ""
    return " ".join(unicodedata.normalize("NFC", value).casefold().split())


def _street(value):
    tokens = _text(value).split()
    if len(tokens) < 2:
        return " ".join(tokens)
    last = tokens[-1].rstrip(".")
    index = -1
    if len(tokens) >= 3 and last in _CARDINALS:
        tokens[-1] = _DIRECTIONS.get(last, last)
        index = -2
    type_token = tokens[index].rstrip(".")
    tokens[index] = _STREET_TYPES.get(type_token, tokens[index])
    return " ".join(tokens)


def normalize_postal_code(value):
    value = _text(value).upper()
    if not re.fullmatch(_POSTAL_PATTERN, value):
        return ""
    return f"{value[:3]} {value[-3:]}"


@dataclass(frozen=True)
class CivicAddress:
    number: str
    street: str
    municipality: str
    province: str
    unit: str = ""
    postal_code: str = ""

    @property
    def key(self):
        return self.number, self.street, self.municipality, self.province, self.unit

    def query(self, postal_code):
        number = f"{self.unit}-{self.number}" if self.unit else self.number
        return (
            f"{number} {self.street}, {self.municipality}, "
            f"{self.province}, CAN, {postal_code}"
        )


def civic_address(*, number, street, municipality, province, unit="", postal_code=""):
    number_parts = re.fullmatch(r"([0-9]{1,9}) ?([a-z])?", _text(number))
    street = _street(street)
    municipality = _text(municipality)
    province = _PROVINCES.get(_text(province).removeprefix("ca-"), "")
    unit = _text(unit)
    postal = normalize_postal_code(postal_code)
    if (
        not number_parts
        or not street
        or not municipality
        or not province
        or len(street) > 150
        or len(municipality) > 100
        or (
            unit
            and (len(unit) > 12 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)?", unit))
        )
        or (_text(postal_code) and not postal)
        or any(character in street + municipality for character in ",[]")
    ):
        return None
    civic_number = number_parts[1] + (number_parts[2] or "")
    return CivicAddress(civic_number, street, municipality, province, unit, postal)


def parse_civic_address(value):
    """Accept bounded comma-delimited addresses with recognizable civic fields."""
    if not isinstance(value, str) or len(value) > 2_000:
        return None
    # Some imports include this status after the address. Retain it in evidence.
    address = re.sub(r"\s+\[stale\]$", "", _text(value))
    fields = [field.strip() for field in address.split(",")]
    if len(fields) < 3 or not all(fields):
        return None
    if fields[-1] in _COUNTRY_NAMES:
        fields.pop()
    postal = normalize_postal_code(fields[-1])
    if postal:
        fields.pop()
    if len(fields) >= 4 and fields[-1] in _COUNTRY_NAMES:
        fields.pop()
    if len(fields) < 3:
        return None
    if not postal:
        ending = re.fullmatch(rf"(.+) ({_POSTAL_PATTERN})", fields[-1].upper())
        if ending:
            fields[-1], postal = ending.groups()
    unit = ""
    if len(fields) == 4 and (label := _UNIT_LABEL.fullmatch(fields[0])):
        unit = label.group(1) or label.group(2)
        fields.pop(0)
    if len(fields) != 3 or not (civic := _CIVIC_LINE.fullmatch(fields[0])):
        return None
    if unit and civic["unit"]:
        return None
    return civic_address(
        number=civic["number"] + (civic["suffix"] or ""),
        street=civic["street"],
        municipality=fields[1],
        province=fields[2],
        unit=unit or civic["unit"],
        postal_code=postal,
    )


@dataclass(frozen=True)
class RegisterResult:
    status: str
    release: str = ""
    reference: str = ""
    postal_code: str = ""
    query: str = ""
    attribution: str = ""
    revision: str = ""
    latitude: float | None = None
    longitude: float | None = None
    location_reference: str | None = None


def _open_register(path):
    uri = Path(path).resolve().as_uri()
    return sqlite3.connect(f"{uri}?mode=ro&immutable=1", uri=True)


def _metadata(database):
    row = database.execute("SELECT version, release, revision FROM metadata").fetchone()
    if row is None or row[0] not in (_POSTAL_INDEX_SCHEMA, _INDEX_SCHEMA):
        raise ValueError("Unsupported address register index")
    version, release, revision = row
    if date.fromisoformat(release).isoformat() != release:
        raise ValueError("Invalid address register release")
    return version, release, UUID(revision).hex


def address_register_revision():
    path = settings.PANDECT_ADDRESS_REGISTER_PATH
    if path:
        try:
            with closing(_open_register(path)) as database:
                _, _, revision = _metadata(database)
                return revision
        except OSError, sqlite3.Error, TypeError, ValueError:
            pass
    return ""


def lookup_address(address):
    path = settings.PANDECT_ADDRESS_REGISTER_PATH
    if not path:
        return RegisterResult("disabled")
    if address is None:
        return RegisterResult("unsupported")
    where = "WHERE number=? AND street=? AND municipality=? AND province=? "
    parameters = address.key[:-1]
    if address.unit:
        where += "AND unit=? "
        parameters = address.key
    point = None
    try:
        with closing(_open_register(path)) as database:
            version, release, revision = _metadata(database)
            rows = database.execute(
                f"SELECT reference, postal, unit FROM address {where}LIMIT 2",
                parameters,
            ).fetchall()
            if version == _INDEX_SCHEMA and rows:
                # A building point can apply across units only when every
                # qualifying row identifies the same physical location.
                point = database.execute(
                    "SELECT reference, latitude, longitude FROM location "
                    "WHERE latitude IS NOT NULL AND reference = ("
                    "SELECT MIN(location) FROM address "
                    f"{where}HAVING MIN(location) = MAX(location))",
                    parameters,
                ).fetchone()
    except OSError, sqlite3.Error, TypeError, ValueError:
        return RegisterResult("unavailable")
    reference = postal = ""
    status = "no_match"
    # An omitted unit can corroborate a mailing code only for a unique,
    # explicitly unitless address record.
    if rows and (len(rows) != 1 or rows[0][2] != address.unit):
        status = "ambiguous"
    elif rows:
        reference, postal, _ = rows[0]
        if postal:
            status = "matched"
    if not (postal or point):
        return RegisterResult(status, release=release, revision=revision)
    attribution = _register_attribution(release, address.province)
    location_reference, latitude, longitude = point or (None, None, None)
    return RegisterResult(
        status,
        release=release,
        reference=reference,
        postal_code=postal,
        query=address.query(postal) if postal else "",
        attribution=attribution,
        revision=revision,
        latitude=latitude,
        longitude=longitude,
        location_reference=location_reference,
    )


def _register_attribution(release, province):
    attribution = (
        f"Adapted from Statistics Canada, National Address Register, {release}. "
        "This does not constitute an endorsement by Statistics Canada of this product."
    )
    if province == "YT":
        attribution += (
            " Contains information licensed under the Open Government Licence – Yukon."
        )
    return attribution


def _street_forms(name, designator, direction):
    designator = _text(designator)
    forms = [" ".join((name, designator, direction))]
    if _STREET_TYPES.get(designator, designator) in _FRENCH_PREFIXES:
        forms.append(
            " ".join((_STREET_TYPES.get(designator, designator), name, direction))
        )
    return forms


def _address_rows(path, *, with_locations):
    fields = _REQUIRED_FIELDS | {"LOC_GUID"} if with_locations else _REQUIRED_FIELDS
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source, strict=True)
        if not fields <= set(reader.fieldnames or ()):
            raise ValueError(f"{path.name} lacks required Address register columns")
        for row in reader:
            if None in row or any(row[field] is None for field in fields):
                raise ValueError(f"Malformed address record at row {reader.line_num}")
            postal = normalize_postal_code(row["MAIL_POSTAL_CODE"])
            location = row["LOC_GUID"].strip() if with_locations else ""
            try:
                reference = str(UUID(row["ADDR_GUID"].strip()))
                if location:
                    location = str(UUID(location))
            except ValueError as error:
                raise ValueError(
                    f"Invalid address identifier at row {reader.line_num}"
                ) from error
            number = row["CIVIC_NO"].strip() + row["CIVIC_NO_SUFFIX"].strip()
            # Even an unsupported unit prevents an automatic building match.
            unit = _text(row["APT_NO_LABEL"])[:64]
            pairs = (
                (
                    "OFFICIAL_STREET",
                    [row["CSD_ENG_NAME"], row["CSD_FRE_NAME"]],
                    row["PROV_CODE"],
                ),
                ("MAIL_STREET", [row["MAIL_MUN_NAME"]], row["MAIL_PROV_ABVN"]),
            )
            for prefix, municipalities, province in pairs:
                name = row[f"{prefix}_NAME"]
                if not name.strip():
                    continue
                for street in _street_forms(
                    name, row[f"{prefix}_TYPE"], row[f"{prefix}_DIR"]
                ):
                    for municipality in municipalities:
                        address = civic_address(
                            number=number,
                            street=street,
                            municipality=municipality,
                            province=province,
                            postal_code=postal,
                        )
                        if address:
                            yield (*address.key[:-1], unit, reference, postal, location)


def _location_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source, strict=True)
        if not _LOCATION_FIELDS <= set(reader.fieldnames or ()):
            raise ValueError(f"{path.name} lacks required Location register columns")
        for row in reader:
            if None in row or any(row[field] is None for field in _LOCATION_FIELDS):
                raise ValueError(f"Malformed location record at row {reader.line_num}")
            try:
                reference = str(UUID(row["LOC_GUID"].strip()))
                latitude = row["BG_LATITUDE"].strip()
                longitude = row["BG_LONGITUDE"].strip()
                point = (
                    coordinate(latitude, longitude) if latitude and longitude else None
                )
            except ValueError as error:
                raise ValueError(
                    f"Invalid location record at row {reader.line_num}"
                ) from error
            # Null Island cannot represent a Canadian building point.
            if point == (0.0, 0.0):
                point = None
            yield (reference, *(point or (None, None)))


def build_address_register(sources, output, *, release, locations=()):
    if date.fromisoformat(release).isoformat() != release:
        raise ValueError("Use the release date in YYYY-MM-DD format")
    sources = [Path(source).resolve() for source in sources]
    locations = [Path(source).resolve() for source in locations]
    output = Path(output).resolve()
    if output in sources or output in locations:
        raise ValueError("The output path must differ from the supplied files")
    with NamedTemporaryFile(
        prefix=".address-register-", dir=output.parent, delete=False
    ) as file:
        temporary = Path(file.name)
    try:
        with closing(sqlite3.connect(temporary)) as database, database:
            database.executescript("""
                CREATE TABLE metadata (version INTEGER, release TEXT, revision TEXT);
                CREATE TABLE address (
                    number TEXT, street TEXT, municipality TEXT, province TEXT,
                    unit TEXT, reference TEXT, postal TEXT, location TEXT NOT NULL,
                    PRIMARY KEY (province, municipality, street, number,
                                 unit, reference, postal)
                ) WITHOUT ROWID;
                CREATE TABLE location (
                    reference TEXT PRIMARY KEY, latitude REAL, longitude REAL
                ) WITHOUT ROWID;
                """)
            for source in sources:
                # Conflicting location IDs preserve the address but remove the point.
                database.executemany(
                    "INSERT INTO address VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT DO UPDATE SET location='' "
                    "WHERE address.location != excluded.location",
                    _address_rows(source, with_locations=bool(locations)),
                )
            count = database.execute("SELECT COUNT(*) FROM address").fetchone()[0]
            if not count:
                raise ValueError("No indexable address records")
            for source in locations:
                # A coordinate conflict for the same location cannot select a point.
                database.executemany(
                    "INSERT INTO location VALUES (?, ?, ?) "
                    "ON CONFLICT DO UPDATE SET latitude=NULL, longitude=NULL "
                    "WHERE location.latitude IS NOT excluded.latitude "
                    "OR location.longitude IS NOT excluded.longitude",
                    _location_rows(source),
                )
            if (
                locations
                and not database.execute(
                    "SELECT 1 FROM address JOIN location "
                    "ON location.reference=address.location "
                    "WHERE location.latitude IS NOT NULL LIMIT 1"
                ).fetchone()
            ):
                raise ValueError(
                    "No address records link to usable building coordinates"
                )
            database.execute(
                "INSERT INTO metadata VALUES (?, ?, ?)",
                (_INDEX_SCHEMA, release, uuid4().hex),
            )
        temporary.replace(output)
        return count
    finally:
        temporary.unlink(missing_ok=True)
