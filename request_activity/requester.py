"""Describe the peer and browser from signals visible at the origin."""

import hmac
import json
import re
from ipaddress import IPv6Address, ip_address

PUBLIC_PAGES = {
    "/": "home",
    "/evidence/": "evidence",
    "/investigations/": "investigations",
    "/investigations/incidents/": "investigation-incidents",
    "/investigations/osint/": "investigation-osint",
    "/investigations/communications/": "investigation-communications",
    "/investigations/vehicle-location/": "investigation-vehicle-location",
    "/investigations/personal-timelines/": "guide-personal-timelines",
    "/investigations/workplace-incidents/": "guide-workplace-incidents",
    "/investigations/vehicle-and-fleet/": "guide-vehicle-and-fleet",
    "/investigations/property-claims/": "guide-property-claims",
    "/investigations/consumer-disputes/": "guide-consumer-disputes",
    "/investigations/public-records/": "guide-public-records",
    "/investigations/infidelity/": "guide-infidelity",
    "/investigations/child-support/": "guide-child-support",
    "/investigations/spousal-support/": "guide-spousal-support",
    "/getting-started/": "first-case",
    "/sharing-records/": "share-records",
    "/roadmap/": "roadmap",
    "/trust/": "trust",
    "/self-hosting/": "self-hosting",
}
PRIVATE_AREAS = {
    "accounts",
    "admin",
    "cases",
    "events",
    "invitations",
    "static",
}


def route_label(path):
    if path in PUBLIC_PAGES:
        return PUBLIC_PAGES[path]
    if path in ("/health/", "/events/health/"):
        return "health"
    if path in ("/robots.txt", "/sitemap.xml", "/sitemap.xml/"):
        return "site-metadata"
    area = path.split("/", 2)[1] if path.startswith("/") else ""
    return area if area in PRIVATE_AREAS else "other"


# Ordered because several browser families also send a Chromium or Safari token.
BROWSERS = (
    ("Edge", r"Edg(?:A|iOS|e)?/"),
    ("Opera", r"(?:OPR|Opera)/"),
    ("Samsung Internet", r"SamsungBrowser/"),
    ("Firefox", r"(?:Firefox|FxiOS)/"),
    ("Chromium", r"Chromium/"),
    ("Chrome", r"(?:Chrome|CriOS)/"),
    ("Safari", r"Version/"),
)
BROWSER_PATTERNS = [
    (name, re.compile(token + r"([0-9]+(?:\.[0-9]+)*)")) for name, token in BROWSERS
]
CLIENT_HINT = re.compile(r'"([^"\\]{1,64})"\s*;\s*v="([0-9]+(?:\.[0-9]+)*)"')
HINT_BROWSERS = {
    "Microsoft Edge": "Edge",
    "Opera": "Opera",
    "Google Chrome": "Chrome",
    "Chromium": "Chromium",
}


def singleton(pairs, name, limit):
    values = [value.strip() for field, value in pairs if field.lower() == name]
    return values[0] if len(values) == 1 and len(values[0]) <= limit else ""


def ip_address_text(value):
    if not value or "%" in value or len(value) > 45:
        return None
    try:
        address = ip_address(value)
    except ValueError:
        return None
    if isinstance(address, IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address


def client_address(peer, forwarded, networks):
    if peer is not None:
        if not networks:
            return str(peer), "peer"
        if any(peer in network for network in networks):
            address = ip_address_text(forwarded)
            if address is not None:
                return str(address), "forwarded"
    return None, "unknown"


def browser_fingerprint(user_agent, language, key, version):
    normalized = " ".join(user_agent.split()).casefold()
    if not normalized:
        return None
    # Preserve the exact input representation used by earlier request records.
    fields = json.dumps(
        [normalized, " ".join(language.split()).casefold()], separators=(",", ":")
    ).encode()
    return f"v{version}:{hmac.digest(key, fields, 'sha256').hex()}"


def browser_details(user_agent, pairs):
    browser = version = operating_system = device = None
    for family, pattern in BROWSER_PATTERNS:
        if family == "Safari" and "Safari/" not in user_agent:
            continue
        if match := pattern.search(user_agent):
            browser, version = family, match[1]
            break
    if browser is None:
        brands = dict(CLIENT_HINT.findall(singleton(pairs, "sec-ch-ua", 512)))
        for brand, family in HINT_BROWSERS.items():
            if brand in brands:
                browser, version = family, brands[brand]
                break

    ua = user_agent.casefold()
    systems = (
        ("android", "Android"),
        ("iphone", "iOS"),
        ("ipad", "iPadOS"),
        ("ipod", "iOS"),
        ("cros", "ChromeOS"),
        ("windows", "Windows"),
        ("mac os x", "macOS"),
        ("linux", "Linux"),
    )
    for marker, name in systems:
        if marker in ua:
            operating_system = name
            break
    if operating_system is None:
        platform = singleton(pairs, "sec-ch-ua-platform", 64).strip('"')
        if platform in {"Android", "iOS", "Windows", "macOS", "Linux", "Chrome OS"}:
            operating_system = platform

    if any(token in ua for token in ("bot/", "bot;", "crawler", "spider")):
        device = "bot"
    elif "ipad" in ua or "tablet" in ua:
        device = "tablet"
    elif (
        "mobile" in ua
        or "iphone" in ua
        or "ipod" in ua
        or singleton(pairs, "sec-ch-ua-mobile", 8) == "?1"
    ):
        device = "mobile"
    elif operating_system in {"macOS", "Windows", "ChromeOS", "Chrome OS", "Linux"}:
        device = "desktop"
    return {
        "browser": browser,
        "browser_version": version,
        "operating_system": operating_system,
        "device_type": device,
    }
