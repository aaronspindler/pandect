"""Bind a screenshot match to the exact comparison and approval it affects."""

from hashlib import sha256

from django.core import signing
from django.core.exceptions import ValidationError

from core.storage import canonical_bytes
from phone.message_groups import resolve_message_match

_MATCH_FIELDS = (
    "id",
    "text",
    "side",
    "excluded",
    "text_confirmed",
    "region",
    "clock",
    "time_source_kind",
    "time_source_id",
    "time_source_sha256",
)


def match_candidate(group, people, images):
    primary = group[0]
    sender = people[primary["side"]]
    recipient = people["right" if primary["side"] == "left" else "left"]
    return {
        "primary": primary["id"],
        "rows": [row["id"] for row in group],
        "sender": sender,
        "recipient": recipient,
        "version": sha256(
            canonical_bytes(
                {
                    "participants": [sender, recipient],
                    "images": [str(entry["image"].pk) for entry in images],
                    "rows": [
                        [
                            row["image"].sha256,
                            *(row.get(field) for field in _MATCH_FIELDS),
                        ]
                        for row in group
                    ],
                }
            )
        ).hexdigest(),
    }


def confirmation_proof(run, revision, candidate, target):
    comparison = f"{run.pk}:{revision}:{candidate['version']}:{target['version']}"
    return signing.Signer(salt="phone.screenshot.match").sign(comparison)


def require_current_comparison(run, revision, candidate, target, proof):
    signer = signing.Signer(salt="phone.screenshot.match")
    comparison = f"{run.pk}:{revision}:{candidate['version']}:{target['version']}"
    try:
        valid = signer.unsign(proof) == comparison
    except signing.BadSignature:
        valid = False
    if not valid:
        raise ValidationError("This match has changed. Reopen it before confirming.")


def project_match(case, candidate, decisions, targets):
    """Return a ready decision or a reason to review a previous comparison."""
    saved = [decisions[key] for key in candidate["rows"] if key in decisions]
    if not saved:
        return None, ""
    entries = {decision["entry"] for decision in saved}
    if len(entries) > 1:
        return None, "Choose one existing entry for these overlapping messages."
    if (
        len(saved) != 1
        or saved[0].get("invalid")
        or saved[0]["candidate"] != candidate["version"]
    ):
        return None, "The screenshot message changed. Review its match again."
    decision = saved[0]
    key = (candidate["sender"], candidate["recipient"], decision["target"])
    if key not in targets:
        targets[key] = resolve_message_match(case, *key)
    target = targets[key]
    if target is None or target["version"] != decision["version"]:
        return None, "The existing conversation entry changed. Review its match again."
    return target | {"actor": decision["actor"], "at": decision["at"]}, ""
