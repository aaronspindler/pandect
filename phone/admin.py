import json
from collections import Counter
from uuid import UUID

from django.contrib import admin, messages
from django.contrib.admin.templatetags.admin_urls import add_preserved_filters
from django.core.exceptions import PermissionDenied
from django.db.models import F, Q
from django.db.models.functions import Greatest, Least
from django.http import StreamingHttpResponse
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.decorators import method_decorator
from django.utils.html import format_html
from django.views.decorators.http import require_http_methods

from cases.admin_access import CaseScopedReadOnlyAdmin
from cases.permissions import accessible_cases
from core.evidence.admin import EvidenceAdmin
from core.evidence.queries import same_case_evidence
from people.models import Person
from phone.conversation_deletion import (
    confirm_conversation_deletion,
    conversation_label,
    get_conversation_deletion,
    get_conversation_deletion_target,
    instagram_deletion_thread,
    start_conversation_deletion,
)
from phone.conversation_instances import instance_url
from phone.conversations import pair_messages, reported_pair
from phone.forms import (
    FaceTimeEvidenceForm,
    PhoneCallEvidenceForm,
    TextMessageEvidenceForm,
)
from phone.models import (
    CallEvidenceAttachment,
    CommunicationContext,
    ConversationGrouping,
    ConversationGroupingRequest,
    ConversationSession,
    FaceTimeEvidence,
    PhoneCallEvidence,
    TextMessageEvidence,
)
from phone.saved_sessions import valid_sessions
from ui.navigation import call_attachment_url


class CallAttachmentInline(admin.StackedInline):
    model = CallEvidenceAttachment
    extra = 0
    can_delete = False
    fields = readonly_fields = (
        "transcript",
        "original_file",
        "uploaded_by",
        "created_at",
        "sha256",
        "audio_sha256",
        "inspect",
    )

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        if obj is None:
            parent_model = self.model._meta.get_field(self.fk_name).related_model
            return request.user.has_perm(
                f"{parent_model._meta.app_label}.view_{parent_model._meta.model_name}"
            ) or request.user.has_perm(
                f"{parent_model._meta.app_label}.change_{parent_model._meta.model_name}"
            )
        return (
            request.user.has_perm(f"{obj._meta.app_label}.view_{obj._meta.model_name}")
            or request.user.has_perm(
                f"{obj._meta.app_label}.change_{obj._meta.model_name}"
            )
        ) and (
            obj.case.owner_id == request.user.pk
            or obj.case.memberships.filter(user=request.user).exists()
        )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .filter(case__in=accessible_cases(request.user))
            .filter(
                Q(phone_call__case_id=F("case_id")) | Q(facetime__case_id=F("case_id"))
            )
        )

    @admin.display(description="Original audio")
    def original_file(self, obj):
        return obj.original_filename or "No audio supplied"

    @admin.display(description="Private evidence workflow")
    def inspect(self, obj):
        url = call_attachment_url(
            obj.case_id,
            "phone-call" if obj.phone_call_id else "facetime",
            obj.phone_call_id or obj.facetime_id,
            obj.pk,
        )
        return format_html(
            '<a href="{}">Inspect or add retained material</a>',
            url,
        )


class PhoneCallAttachmentInline(CallAttachmentInline):
    fk_name = "phone_call"


class FaceTimeAttachmentInline(CallAttachmentInline):
    fk_name = "facetime"


def _message_filter_people(messages):
    return (
        Person.objects.using(messages.db)
        .select_related("case")
        .only("first_name", "last_name", "email", "phone_number", "case__name")
    )


class MessageParticipantFilter(admin.SimpleListFilter):
    def has_output(self):
        # Keep applying a selected filter even after its choices disappear.
        return self.value() is not None or super().has_output()

    @staticmethod
    def disambiguate_labels(choices):
        counts = Counter(label for _, label in choices)
        return [
            (
                value,
                f"{label} [{value.replace(',', ', ')}]" if counts[label] > 1 else label,
            )
            for value, label in choices
        ]


