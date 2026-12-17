"""Server-owned destination and credentials for private case search instances."""

import os

PANDECT_CLOUDFLARE_SEARCH = {
    # Existing credentials must not activate the new indexing route on upgrade.
    "direct_enabled": os.environ.get(
        "PANDECT_CLOUDFLARE_SEARCH_DIRECT_ENABLED", "false"
    )
    .strip()
    .lower()
    == "true",
    # The earlier message-only opt-in cannot authorize other source text.
    "question_ranking": os.environ.get(
        "PANDECT_CLOUDFLARE_SEARCH_PASSAGE_RANKING", "false"
    )
    .strip()
    .lower()
    == "true",
    "account": os.environ.get("PANDECT_CLOUDFLARE_ACCOUNT_ID")
    or os.environ.get("PANDECT_AI_ACCOUNT_ID", ""),
    "namespace": os.environ.get("PANDECT_CLOUDFLARE_SEARCH_NAMESPACE", "production"),
    "token": os.environ.get("PANDECT_CLOUDFLARE_SEARCH_TOKEN", ""),
}
