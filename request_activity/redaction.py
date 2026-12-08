"""Protect recognized credentials in the retained copy of incoming HTTP data."""

import hmac
import json
import os
import posixpath
import re
from dataclasses import dataclass
from urllib.parse import (
    quote,
    unquote,
    unquote_plus,
    unquote_to_bytes,
    urlsplit,
    urlunsplit,
)

from django.conf import settings
from django.http.cookie import parse_cookie

REDACTED = "[redacted]"
TOKEN_PATH = re.compile(
    r"((?:^|/)(?:invitations|accounts/(?:confirm-email|password/reset/key))/)([^/?#]+)",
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
    "xamzsignature",
    "xamzcredential",
    "xamzsecuritytoken",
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
    "x-amz-security-token",
}
URL_HEADERS = {"referer", "referrer", "origin", "x-original-url", "x-rewrite-url"}
URL_FIELDS = {"next", "return_to", "redirect_uri", "redirect_url", "source_url", "url"}
JSON_SPACE = re.compile(r"[ \t\r\n]*")
URL_DECODE_LIMIT = 4


class UnsafeBody(ValueError):
    """An audit copy cannot be safely retained with the available input."""


def _decoded(value, *, plus=False):
    decode = unquote_plus if plus else unquote
    for _ in range(URL_DECODE_LIMIT):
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


def _unique_json_fields(pairs):
    if len({name for name, _ in pairs}) != len(pairs):
        raise UnsafeBody("ambiguous_json")


def _invalid_json_constant(value):
    raise UnsafeBody("invalid_json")


# Only the spelling and position of numeric values matter here. A float or int
# conversion could round them, or reject a valid number due to its magnitude.
JSON_DECODER = json.JSONDecoder(
    object_pairs_hook=_unique_json_fields,
    parse_float=str,
    parse_int=str,
    parse_constant=_invalid_json_constant,
)