class MessageSenderFilter(MessageParticipantFilter):
    title = "sender"
    parameter_name = "sender"

    def lookups(self, request, model_admin):
        messages = model_admin.get_queryset(request)
        senders = _message_filter_people(messages).filter(
            pk__in=messages.order_by().values("sender_id")
        )
        return self.disambiguate_labels(
            [(str(sender.pk), f"{sender} ({sender.case})") for sender in senders]
        )

    def queryset(self, request, queryset):
        if self.value() is None:
            return queryset
        try:
            sender_id = UUID(self.value())
        except ValueError:
            return queryset.none()
        return queryset.filter(sender_id=sender_id)


class MessageConversationFilter(MessageParticipantFilter):
    title = "conversation pair"
    parameter_name = "conversation_pair"

    def lookups(self, request, model_admin):
        messages = model_admin.get_queryset(request)
        pairs = list(
            messages.filter(recipient_id__isnull=False)
            .order_by()
            .values_list(
                Least("sender_id", "recipient_id"),
                Greatest("sender_id", "recipient_id"),
            )
            .distinct()
        )
        people = _message_filter_people(messages).in_bulk(
            {person_id for pair in pairs for person_id in pair}
        )
        choices = []
        for first_id, second_id in pairs:
            if first_id not in people or second_id not in people:
                continue
            first, second = people[first_id], people[second_id]
            names = sorted((str(first), str(second)), key=str.casefold)
            choices.append(
                (f"{first_id},{second_id}", f"{' ↔ '.join(names)} ({first.case})")
            )
        return sorted(
            self.disambiguate_labels(choices), key=lambda choice: choice[1].casefold()
        )

    def queryset(self, request, queryset):
        if self.value() is None:
            return queryset
        try:
            first_id, second_id = map(UUID, self.value().split(","))
        except ValueError:
            return queryset.none()
        return queryset.filter(reported_pair(first_id, second_id))


