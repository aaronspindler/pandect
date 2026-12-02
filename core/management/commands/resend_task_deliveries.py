from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from core.celery_tasks import send_task_delivery
from core.task_delivery import TaskDelivery, TaskStatus


class Command(BaseCommand):
    help = "Resend unstarted deliveries to Redis after an outage or upgrade."

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument(
            "--unpublished",
            action="store_true",
            help="Resend all unstarted deliveries without a dispatch timestamp.",
        )
        mode.add_argument(
            "--delivery-id",
            type=UUID,
            help="Resend a specific unstarted delivery, even if already sent.",
        )

    def handle(self, *, unpublished, delivery_id, **options):
        deliveries = TaskDelivery.objects.filter(status=TaskStatus.READY)
        if unpublished:
            deliveries = deliveries.filter(published_at__isnull=True)
        else:
            deliveries = deliveries.filter(pk=delivery_id)

        sent = 0
        deliveries = deliveries.order_by("-priority", "enqueued_at", "pk")
        for delivery in deliveries.iterator():
            if not send_task_delivery(delivery):
                raise CommandError(
                    f"Sent {sent} deliveries. Unable to send {delivery.pk}. "
                    "Check Redis and run the command again."
                )
            sent += 1
        if delivery_id is not None and not sent:
            raise CommandError("No unstarted delivery found for that UUID.")
        self.stdout.write(f"Sent {sent} task deliveries to Redis.")
