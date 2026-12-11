from functools import partial

from django.db import transaction
from django.db.models.signals import post_delete

from core.storage import (
    case_storage_key,
    complete_file_deletion,
    schedule_original_deletion,
)
from phone.models import CallEvidenceAttachment

post_delete.connect(
    schedule_original_deletion,
    sender=CallEvidenceAttachment,
    dispatch_uid="phone_original_cleanup",
)

post_delete.connect(
    schedule_original_deletion,
    sender="phone.MessageImportFile",
    dispatch_uid="phone_message_import_file_cleanup",
)


def delete_instagram_staging(sender, instance, using, **kwargs):
    schedule_original_deletion(sender, instance, using)
    # Publication clears this key in the transaction that retains its evidence.
    key = instance.permanent_key
    if key and case_storage_key(key, instance.case_id):
        from core.models import PendingFileDeletion

        pending = PendingFileDeletion.objects.using(using).create(
            case_id=instance.case_id, storage_key=key
        )
        transaction.on_commit(
            partial(complete_file_deletion, pending, using, instance.file.storage),
            using=using,
            robust=True,
        )


post_delete.connect(
    delete_instagram_staging,
    sender="phone.InstagramStagedFile",
    dispatch_uid="phone_instagram_staged_file_cleanup",
)
