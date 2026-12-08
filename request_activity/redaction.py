"""Protect recognized credentials in the retained copy of incoming HTTP data."""

import hmac
import json
import os
import re
from dataclasses import dataclass
from urllib.parse import quote, unquote, unquote_plus, urlsplit, urlunsplit

from django.conf import settings
from django.http.cookie import parse_cookie

REDACTED = "[redacted]"
TOKEN_PATH = re.compile(
    r"(/(?:invitations|accounts/(?:confirm-email|password/reset/key))/)([^/?#]+)",
    re.IGNORECASE,
)
CREDENTIAL_FIELDS = {
    "authorization",
    "apikey",
    "key",
    "code",
    "sig",
    "signature",
    "csrfmiddlewaretoken",
    "csrftoken",
    "sessionid",
    "sessionkey",
    "session",
    "otp",
    "credential",
    "clientsecret",
    "recoverycode",
    "pandectinvitation",
    "cfclearance",
}
PASSWORD_HEADERS = {
    "password",
    "passwd",
    "passphrase",
    "old-password",
    "new-password",
    "current-password",
    "password1",
    "password2",
}
CREDENTIAL_HEADERS = {
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "api-key",
    "x-csrftoken",
    "x-csrf-token",
    "x-auth-token",
    "cf-access-jwt-assertion",
    "cf-access-client-secret",
    "x-forwarded-access-token",
    "x-client-secret",
    "x-access-token",
    "x-api-token",
    "x-session-token",
    "x-bearer-token",
}
URL_HEADERS = {"referer", "referrer", "origin", "x-original-url", "x-rewrite-url"}


class UnsafeBody(ValueError):
    """An audit copy cannot be safely retained with the available input."""


def _decoded(value, *, plus=False):
    decode = unquote_plus if plus else unquote
    for _ in range(4):
        decoded = decode(value, errors="strict")
        if decoded == value:
            return value
        value = decoded
        decode = unquote
    if unquote(value) != value:
        raise ValueError("Excessive URL escaping")
    return value


def _field_kind(name):
    # Also handle nested name conventions such as credentials[password].
    names = re.split(r"[\[\].]+", name.casefold())
    credential = False
    for part in names:
        part = re.sub(r"[-_\s]+", "", part)
        if "password" in part or "passwd" in part or "passphrase" in part:
            return "password"
        if part in CREDENTIAL_FIELDS or part.endswith(("token", "secret", "apikey")):
            credential = True
    return "credential" if credential else None


def _text(value):
    return value.decode("latin-1") if isinstance(value, bytes) else value


def is_url_value(value):
    return _text(value[:8]).lower().startswith(("/", "http://", "https://"))


