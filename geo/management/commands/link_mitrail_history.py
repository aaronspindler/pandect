import json
from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.http import Http404

from core.analysis.errors import AnalysisError
from geo.mitrail_history import link_history


class Command(BaseCommand):
    help = "Link miTrail Detailed History GPS rows to existing case observations."

    def add_arguments(self, parser):
        parser.add_argument("paths", nargs="+")
        parser.add_argument("--case", dest="case_id", required=True, type=UUID)
        parser.add_argument("--actor", dest="actor_id", required=True, type=UUID)
        parser.add_argument("--timezone", dest="timezone_name", required=True)
        parser.add_argument(
            "--observation-time-offset-minutes",
            type=int,
            default=0,
            help="Minutes to add to both CSV timestamps before matching.",
        )
        parser.add_argument(
            "--apply", action="store_true", help="Retain originals and exact links."
        )

    def handle(
        self,
        *,
        case_id,
        actor_id,
        timezone_name,
        paths,
        apply,
        observation_time_offset_minutes,
        **options,
    ):
        try:
            counts = link_history(
                actor_id,
                case_id,
                paths,
                timezone_name,
                apply=apply,
                observation_time_offset_minutes=observation_time_offset_minutes,
            )
        except (Http404, PermissionDenied) as error:
            raise CommandError(
                "An active, verified case owner or editor is required."
            ) from error
        except (OSError, AnalysisError) as error:
            raise CommandError(
                "A Detailed History source could not be verified or read."
            ) from error
        except ValidationError as error:
            raise CommandError(" ".join(error.messages)) from error
        self.stdout.write(
            json.dumps({"mode": "apply" if apply else "preview", **counts})
        )
