"""Resolve and recheck the case's current Cloudflare investigation route."""

from hashlib import sha256

from cases.external import external_services_allowed
from core.analysis.errors import AnalysisError
from core.analysis.execution import (
    inference_configured,
    snapshot_execution,
)
from core.analysis.gateway import GatewayClient

OPERATION = "evidence_chat"


def agent_route_revision(case, agent_url):
    return sha256(f"{case.external_ai_revision}\n{agent_url}".encode()).hexdigest()


def turn_execution(case):
    from .hosted_agent import agent_config

    if not external_services_allowed(case):
        raise AnalysisError("external_processing_disabled")
    agent_url = agent_config()["url"]
    execution = snapshot_execution(OPERATION, {"backend": "gateway"}, case=case)
    if execution.get("url") or not inference_configured(execution):
        raise AnalysisError("gateway_not_configured")
    return execution, agent_route_revision(case, agent_url)


def check_execution(turn, case):
    if turn_execution(case) != (turn.execution, turn.approval_revision):
        raise AnalysisError("execution_changed")


def infer(turn, authorize, prompt, schema):
    return GatewayClient(None, authorize, chat_turn=turn).infer(prompt, schema)
