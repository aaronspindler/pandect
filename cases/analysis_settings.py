"""Case-owner settings for external services and model assignments."""

import logging
from dataclasses import dataclass
from functools import partial
from uuid import uuid4

from django.db import transaction
from django.http import Http404

from .forms import CaseAISettingsForm
from .models import Case
from .permissions import get_case

logger = logging.getLogger("pandect.cases")


@dataclass
class AISettingsChange:
    case: Case
    form: CaseAISettingsForm
    outcome: str


def _publish_change(case, updates):
    from core.case_search.lifecycle import case_setting_changed
    from phone.message_lead_jobs import wake_message_lead_scan

    toggled = "external_ai_enabled" in updates
    if toggled:
        updates["external_ai_revision"] = uuid4()
        if updates["external_ai_enabled"]:
            # Only an actual off-to-on transition releases the deletion hold.
            updates["search_index_deleted"] = False
    for field, value in updates.items():
        setattr(case, field, value)
    case.save(update_fields=updates)
    if toggled:
        case_setting_changed(case)
    wake_message_lead_scan(case.pk)
    if case.daily_reports_enabled:
        from phone.daily_tasks import wake_case_daily_analysis

        wake_case_daily_analysis(case.pk)


@transaction.atomic
def change_ai_settings(actor, case_id, data):
    case = get_case(actor, case_id, owner=True, lock=True)
    action = data.get("action", "save")
    if action not in {"enable", "disable", "save"}:
        raise Http404("Case action not found.")

    # The service switch saves independently of the model assignments.
    form_data = (
        data if action == "save" else {"confirmation": data.get("confirmation", "")}
    )
    form = CaseAISettingsForm(form_data, case=case)
    if not form.is_valid():
        return AISettingsChange(case, form, "stale" if form.stale else "invalid")

    if action == "save":
        updates = {
            "external_analysis_models": form.proposed_models(),
            "external_analysis_efforts": form.proposed_efforts(),
        }
        event = "case_ai_settings_updated"
    else:
        updates = {"external_ai_enabled": action == "enable"}
        event = (
            "case_external_services_enabled"
            if action == "enable"
            else "case_external_services_disabled"
        )
    if any(getattr(case, field) != value for field, value in updates.items()):
        _publish_change(case, updates)
        transaction.on_commit(
            partial(logger.info, "event=%s target=Case/%s", event, case.pk)
        )
    return AISettingsChange(case, form, "saved")
