from typing import NamedTuple
from uuid import uuid4

from django import forms


class QuestionStarter(NamedTuple):
    key: str
    icon: str
    label: str
    question: str


FIRST_QUESTIONS = (
    QuestionStarter(
        "find",
        "search",
        "Find a passage",
        "Which messages or passages mention a change of plans? Quote the lines.",
    ),
    QuestionStarter(
        "timeline",
        "stack",
        "Trace a timeline",
        "What sequence of events do the records support? Cite each dated source.",
    ),
    QuestionStarter(
        "compare",
        "files",
        "Compare accounts",
        "Where do accounts of the same event agree or differ? Cite each account.",
    ),
)

FOLLOW_UP_QUESTIONS = (
    QuestionStarter(
        "context",
        "message",
        "Read in context",
        "What do the records say immediately before and after the cited passages?",
    ),
    QuestionStarter(
        "uncertainty",
        "info-circle",
        "Check uncertainty",
        "Which parts of the previous reply are uncertain, and why?",
    ),
)


class QuestionForm(forms.Form):
    submission_id = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    route = forms.CharField(widget=forms.HiddenInput)
    question = forms.CharField(
        max_length=2000,
        label="Question",
        widget=forms.Textarea(attrs={"rows": 2, "data-workspace-anchor-focus": ""}),
    )

    def __init__(self, *args, follow_up=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["question"].widget.attrs["placeholder"] = (
            "Ask a follow-up question…" if follow_up else "Ask about the evidence…"
        )
