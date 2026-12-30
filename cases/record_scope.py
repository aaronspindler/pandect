"""Case ownership paths shared by export and deletion.

The first path selects records for one case. Before deleting, check every
additional relationship to avoid affecting records outside that boundary.
"""

CASE_PATHS = {
    "core.analysisreportindex": ("result__case_id", "result__run__case_id"),
    "cases.case": ("pk",),
    "cases.casedigest": ("subscription__case_id",),
    "cases.followupchange": ("task__case_id",),
    "image.assignmentreview": (
        "case_id",
        "event__case_id",
        "schedule__case_id",
        "report__case_id",
    ),
    "core.timecomparison": (
        "case_id",
        "member__case_id",
        "member__trip__case_id",
        "member__input__case_id",
        "result__case_id",
        "result__run__case_id",
    ),
    "text.eventdatereview": (
        "case_id",
        "result__case_id",
        "result__run__case_id",
        "reference_result__case_id",
        "reference_result__run__case_id",
    ),
    "text.writtenattribution": ("case_id", "person__case_id"),
    "core.chatanalysisproposal": (
        "parent__case_id",
        "parent__chat__case_id",
        "document__case_id",
    ),
    "core.extractionreuse": ("case_id", "run__case_id"),
    "core.chatturn": ("case_id", "chat__case_id"),
    "core.chatselectionmember": ("turn__case_id", "turn__chat__case_id"),
    "core.chatsource": ("case_id", "turn__case_id", "turn__chat__case_id"),
    "core.chatmatch": (
        "case_id",
        "turn__case_id",
        "source__case_id",
        "source__turn__case_id",
    ),
    "core.importantnote": ("item__case_id",),
    "core.hostedsearchrefreshresult": (
        "refresh__index__case_key",
        "result__case_id",
    ),
    "document.travelmanifest": ("case_id", "document__case_id"),
    "document.travelerlink": (
        "manifest__case_id",
        "manifest__document__case_id",
        "person__case_id",
    ),
    "geo.pointofinterest": ("person__case_id",),
    "geo.tripaddressassessment": ("case_id", "lookup__case_id", "lookup__run__case_id"),
    "geo.tripaddressassessmentsource": (
        "case_id",
        "assessment__case_id",
        "assessment__lookup__case_id",
        "assessment__lookup__run__case_id",
        "observation__case_id",
        "observation__vehicle__case_id",
    ),
    "geo.vehiclelocationgpslink": (
        "case_id",
        "document__case_id",
        "observation__case_id",
        "observation__vehicle__case_id",
        "observation__import_batch__case_id",
        "observation__import_batch__document__case_id",
    ),
    "geo.vehiclelocationimportrow": ("batch__case_id",),
    "geo.deviceassociationreview": (
        "case_id",
        "first_row__batch__case_id",
        "first_row__batch__document__case_id",
        "second_row__batch__case_id",
        "second_row__batch__document__case_id",
    ),
    "phone.callhistoryimport": ("case_id", "source__case_id", "document__case_id"),
    "phone.callhistoryrow": (
        "batch__case_id",
        "batch__source__case_id",
        "batch__document__case_id",
    ),
    "phone.callpersonlink": (
        "row__batch__case_id",
        "row__batch__source__case_id",
        "row__batch__document__case_id",
        "person__case_id",
    ),
    "phone.dailyconversationreport": ("case_id", "pair__case_id"),
    "phone.conversationgrouping": (
        "case_id",
        "batch__case_id",
        "first_person__case_id",
        "second_person__case_id",
    ),
    "phone.conversationgroupingrequest": (
        "case_id",
        "batch__case_id",
        "grouping__case_id",
    ),
    "phone.conversationmessagegroup": (
        "case_id",
        "sender__case_id",
        "recipient__case_id",
    ),
    "phone.conversationmessagemembership": ("group__case_id", "message__case_id"),
    "phone.conversationsession": ("case_id", "grouping__case_id"),
    "phone.communicationcontext": (
        "case_id",
        "message__case_id",
        "source_document__case_id",
    ),
    "phone.instagramsource": ("thread__case_id", "document__case_id"),
    "phone.instagramstagedfile": ("case_id", "review__case_id"),
    "phone.messageimageattachment": (
        "context__case_id",
        "context__source_document__case_id",
        "context__message__case_id",
    ),
    "phone.messageimportfile": (
        "case_id",
        "preview__case_id",
        "source_document__case_id",
    ),
    "phone.conversationsessionmember": (
        "case_id",
        "session__case_id",
        "message__case_id",
    ),
    "phone.screenshotimportreview": ("run__case_id",),
    "phone.screenshotmessagecontext": ("case_id", "message__case_id"),
    "phone.screenshotmessagesource": ("case_id", "message__case_id", "image__case_id"),
    "socialmedia.telegramreview": (
        "case_id",
        "capture__case_id",
        "capture__document__case_id",
    ),
    "socialmedia.socialaccount": ("person__case_id",),
    "socialmedia.sherlockscan": ("person__case_id",),
    "socialmedia.sherlockcandidate": ("person__case_id",),
    "socialmedia.sherlocksiteresult": ("scan__person__case_id",),
    "socialmedia.sherlockreview": (
        "candidate__person__case_id",
        "scan__person__case_id",
    ),
}


def case_paths(model):
    if model._meta.label_lower in CASE_PATHS:
        return CASE_PATHS[model._meta.label_lower]
    return ("case_id",) if hasattr(model, "case_id") else ()
