"""Explicit fields of the version 1 case graph, ordered for local publication."""

# Each entry names wire fields; deployed model additions do not widen the format.
FIELDS = {
    "cases.case": (
        "id owner_id created_at name description updated_at reporting_timezone"
    ),
    "cases.followup": "id case_id question gap sources",
    "cases.followupchange": (
        "id task_id number created_at actor_id assignee_id due_on status sources"
    ),
    "cases.briefrevision": (
        "id case_id brief_id number author_id created_at reviewed_by_id reviewed_at "
        "title cutoff conclusion questions exhibits"
    ),
    "people.person": (
        "id case_id first_name last_name phone_number email address notes "
        "created_at updated_at"
    ),
    "vehicle.vehicle": (
        "id case_id make model year color license_plate vin notes created_at updated_at"
    ),
    "geo.pointofinterest": (
        "id person_id kind custom_label latitude longitude address source notes "
        "created_by_id created_at updated_at"
    ),
    "socialmedia.socialaccount": (
        "id person_id platform username source created_at updated_at"
    ),
    "socialmedia.sherlockscan": (
        "id person_id requested_by_id status username sherlock_version catalogue "
        "error_code created_at started_at finished_at"
    ),
    "socialmedia.sherlockcandidate": (
        "id person_id site username profile_url status social_account_id"
    ),
    "socialmedia.sherlocksiteresult": "id scan_id site status candidate_id is_new",
    "socialmedia.sherlockreview": (
        "id candidate_id scan_id reviewed_by_id reviewed_at decision evidence_kind "
        "evidence_id evidence_title evidence_sha256"
    ),
    "socialmedia.publiccapture": (
        "id case_id hit_id text_id image_id document_id source_url collected_at "
        "claimed_author published_at"
    ),
    "socialmedia.telegramreview": (
        "id case_id capture_id source_row channel_id post_id revision person_id "
        "reason reviewed_by_id reviewed_at"
    ),
    "audio.audioevidence": (
        "id case_id uploaded_by_id created_at edited_at title description source "
        "source_url source_description collected_at sha256 submission_id "
        "is_archived archive_changed_at archive_changed_by_id file "
        "original_filename byte_size declared_content_type duration sample_rate "
        "channel_count"
    ),
    "document.documentevidence": (
        "id case_id uploaded_by_id created_at edited_at title description source "
        "source_url source_description collected_at sha256 submission_id "
        "is_archived archive_changed_at archive_changed_by_id file "
        "original_filename byte_size declared_content_type page_count"
    ),
    "document.travelmanifest": (
        "id case_id document_id source_sha256 profile rows reviewed_by_id created_at"
    ),
    "document.travelerlink": "id manifest_id source_row person_id",
    "image.imageevidence": (
        "id case_id uploaded_by_id created_at edited_at title description source "
        "source_url source_description collected_at sha256 submission_id "
        "is_archived archive_changed_at archive_changed_by_id file "
        "original_filename byte_size declared_content_type width height"
    ),
    "text.textevidence": (
        "id case_id uploaded_by_id created_at edited_at title description source "
        "source_url source_description collected_at sha256 submission_id "
        "is_archived archive_changed_at archive_changed_by_id body language"
    ),
    "geo.locationevidence": (
        "id case_id uploaded_by_id created_at edited_at title description source "
        "source_url source_description collected_at sha256 submission_id "
        "is_archived archive_changed_at archive_changed_by_id address latitude "
        "longitude observed_at"
    ),
    "geo.personlocationevidence": (
        "id case_id uploaded_by_id created_at edited_at title description source "
        "source_url source_description collected_at sha256 submission_id "
        "is_archived archive_changed_at archive_changed_by_id address latitude "
        "longitude observed_at person_id"
    ),
    "geo.vehiclelocationimport": (
        "id case_id uploaded_by_id submission_id document_id timezone "
        "parser_version created_at completed_at vehicle_mapping "
        "selected_vehicle_id status phase requested_by_id attempts started_at "
        "finished_at row_count processed_rows invalid_count duplicate_count groups "
        "error_code duplicates_confirmed"
    ),
    "geo.vehiclelocationimportrow": (
        "id batch_id number group_index raw observed_at received_at speed_kmh "
        "errors duplicate fingerprint"
    ),
    "geo.deviceassociationreview": (
        "id case_id first_row_id second_row_id method source_sha256 "
        "reviewed_by_id decision reviewed_at"
    ),
    "geo.vehiclelocationevidence": (
        "id case_id uploaded_by_id created_at edited_at title description source "
        "source_url source_description collected_at sha256 submission_id "
        "is_archived archive_changed_at archive_changed_by_id address latitude "
        "longitude observed_at vehicle_id import_batch_id source_row raw_row "
        "raw_fingerprint speed_kmh received_at"
    ),
    "geo.vehiclelocationgpslink": (
        "id case_id observation_id document_id source_row observation_sha256 "
        "latitude longitude timezone observation_time_offset_minutes created_at"
    ),
    "phone.callimportsource": "id case_id label created_by_id",
    "phone.callhistoryimport": (
        "id case_id document_id source_id source_sha256 source_label "
        "uploaded_by_id requested_by_id submission_id timezone parser_version "
        "status error attempts selection created_at updated_at"
    ),
    "phone.callhistoryrow": (
        "id batch_id number raw kind direction occurred_at duration identifier "
        "fingerprint issue disposition overlap_candidates"
    ),
    "phone.callpersonlink": "id row_id role person_id linked_by_id created_at",
    "phone.phonecallevidence": (
        "id case_id uploaded_by_id created_at edited_at title description source "
        "source_url source_description collected_at sha256 submission_id "
        "is_archived archive_changed_at archive_changed_by_id occurred_at "
        "sender_id recipient_id import_row_id duration"
    ),
    "phone.facetimeevidence": (
        "id case_id uploaded_by_id created_at edited_at title description source "
        "source_url source_description collected_at sha256 submission_id "
        "is_archived archive_changed_at archive_changed_by_id occurred_at "
        "sender_id recipient_id import_row_id duration"
    ),
    "phone.callevidenceattachment": (
        "id case_id phone_call_id facetime_id uploaded_by_id created_at "
        "submission_id transcript file original_filename byte_size "
        "declared_content_type audio_sha256 sha256"
    ),
    "phone.textmessageevidence": (
        "id case_id uploaded_by_id created_at edited_at title description source "
        "source_url source_description collected_at sha256 submission_id "
        "is_archived archive_changed_at archive_changed_by_id sender_id "
        "occurred_at recipient_id group_source_id body image_source_anchor "
        "voice_note_id"
    ),
    "core.caseanalysisbatch": (
        "id case_id requested_by_id submission_id status source_kind "
        "processed_sources unavailable_sources queued_runs error_code "
        "preparation_errors scope created_at"
    ),
    "core.analysisrun": (
        "id case_id requested_by_id operation method_version parameters inputs "
        "equivalence_key batch_id submission_id previous_run_id "
        "external_processing status stage progress attempts error_code created_at "
        "started_at finished_at failure_acknowledged_at failure_acknowledged_by_id"
    ),
    "core.analysisresult": "id case_id run_id data provenance created_at",
    "core.analysisfinding": (
        "id case_id result_id item_index label preview search_text weak match_kind "
        "match_key match_digest match_version review_signal repeat_key "
        "hidden_from_catalogue"
    ),
    "core.analysisfindingsource": (
        "id case_id finding_id source_id kind evidence_id attachment_id source_sha256"
    ),
    "core.analysisreview": (
        "id case_id result_id reviewed_by_id decision comment item_index created_at"
    ),
    "core.extractedpassage": (
        "id case_id result_id kind evidence_id evidence_sha256 attachment_id text "
        "item_index anchors"
    ),
    "image.assignmentreview": (
        "id case_id event_id schedule_id report_id kind resource snapshot "
        "reviewed_by_id created_at current"
    ),
    "text.eventdatereview": (
        "id case_id result_id item_index reference_result_id reference_index "
        "snapshot selected reviewed_by_id created_at current"
    ),
    "text.writtenattribution": (
        "id case_id person_id text_evidence_id passage_id start end source_sha256 "
        "text_sha256 confirmed attributed_by_id created_at updated_at"
    ),
    "core.analysisartifact": (
        "id case_id result_id source_id kind file sha256 width height metadata"
    ),
    "core.extractionreuse": (
        "id case_id run_id requested_by_id submission_id batch_id parameters"
    ),
    "core.narrativerelationship": (
        "id case_id result_id item_index fingerprint evidence_id subject predicate "
        "object qualification locator start quote available_at"
    ),
    "core.savedselection": (
        "id case_id name members working_set revision created_by_id updated_by_id "
        "created_at updated_at"
    ),
    "phone.communicationcontext": (
        "id case_id message_id primary_message_id linked_existing "
        "source_document_id import_run_id source_sha256 source_row source_start "
        "source_end parser_version timezone raw_sender raw_recipient raw_timestamp "
        "native_message_id native_id_unique native_thread_id reply_to_id "
        "participants account_identifiers attachments source_context created_at"
    ),
    "phone.instagramthread": "id case_id title thread_path created_at",
    "phone.instagramsource": "id thread_id document_id page_number path",
    "phone.messageimageattachment": (
        "id context_id image_id audio_id document_id part path kind"
    ),
    "phone.screenshotimportreview": "id run_id revision state updated_at",
    "phone.screenshotmessagecontext": (
        "id case_id message_id import_id position app method_version model "
        "estimated_date estimated_at time_zone time_label time_region "
        "time_source_kind time_source_id time_source_sha256 time_set_by_id "
        "time_set_at"
    ),
    "phone.screenshotmessagesource": (
        "id case_id message_id image_id source_sha256 position region raw_text "
        "side partial"
    ),
    "phone.conversationmessagegroup": (
        "id case_id sender_id recipient_id anchor_id created_at"
    ),
    "phone.conversationmessagemembership": (
        "id group_id message_id is_anchor_copy created_at matched_by_id "
        "matched_at removed_at removed_by_id"
    ),
    "phone.conversationpairrevision": "id case_id first_person_id second_person_id",
    "phone.dailyconversationreport": (
        "id case_id pair_id day configuration digest source_ids source_count "
        "current status attempt result updated_at"
    ),
    "phone.conversationgrouping": (
        "id case_id batch_id first_person_id second_person_id parameters "
        "method_version source_count scope_digest processed_count processed_digest "
        "published_at published_by_id"
    ),
    "phone.conversationgroupingrequest": "id case_id batch_id grouping_id error_code",
    "phone.conversationsession": (
        "id case_id grouping_id stream_key start_ordinal boundary_reason first_at "
        "last_at message_count membership_digest"
    ),
    "phone.conversationsessionmember": (
        "id case_id session_id message_id ordinal sha256 context_id_snapshot "
        "continuation_reason parent_message_id elapsed_seconds"
    ),
    "geo.vehicletripstate": "id case_id vehicle_id revision current_generation_id",
    "geo.vehicletripgeneration": (
        "id case_id vehicle_id state_id revision method_version requested_by_id "
        "previous_generation_id status attempts total_sources processed_sources "
        "metrics error_code created_at started_at finished_at geocode_status "
        "geocode_attempts geocode_requested_by_id geocode_error_code "
        "geocode_assessment_revision"
    ),
    "geo.vehicletrip": (
        "id case_id vehicle_id generation_id evidence_state kind ordinal start_at "
        "end_at source_count largest_gap_seconds basis"
    ),
    "geo.vehicletripinput": (
        "id case_id generation_id observation_id ordinal sha256 snapshot"
    ),
    "geo.vehicletripsource": "id case_id trip_id input_id ordinal gap_seconds",
    "core.timecomparison": (
        "id case_id reviewed_by_id created_at phone_call_id facetime_id member_id "
        "result_id rows timezone window_minutes version fingerprint"
    ),
    "geo.tripaddressassessment": (
        "id case_id lookup_id finding_index method_version register_revision "
        "outcome reason position attribution details retry_attempted_at "
        "reviewed_by_id reviewed_at created_at updated_at"
    ),
    "geo.tripaddressassessmentsource": (
        "id case_id assessment_id observation_id sha256"
    ),
    "core.evidencechat": "id case_id created_by_id title created_at",
    "core.chatturn": (
        "id case_id chat_id asked_by_id review_of_id review_requests ordinal "
        "question include_archived submission_id status mode execution created_at "
        "started_at completed_at answer plan model_usage activity total reviewed "
        "gaps error_code"
    ),
    "core.chatsource": (
        "id case_id turn_id key record_key locator evidence_kind evidence_id "
        "result_id status gap"
    ),
    "core.chatselectionmember": (
        "id turn_id kind evidence_id event_at date_only forwarded source_version"
    ),
    "core.chatmatch": "id case_id turn_id source_id start end quote",
    "core.chatanalysisproposal": (
        "id parent_id document_id sha256 method_version purpose context status "
        "approved_by_id run_id continuation_id error_code"
    ),
    "core.importantitem": (
        "id case_id evidence_kind evidence_id finding_result_id chat_turn_id "
        "item_index marked_by_id marked_at"
    ),
    "core.importantnote": "id item_id author_id created_at body",
}

