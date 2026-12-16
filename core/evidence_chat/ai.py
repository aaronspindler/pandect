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
    from core.case_search import ranking
    from core.case_search.cloudflare import configured_destination

    # Questions approved before the expanded note and suggestion scope must
    # be resubmitted. A changed search account or namespace also needs review.
    route = configured_destination() or {}
    identity = (
        f"case-search-v2\n{case.external_ai_revision}\n{case.search_index_deleted}\n"
        f"{agent_url}\n"
        f"{route.get('account', '')}\n{route.get('namespace', '')}"
    )
    if not case.search_index_deleted and (rank := ranking.execution()):
        identity += f"\npassages-v1\n{rank['gateway']}\n{rank['model']}"
    return sha256(identity.encode()).hexdigest()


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
