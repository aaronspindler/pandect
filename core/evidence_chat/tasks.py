"""Queue deliveries carry case-chat work identities only."""

from core.task_delivery import task

from .jobs import process_turn


@task(log_target=("ChatTurn", "turn_id"))
def process_chat_turn(turn_id, delivery_token):
    process_turn(turn_id, delivery_token)
