"""Server-owned destination and credentials for private case search instances."""

import os

PANDECT_CLOUDFLARE_SEARCH = {
    "account": os.environ.get("PANDECT_CLOUDFLARE_ACCOUNT_ID")
    or os.environ.get("PANDECT_AI_ACCOUNT_ID", ""),
    "namespace": os.environ.get("PANDECT_CLOUDFLARE_SEARCH_NAMESPACE", "production"),
    "token": os.environ.get("PANDECT_CLOUDFLARE_SEARCH_TOKEN", ""),
    "r2_bucket": os.environ.get("PANDECT_CLOUDFLARE_SEARCH_R2_BUCKET", ""),
    "r2_access_key": os.environ.get("PANDECT_CLOUDFLARE_SEARCH_R2_ACCESS_KEY_ID", ""),
    "r2_secret_key": os.environ.get(
        "PANDECT_CLOUDFLARE_SEARCH_R2_SECRET_ACCESS_KEY", ""
    ),
    "r2_token_id": os.environ.get("PANDECT_CLOUDFLARE_SEARCH_R2_TOKEN_ID", ""),
}