RESET_FIELDS = {
    "cases.case": (
        "daily_reports_enabled automatic_message_leads_enabled "
        "external_analysis_approval external_analysis_models "
        "external_analysis_efforts external_ai_enabled external_ai_revision "
        "search_index_deleted deletion_requested_at deletion_error"
    ),
    "socialmedia.sherlockscan": "expires_at",
    "geo.vehiclelocationimport": "job_token progress_at",
    "phone.callhistoryimport": "attempt_id is_running progress_at",
    "core.caseanalysisbatch": "source_cursor source_checkpoint",
    "core.analysisfinding": "catalogue_visibility",
    "phone.conversationpairrevision": (
        "revision display_revision daily_revision daily_configuration "
        "daily_cursor daily_complete"
    ),
    "phone.dailyconversationreport": ("execution"),
    "phone.conversationgrouping": ("cursor"),
    "geo.vehicletripgeneration": "token cursor carry geocode_cursor progress_at",
    "core.chatturn": ("approval_revision rerank_started_at delivery_token"),
    "core.chatsource": ("cursor"),
}

OMIT = {
    "accounts.historicalactor",
    "cases.caseactivity",
    "cases.casedigest",
    "cases.digestsubscription",
    "cases.caseinvitation",
    "cases.casemembership",
    "cases.casetransfer",
    "cases.casetransferdeletion",
    "cases.casetransferreceipt",
    "core.analysisreportindex",
    "core.chatroutingapproval",
    "core.deletionreview",
    "core.gatewayrequest",
    "core.graphrevision",
    "core.hostedsearchindex",
    "core.hostedsearchitem",
    "core.hostedsearchrecheck",
    "core.hostedsearchrefresh",
    "core.hostedsearchrefreshresult",
    "core.hostedsearchsource",
    "core.pendingfiledeletion",
    "phone.conversationdeletion",
    "phone.instagramreview",
    "phone.instagramstagedfile",
    "phone.messageimportfile",
}