@admin.register(TextMessageEvidence)
class TextMessageEvidenceAdmin(EvidenceAdmin):
    kind = "text-message"
    original_fields = TextMessageEvidenceForm.original_fields
    type_fields = TextMessageEvidenceForm.type_fields
    list_filter = (
        MessageSenderFilter,
        MessageConversationFilter,
        *EvidenceAdmin.list_filter,
    )
    # Django adds a separate aggregate expression for each filter choice.
    show_facets = admin.ShowFacets.NEVER

    def get_urls(self):
        return [
            path(
                "<uuid:message_id>/delete-conversation/",
                self.admin_site.admin_view(self.delete_conversation_view),
                name="phone_textmessageevidence_delete_conversation",
            ),
            path(
                "conversation-deletion/<uuid:deletion_id>/",
                self.admin_site.admin_view(self.conversation_deletion_view),
                name="phone_textmessageevidence_conversation_deletion",
            ),
            *super().get_urls(),
        ]

    @method_decorator(require_http_methods(["GET", "POST"]))
    def delete_conversation_view(self, request, message_id):
        if not self.has_delete_permission(request):
            raise PermissionDenied
        if request.method == "POST":
            job = start_conversation_deletion(request.user, message_id)
            return self._conversation_deletion_redirect(request, job.pk)
        message = get_conversation_deletion_target(request.user, message_id)
        instagram_thread = instagram_deletion_thread(message)
        return self._conversation_deletion_page(
            request,
            case=message.case,
            label=conversation_label(message, instagram_thread=instagram_thread),
            anchor_id=message.pk,
            is_group=message.recipient_id is None,
            is_instagram=instagram_thread is not None,
        )

    @method_decorator(require_http_methods(["GET", "POST"]))
    def conversation_deletion_view(self, request, deletion_id):
        if not self.has_delete_permission(request):
            raise PermissionDenied
        if request.method == "POST" and request.POST.get("confirm") == "yes":
            confirm_conversation_deletion(
                request.user, deletion_id, request.POST.get("fingerprint", "")
            )
            return self._conversation_deletion_redirect(request, deletion_id)
        download = request.method == "GET" and request.GET.get("download") == "manifest"
        job = get_conversation_deletion(
            request.user, deletion_id, include_entries=download
        )
        if download and job.status == "review":
            return self._conversation_deletion_manifest(job)
        if request.method == "POST":
            self.message_user(
                request, "Check the confirmation box to continue.", level=messages.ERROR
            )
        anchor_id = None
        if (
            job.status != "done"
            and self.get_queryset(request).filter(pk=job.anchor_id).exists()
        ):
            anchor_id = job.anchor_id
        return self._conversation_deletion_page(
            request,
            job=job,
            case=job.case,
            label=job.label,
            anchor_id=anchor_id,
            is_group=job.second_id is None,
            is_instagram=job.target_kind == "instagram",
        )

    def _conversation_deletion_redirect(self, request, deletion_id):
        url = reverse(
            "admin:phone_textmessageevidence_conversation_deletion",
            args=(deletion_id,),
            current_app=self.admin_site.name,
        )
        return redirect(
            add_preserved_filters(
                {
                    "opts": self.opts,
                    "preserved_filters": self.get_preserved_filters(request),
                },
                url,
            )
        )

    def _conversation_deletion_page(self, request, **context):
        request.current_app = self.admin_site.name
        return TemplateResponse(
            request,
            "phone/admin/conversation_deletion.html",
            {
                **self.admin_site.each_context(request),
                "opts": self.opts,
                "title": "Delete conversation messages",
                "preserved_filters": self.get_preserved_filters(request),
                **context,
            },
        )

    @staticmethod
    def _conversation_deletion_manifest(job):
        response = StreamingHttpResponse(
            json.JSONEncoder().iterencode(
                {
                    "schema": "pandect.conversation-deletion.v1",
                    "case_id": str(job.case_id),
                    "fingerprint": job.fingerprint,
                    "message_count": job.message_count,
                    "counts": job.counts,
                    "entries": job.entries,
                }
            ),
            content_type="application/octet-stream",
        )
        response["Content-Disposition"] = (
            f'attachment; filename="conversation-deletion-{job.pk}.json"'
        )
        response["X-Content-Type-Options"] = "nosniff"
        return response


class CallEvidenceAdmin(EvidenceAdmin):
    def get_inlines(self, request, obj=None):
        return self.inlines if obj is not None and obj.attachments.exists() else ()


@admin.register(PhoneCallEvidence)
class PhoneCallEvidenceAdmin(CallEvidenceAdmin):
    kind = "phone-call"
    original_fields = PhoneCallEvidenceForm.original_fields
    type_fields = PhoneCallEvidenceForm.type_fields
    inlines = (PhoneCallAttachmentInline,)


@admin.register(FaceTimeEvidence)
class FaceTimeEvidenceAdmin(CallEvidenceAdmin):
    kind = "facetime"
    original_fields = FaceTimeEvidenceForm.original_fields
    type_fields = FaceTimeEvidenceForm.type_fields
    inlines = (FaceTimeAttachmentInline,)


@admin.register(CommunicationContext)
class CommunicationContextAdmin(CaseScopedReadOnlyAdmin):
    list_display = ("message", "case", "source_document", "source_row", "created_at")
    list_filter = ("created_at",)
    search_fields = ("=id", "=message__id", "source_document__title", "case__name")
    fields = (
        "id",
        "case",
        "message",
        "source_document",
        "import_run",
        "source_row",
        "source_start",
        "source_end",
        "source_sha256",
        "parser_version",
        "timezone",
        "created_at",
        "message_link",
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .filter(
                message__case_id=F("case_id"),
                message__in=same_case_evidence(TextMessageEvidence.objects.all()),
                source_document__case_id=F("case_id"),
                source_document__sha256=F("source_sha256"),
            )
            .filter(Q(import_run__isnull=True) | Q(import_run__case_id=F("case_id")))
            .select_related("message", "source_document", "import_run")
            .defer(
                "participants",
                "account_identifiers",
                "attachments",
                "source_context",
                "message__body",
                "import_run__inputs",
                "import_run__parameters",
            )
        )

    @admin.display(description="Investigation workflow")
    def message_link(self, obj):
        url = reverse(
            "core:evidence:detail",
            args=(obj.case_id, "text-message", obj.message_id),
        )
        return format_html('<a href="{}">Open retained message</a>', url)


