"""Bounded JSON pages and exact source spans for message exports."""

import json
import re

MAX_JSON_DEPTH = 48
MAX_JSON_TOKENS = 1_000_000

_JSON_SYNTAX = re.compile(r'["\\{}\[\],]')
_WHITESPACE = re.compile(r"[ \t\r\n]*")


class MessagePageError(ValueError):
    """The page is malformed or exceeds a parser limit."""


def _reject_constant(_token):
    raise MessagePageError("The export contains an invalid JSON value.")


def _unique_object(items):
    result = {}
    for key, value in items:
        if key in result:
            raise MessagePageError("The export contains an ambiguous JSON object.")
        result[key] = value
    return result


def _decode(raw, max_bytes):
    if not isinstance(raw, bytes) or len(raw) > max_bytes:
        raise MessagePageError("The message page exceeds its size limit.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError:
        raise MessagePageError("The message page must use UTF-8 JSON.") from None
    _check_json_shape(text)
    return text


def _check_json_shape(text):
    # Bound object amplification and nesting before the JSON decoder allocates
    # the full structure. Only count punctuation outside quoted strings.
    quoted = False
    escaped_index = -1
    tokens = depth = 0
    for match in _JSON_SYNTAX.finditer(text):
        index = match.start()
        if index == escaped_index:
            continue
        char = match.group()
        if quoted:
            if char == "\\":
                escaped_index = index + 1
            elif char == '"':
                quoted = False
            continue
        if char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            tokens += 1
        elif char in "]}":
            depth -= 1
        else:
            tokens += 1
        if depth > MAX_JSON_DEPTH or tokens > MAX_JSON_TOKENS:
            raise MessagePageError("The JSON structure exceeds its complexity limit.")


def read_page(raw, *, max_bytes, parse_float=None):
    try:
        result = json.loads(
            _decode(raw, max_bytes),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
            parse_float=parse_float,
        )
    except MessagePageError:
        raise
    except RecursionError, ValueError:
        raise MessagePageError("The message page is not valid JSON.") from None
    if not isinstance(result, dict) or not isinstance(result.get("messages"), list):
        raise MessagePageError("Select a JSON file containing a messages list.")
    return result


def message_source_row(raw, source_row, *, max_bytes):
    """Extract a lexical JSON value, keeping its original spacing and escapes."""
    if type(source_row) is not int or source_row < 1:
        raise MessagePageError("The source row is unavailable.")
    text = _decode(raw, max_bytes)
    decoder = json.JSONDecoder(
        object_pairs_hook=_unique_object, parse_constant=_reject_constant
    )

    def skip_whitespace(index):
        return _WHITESPACE.match(text, index).end()

    def consume(index, token):
        index = skip_whitespace(index)
        if not text.startswith(token, index):
            raise MessagePageError("The source row is unavailable.")
        return skip_whitespace(index + len(token))

    try:
        index = consume(0, "{")
        while True:
            key, end = decoder.raw_decode(text, index)
            index = consume(end, ":")
            if key == "messages":
                break
            _, end = decoder.raw_decode(text, index)
            index = consume(end, ",")
        index = consume(index, "[")
        for ordinal in range(1, source_row + 1):
            _, end = decoder.raw_decode(text, index)
            if ordinal == source_row:
                return text[index:end]
            index = consume(end, ",")
    except MessagePageError:
        raise
    except RecursionError, ValueError:
        raise MessagePageError("The source row is unavailable.") from None
