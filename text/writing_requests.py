"""Submit case writing searches from the full and conversation views."""

from core.analysis.services import start_run
from text.analysis.full_writing_search import OPERATION, optional_writing_id, writing_id


def start_full_writing_search(
    actor,
    case_id,
    *,
    contact_id=None,
    peer_id=None,
    message_ids=None,
    passage_ids=(),
    pasted_text="",
    origin_message_id=None,
    origin_source=None,
    ruled_out_ids=(),
    submission_id=None,
):
    return start_run(
        actor,
        case_id,
        OPERATION,
        [writing_id(pk) for pk in message_ids or ()],
        parameters={
            "contact_id": optional_writing_id(contact_id),
            "peer_id": optional_writing_id(peer_id),
            "whole": bool(contact_id and message_ids is None and not passage_ids),
            "pasted_text": pasted_text,
            "passage_ids": [writing_id(pk) for pk in passage_ids],
            "origin_message_id": optional_writing_id(origin_message_id),
            "origin_source": (
                [origin_source[0], writing_id(origin_source[1])]
                if origin_source
                else None
            ),
            "ruled_out_ids": [writing_id(pk) for pk in ruled_out_ids],
        },
        submission_id=submission_id,
    )