def _same_case_groupings(queryset):
    return queryset.filter(
        batch__case_id=F("case_id"),
        first_person__case_id=F("case_id"),
        second_person__case_id=F("case_id"),
    )


@admin.register(ConversationGrouping)
class ConversationGroupingAdmin(CaseScopedReadOnlyAdmin):
    list_display = (
        "first_person",
        "second_person",
        "case",
        "source_count",
        "processed_count",
        "published_at",
    )
    list_filter = ("published_at",)
    search_fields = (
        "=id",
        "=batch__id",
        "case__name",
        "first_person__first_name",
        "first_person__last_name",
        "second_person__first_name",
        "second_person__last_name",
    )
    fields = (
        "id",
        "case",
        "batch",
        "first_person",
        "second_person",
        "method_version",
        "source_count",
        "processed_count",
        "published_at",
        "published_by",
        "sessions_link",
    )

    def get_queryset(self, request):
        return (
            _same_case_groupings(super().get_queryset(request))
            .select_related("batch", "first_person", "second_person", "published_by")
            .defer("parameters", "cursor", "batch__scope", "batch__preparation_errors")
        )

    @admin.display(description="Investigation workflow")
    def sessions_link(self, obj):
        url = reverse(
            "phone:conversation_detail",
            args=(obj.case_id, obj.first_person_id, obj.second_person_id),
            query={"tab": "instances"},
        )
        return format_html('<a href="{}">Open sessions and summaries</a>', url)


@admin.register(ConversationGroupingRequest)
class ConversationGroupingRequestAdmin(CaseScopedReadOnlyAdmin):
    list_display = ("grouping", "case", "batch", "error_code")
    search_fields = ("=id", "=grouping__id", "=batch__id", "case__name", "error_code")
    fields = ("id", "case", "grouping", "batch", "error_code")

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .filter(
                batch__case_id=F("case_id"),
                grouping__case_id=F("case_id"),
                grouping__in=_same_case_groupings(ConversationGrouping.objects.all()),
            )
            .select_related("grouping", "batch")
            .defer(
                "grouping__parameters",
                "grouping__cursor",
                "batch__scope",
                "batch__preparation_errors",
            )
        )


@admin.register(ConversationSession)
class ConversationSessionAdmin(CaseScopedReadOnlyAdmin):
    list_display = ("grouping", "case", "first_at", "last_at", "message_count")
    list_filter = ("first_at",)
    search_fields = ("=id", "=grouping__id", "case__name")
    fields = (
        "id",
        "case",
        "grouping",
        "first_at",
        "last_at",
        "message_count",
        "boundary_reason",
        "session_link",
    )
    ordering = ("-first_at", "pk")

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .filter(
                grouping__case_id=F("case_id"),
                grouping__published_at__isnull=False,
                grouping__in=_same_case_groupings(ConversationGrouping.objects.all()),
            )
            .select_related("grouping")
            .defer("grouping__parameters", "grouping__cursor")
        )

    @admin.display(description="Investigation workflow")
    def session_link(self, obj):
        grouping = obj.grouping
        pair = (grouping.first_person_id, grouping.second_person_id)
        messages = pair_messages(obj.case, *pair)
        if valid_sessions(obj.case, messages).filter(pk=obj.pk).exists():
            url = instance_url(obj.case, pair, obj.pk)
            return format_html('<a href="{}">Open saved session and messages</a>', url)
        url = reverse(
            "phone:conversation_detail",
            args=(obj.case_id, *pair),
            query={"tab": "instances"},
        )
        return format_html('<a href="{}">Open available sessions</a>', url)
