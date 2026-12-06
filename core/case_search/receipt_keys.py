"""Authenticate the ownership of a receipt key independently of its local row."""

import re

from django.core.signing import BadSignature, Signer

RECEIPT_FILENAME = re.compile(r"([0-9a-f]{32})(?:-([A-Za-z0-9_-]{43}))?\.txt")
SALT = "pandect.hosted-search-receipt.v1"


def _identity(index, key):
    return f"{index.account}:{index.namespace}:{index.instance}:{key}"


def receipt_signature(index, key):
    return Signer(salt=SALT).signature(_identity(index, key))


def is_signed_receipt(index, key_match):
    key, signature = key_match.groups()
    if signature is None:
        return False
    try:
        Signer(salt=SALT).unsign(f"{_identity(index, key)}:{signature}")
    except BadSignature:
        return False
    return True