@dataclass(frozen=True, slots=True)
class CredentialPolicy:
    key: bytes
    version: int
    credential_headers: frozenset[str]
    credential_cookies: frozenset[str]
    request_path: str = "/"

    @classmethod
    def from_environment(cls, key, version, *, request_path="/"):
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
            key,
            version,
            frozenset(CREDENTIAL_HEADERS | names),
            frozenset(cookies),
            request_path,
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

    def _parameters(self, query, depth, base_path=None):
        output = []
        if query.count("&") >= 10_000:
            raise ValueError("Too many parameters")
        for part in query.split("&"):
            raw_name, sep, raw_value = part.partition("=")
            try:
                name = _decoded(raw_name, plus=True)
                if self.field_kind(name):
                    value = unquote_to_bytes(raw_value.replace("+", " "))
                    raw_value = quote(self.safe_field(name, value), safe=":-[]")
                else:
                    value = unquote_plus(raw_value)
                    nested = self.url_value(value, name, depth + 1, base_path)
                    if nested != value:
                        raw_value = quote(nested, safe="")
            except ValueError, UnicodeError:
                raw_value = REDACTED
            output.append(raw_name + sep + raw_value)
        return "&".join(output)

    def url_value(self, value, name="", depth=0, base_path=None):
        candidate = value.strip()
        probe = candidate
        result = value
        named_url = name.casefold() in URL_FIELDS
        for layer in range(URL_DECODE_LIMIT + 1):
            # Detect the enclosing URL before interpreting its credentials.
            # Unwrapping a query token again would change its HMAC input.
            trimmed = probe.strip()
            prefix = trimmed.replace("\t", "").replace("\n", "").replace("\r", "")[:8]
            absolute = (
                prefix.lower()
                .replace("\\", "/")
                .startswith(("/", "http://", "https://"))
            )
            wrapped = re.match(r"(?:%[0-9a-f]{2}|https?%)", trimmed, re.I)
            if absolute or (named_url and not wrapped):
                # A partially wrapped relative URL can start with an ordinary
                # path yet still conceal its query delimiter before a literal
                # query or fragment. Inspect that prefix independently.
                tail = re.search(r"[?#].*", probe, re.S)
                if tail and "%" in (head := probe[: tail.start()]):
                    if depth >= URL_DECODE_LIMIT:
                        return REDACTED
                    prefix_only = self.url_value(head, name, depth + 1, base_path)
                    if prefix_only != head and prefix_only != self.target(
                        head, depth, base_path=base_path
                    ):
                        # Both encoded and literal delimiters define boundaries.
                        return value.replace(candidate, REDACTED, 1)
                if result == value:
                    protected = self.target(probe, depth, base_path=base_path)
                    if protected != probe:
                        probe = protected
                        for _ in range(layer):
                            protected = quote(protected, safe="")
                        result = value.replace(candidate, protected, 1)
                elif tail:
                    # Different layers expose credential-bearing path and query
                    # components. Their boundaries in the submitted value are
                    # ambiguous; preserve the outer request's other fields.
                    if self.target(tail[0], depth, base_path=base_path) != tail[0]:
                        return value.replace(candidate, REDACTED, 1)
                if tail or "%" not in probe:
                    return result
            # An unfamiliar field can hold an encoded source URL too. Keep its
            # original spelling unless the bounded probe finds a protected value.
            decoded = unquote(probe, errors="surrogateescape")
            if decoded == probe:
                return result
            if layer == URL_DECODE_LIMIT:
                return REDACTED if wrapped or named_url or absolute else result
            probe = decoded
        return result

    def target(self, value, depth=0, *, base_path=None):
        if depth > 4:
            return REDACTED
        candidate = value.strip()
        if not candidate:
            return value
        base = self.request_path if base_path is None else base_path
        try:
            protected = self._target(candidate, depth, base)
            if "\\" in candidate:
                # Browsers may treat backslashes in the path or authority as
                # slashes. Keep the independent, protected query and fragment.
                head = re.split(r"[?#]", candidate, maxsplit=1)[0]
                alternate = head.replace("\\", "/")
                if (
                    alternate != head
                    and self._target(alternate, depth, base) != alternate
                ):
                    protected = REDACTED + self._target(
                        candidate[len(head) :], depth, base
                    )
        except UnicodeError, ValueError, RecursionError:
            protected = REDACTED
        return (
            value.replace(candidate, protected, 1) if protected != candidate else value
        )

    def _protected_path(self, path, base):
        # Resolve path segments as the browser does. The normalized path is
        # only a probe: keep the submitted relative path and its dot segments.
        candidate = path.replace("\\", "/")
        replacements = {}
        for layer in range(URL_DECODE_LIMIT + 1):
            joined = (
                posixpath.join(posixpath.dirname(base), candidate)
                if candidate
                else base
            )
            resolved = posixpath.normpath(joined)
            if joined.endswith(("/", "/.", "/..")) and not resolved.endswith("/"):
                resolved += "/"
            tokens = {
                match[2]
                for probe in (candidate, resolved)
                for match in TOKEN_PATH.finditer(probe)
                if match[2] not in (".", "..")
            }
            if tokens:
                for match in re.finditer(r"[^/\\]+", path):
                    raw = match[0]
                    if raw in replacements:
                        continue
                    part = raw
                    for _ in range(layer):
                        part = unquote(part, errors="surrogateescape")
                    if part in tokens:
                        # Hash the octets of the submitted token after exactly
                        # one decode, independently of how its route was spelled.
                        replacements[raw] = self.fingerprint(
                            unquote_to_bytes(raw.encode("utf-8", "surrogateescape"))
                        )
                    elif any(s in tokens for s in re.split(r"[/\\?#]", part)):
                        # Encoded delimiters split one wire segment into several
                        # possible fields. Withhold that segment without
                        # normalizing neighboring path, query or fragment data.
                        replacements[raw] = REDACTED
            decoded = unquote(candidate, errors="surrogateescape").replace("\\", "/")
            # Only inspect the path of this view. url_value handles the first
            # real query/fragment of a wrapped URL with independent escaping.
            decoded = re.split(r"[?#]", decoded, maxsplit=1)[0]
            if decoded == candidate:
                break
            if layer == URL_DECODE_LIMIT:
                return REDACTED, resolved
            candidate = decoded
        if replacements:
            path = re.sub(r"[^/\\]+", lambda m: replacements.get(m[0], m[0]), path)
        return path, resolved

    def _target(self, value, depth, base):
        parsed = urlsplit(value)
        path, resolved = self._protected_path(parsed.path, base)
        netloc = parsed.netloc
        if "@" in netloc:
            userinfo, host = netloc.rsplit("@", 1)
            netloc = self.fingerprint(userinfo) + "@" + host
        query = self._parameters(parsed.query, depth, resolved)
        fragment = self._parameters(parsed.fragment, depth, resolved)
        if (path, netloc, query, fragment) == (
            parsed.path,
            parsed.netloc,
            parsed.query,
            parsed.fragment,
        ):
            return value
        scheme = value.partition(":")[0] if parsed.scheme else ""
        return urlunsplit((scheme, netloc, path, query, fragment))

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
        # Validate the whole document, including duplicate keys in objects we
        # may later redact. Splice only protected value tokens into the source.
        try:
            if sum(data.count(c) for c in (b",", b"[", b"{")) > 50_000:
                raise UnsafeBody("json_too_complex")
            encoding = json.detect_encoding(data)
            preamble = b""
            if encoding in {"utf-16", "utf-32"}:
                width = 2 if encoding == "utf-16" else 4
                preamble = data[:width]
                encoding += "-le" if preamble.startswith(b"\xff\xfe") else "-be"
            source = data[len(preamble) :].decode(encoding)
            JSON_DECODER.decode(source)
            output = []
            copied = cursor = 0
            while (start := source.find('"', cursor)) >= 0:
                value, end = JSON_DECODER.raw_decode(source, start)
                after = JSON_SPACE.match(source, end).end()
                name = ""
                kind = None
                if source[after : after + 1] == ":":
                    # In validated JSON a string followed by a colon is a field
                    # name. Preserve that token, even its original escape form.
                    name = value
                    kind = self.field_kind(name)
                    start = JSON_SPACE.match(source, after + 1).end()
                    if not kind and source[start] != '"':
                        cursor = start
                        continue
                    value, end = JSON_DECODER.raw_decode(source, start)
                if kind:
                    original = value if source[start] == '"' else source[start:end]
                    protected = self.safe_field(name, original)
                else:
                    protected = self.url_value(value, name)
                if kind or protected != value:
                    output.extend((source[copied:start], json.dumps(protected)))
                    copied = end
                cursor = end
            if not output:
                return data
            output.append(source[copied:])
            return preamble + "".join(output).encode(encoding)
        except (ValueError, UnicodeError, RecursionError) as error:
            raise UnsafeBody("invalid_json") from error
