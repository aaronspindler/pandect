"""Shared analysis source selection and submission."""

from uuid import uuid4

from django import forms
from django.conf import settings

from core.analysis.approval import transfer_confirmation, transfer_details
from core.analysis.manual import selected_analysis_variants
from core.analysis.operations import OPERATIONS
from core.analysis.readiness import configuration_readiness, source_readiness
from core.analysis.source_picker import EXTRACTIONS_BY_KIND, source_choices
from text.analysis.claim_comparison import EXTRACTIONS as CLAIM_EXTRACTIONS
from text.analysis.passages import MAX_SOURCES as PASSAGE_MAX_SOURCES
from ui.forms import localize_datetime_labels


class BaseAnalysisForm(forms.Form):
    operation = forms.ChoiceField(
        choices=[(key, value.label) for key, value in OPERATIONS.items()],
        widget=forms.HiddenInput,
    )

    submission_id = forms.UUIDField(initial=uuid4, widget=forms.HiddenInput)

    sources = forms.MultipleChoiceField(
        label="Retained sources", widget=forms.CheckboxSelectMultiple
    )

    operation_fields = {}
    task_fields_by_operation = {}

    def __init__(
        self,
        *args,
        case,
        operation,
        query="",
        actor=None,
        evidence=None,
        sources_page=1,
        sources_cursor="",
        sources_reverse=False,
        selected_sources=(),
        related=None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.operation_name = operation
        self.parameter_names = self.operation_fields.get(operation, ())
        self.task_field_names = self.task_fields_by_operation.get(operation, ())
        self.assumption_names = tuple(
            name for name in self.parameter_names if name not in self.task_field_names
        )
        active_fields = {"operation", "submission_id", "sources", *self.parameter_names}
        self.fields = {
            name: field for name, field in self.fields.items() if name in active_fields
        }
        self.refresh_processing_notice(case, actor)
        self.fields["operation"].initial = operation
        selected = (
            self.data.getlist("sources")
            if self.is_bound and hasattr(self.data, "getlist")
            else self.data.get("sources", [])
            if self.is_bound
            else selected_sources
        )
        self.sources_cursor = sources_cursor
        self.sources_reverse = sources_reverse
        from core.case_search.discovery import discover

        self.matches = discover(case, actor, query)
        self.search_notice = self.matches.notice
        self.related = related
        extractions = (
            CLAIM_EXTRACTIONS
            if operation in {"claim_comparison", "source_dependence"}
            else EXTRACTIONS_BY_KIND
        )
        self.source_page = source_choices(
            case,
            operation,
            "" if self.search_notice else query,
            evidence=evidence,
            matched=self.matches,
            page=sources_page,
            cursor=sources_cursor,
            reverse=sources_reverse,
            selected=selected[: settings.PANDECT_ANALYSIS_MAX_SOURCES],
            extractions_by_kind=extractions,
        )
        current = dict(self.source_page)
        if not self.search_notice:
            self.matches.load_excerpts(case, actor, query, current)
        self.related_choices = {}
        if related and related.evidence:
            choices = source_choices(
                case,
                operation,
                query,
                evidence=evidence,
                matched=related,
                extractions_by_kind=extractions,
            )
            self.related_choices = {
                token: label for token, label in choices if token not in current
            }
            current.update(self.related_choices)
        self.retained_sources = [
            (value, label)
            for value, label in self.source_page.retained
            if value not in current
        ]
        choices = [*current.items(), *self.retained_sources]
        self.fields["sources"].choices = choices
        available = dict(choices)
        self.unavailable_sources = [
            token for token in dict.fromkeys(selected) if token not in available
        ]
        self.readiness = source_readiness(case, operation, choices)
        if evidence is not None and choices:
            self.initial["sources"] = [choices[0][0]]
        localize_datetime_labels(self)

    def refresh_processing_notice(self, case, actor):
        operation = self.operation_name
        routes = [route for _, route in selected_analysis_variants(case, operation, {})]
        self.processing_unavailable = not routes
        self.transfers = transfer_details(routes)
        self.route_token = (
            transfer_confirmation(case, actor, operation, routes) if actor else ""
        )
        self.includes_local = any(
            route is None or route["location"] == "local" for route in routes
        )
        self.configuration_readiness = (
            configuration_readiness(operation, case=case)
            if self.processing_unavailable
            else ""
        )

    @property
    def assumptions(self):
        return [self[name] for name in self.assumption_names]

    @property
    def task_fields(self):
        return [self[name] for name in self.task_field_names]

    def parameter_values(self):
        return {}

    def parameters(self):
        return self.parameter_values()

    def clean(self):
        data = super().clean()
        if (
            self.operation_name
            in {
                "copied_text",
                "colocation",
                "travel_discrepancies",
                "location_conflicts",
            }
            and "sources" in data
            and len(set(data["sources"])) < 2
        ):
            self.add_error(
                "sources", "Choose at least two different sources to compare."
            )
        limit = settings.PANDECT_ANALYSIS_MAX_SOURCES
        if self.operation_name == "copied_text":
            limit = min(limit, PASSAGE_MAX_SOURCES)
        if len(data.get("sources", [])) > limit:
            self.add_error(
                "sources",
                f"Choose at most {limit} sources for one analysis.",
            )
        blocked = [
            self.readiness[value]["label"]
            for value in data.get("sources", [])
            if self.readiness.get(value, {}).get("blocking")
        ]
        if blocked:
            self.add_error(
                "sources",
                "Resolve the selected sources before analysis: "
                + ", ".join(dict.fromkeys(blocked))
                + ". No sources were dropped from your selection.",
            )
        return data
