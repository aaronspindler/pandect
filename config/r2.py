"""Shared configuration for Pandect's private Cloudflare R2 bucket."""

import os
from re import fullmatch


def storage_options():
    return {
        "account_id": os.environ.get("PANDECT_R2_ACCOUNT_ID", ""),
        "bucket_name": os.environ.get("PANDECT_R2_BUCKET", ""),
        "access_key": os.environ.get("PANDECT_R2_ACCESS_KEY_ID", ""),
        "secret_key": os.environ.get("PANDECT_R2_SECRET_ACCESS_KEY", ""),
    }


def valid_storage_options(options):
    return bool(
        fullmatch(r"[0-9a-f]{32}", options.get("account_id", ""))
        and fullmatch(
            r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", options.get("bucket_name", "")
        )
        and all(
            (value := options.get(key, ""))
            and not any(character.isspace() for character in value)
            for key in ("access_key", "secret_key")
        )
    )