@dataclass(frozen=True, slots=True)
class CredentialPolicy:
    key: bytes
    version: int
    credential_headers: frozenset[str]
    credential_cookies: frozenset[str]

    @classmethod
    def from_environment(cls, key, version):
        extra = os.environ.get("PANDECT_REQUEST_ACTIVITY_CREDENTIAL_HEADERS", "")
        names = {name.strip().lower() for name in extra.split(",") if name.strip()}
        cookies = {
            "sessionid",
            "csrftoken",
            "pandect_invitation",
            "cf_clearance",
            "CF_Authorization",
        }
        if settings.configured:
            cookies.update((settings.SESSION_COOKIE_NAME, settings.CSRF_COOKIE_NAME))
        return cls(
            key, version, frozenset(CREDENTIAL_HEADERS | names), frozenset(cookies)
        )

    def fingerprint(self, value):
        if isinstance(value, str):
            value = value.encode("utf-8", "surrogatepass")
        digest = hmac.digest(self.key, b"request-credential\x00" + value, "sha256")
        return f"hmac-v{self.version}:{digest.hex()}"

    def field_kind(self, name):
        return _field_kind(name)

    def safe_field(self, name, value):
        return (
            REDACTED if self.field_kind(name) == "password" else self.fingerprint(value)
        )

    def _cookies(self, value):
        output = []
        for part in value.split(";"):
            raw_name, sep, raw_value = part.partition("=")
            name = raw_name.strip()
            if not name or not sep or raw_value.count('"') % 2:
                # Malformed cookie syntax may contain an unlabelled session value.
                return self.fingerprint(value)
            if name in self.credential_cookies or self.field_kind(name):
                raw_value = self.safe_field(name, parse_cookie(part)[name])
            output.append(f"{raw_name}={raw_value}")
        return ";".join(output)

    def header_kind(self, name):
        key = name.lower()
        if key.removeprefix("x-") in PASSWORD_HEADERS:
            return "password"
        if key in self.credential_headers:
            return "credential"
        return None

    def header(self, name, value):
        key = name.lower()
        kind = self.header_kind(key)
        if kind == "password":
            return REDACTED
        if kind == "credential":
            if key in {"authorization", "proxy-authorization"}:
                scheme, space, token = value.strip().partition(" ")
                if space and scheme.lower() in {"basic", "bearer", "token"}:
                    return f"{scheme} {self.fingerprint(token.strip())}"
            return self.fingerprint(value)
        if key == "cookie":
            return self._cookies(value)
        if key in URL_HEADERS:
            return self.target(value)
        return value

    def headers(self, pairs):
        return [
            [_text(name), self.header(_text(name), _text(value))]
            for name, value in pairs
        ]

    def _parameters(self, query, depth):
        output = []
        if query.count("&") >= 10_000:
            raise ValueError("Too many parameters")
        for part in query.split("&"):
            raw_name, sep, raw_value = part.partition("=")
            name = _decoded(raw_name, plus=True)
            if self.field_kind(name):
                # Match the credential the application receives after one URL
                # decoding pass. A literal percent sequence can be credential data.
                value = unquote_plus(raw_value, errors="strict")
                raw_value = quote(self.safe_field(name, value), safe=":-[]")
            else:
                value = _decoded(raw_value, plus=True)
                if is_url_value(value):
                    nested = self.target(value, depth + 1)
                    if nested != value:
                        raw_value = quote(nested, safe="")
            output.append(raw_name + sep + raw_value)
        return "&".join(output)

    def target(self, value, depth=0):
        if depth > 4:
            return REDACTED
        try:
            parsed = urlsplit(value)
            decoded_path = _decoded(parsed.path)
            path = parsed.path
            if TOKEN_PATH.search(decoded_path):
                path = TOKEN_PATH.sub(
                    lambda m: m[1] + self.fingerprint(m[2]), decoded_path
                )
            netloc = parsed.netloc
            if "@" in netloc:
                userinfo, host = netloc.rsplit("@", 1)
                netloc = self.fingerprint(userinfo) + "@" + host
            query = self._parameters(parsed.query, depth)
            fragment = self._parameters(parsed.fragment, depth)
            if (path, netloc, query, fragment) == (
                parsed.path,
                parsed.netloc,
                parsed.query,
                parsed.fragment,
            ):
                return value
            return urlunsplit((parsed.scheme, netloc, path, query, fragment))
        except UnicodeError, ValueError, RecursionError:
            return REDACTED

    def form(self, data):
        if b"\x00" in data:
            raise UnsafeBody("invalid_form")
        try:
            original = data.decode("utf-8")
            result = self._parameters(original, 0)
        except (UnicodeError, ValueError) as error:
            raise UnsafeBody("invalid_form") from error
        return result.encode("utf-8")

    def json(self, data):
        # Preserve the original bytes, whitespace and numeric spellings when no
        # protection is needed. Duplicate keys are unsafe to reinterpret.
        changed = False

        def protect_urls(value):
            nonlocal changed
            if isinstance(value, str) and is_url_value(value):
                protected = self.target(value)
                changed |= protected != value
                return protected
            if isinstance(value, list):
                for index, item in enumerate(value):
                    value[index] = protect_urls(item)
            # The decoder passes each object through object_pairs before its parent.
            return value

        def object_pairs(pairs):
            nonlocal changed
            result = {}
            for name, value in pairs:
                if name in result:
                    raise UnsafeBody("ambiguous_json")
                if self.field_kind(name):
                    original = value if isinstance(value, str) else json.dumps(value)
                    value = self.safe_field(name, original)
                    changed = True
                else:
                    value = protect_urls(value)
                result[name] = value
            return result

        try:
            # Limit allocation for densely nested/packed objects inside the
            # byte limit. These markers may occur in strings; a conservative
            # refusal is preferable to exhausting the web process.
            if sum(data.count(c) for c in (b",", b"[", b"{")) > 50_000:
                raise UnsafeBody("json_too_complex")
            parsed = protect_urls(json.loads(data, object_pairs_hook=object_pairs))
            if not changed:
                return data
            return json.dumps(parsed, ensure_ascii=True, allow_nan=False).encode(
                "ascii"
            )
        except (ValueError, UnicodeError, RecursionError) as error:
            raise UnsafeBody("invalid_json") from error
