"""Signed identity and shared row accounting for an evidence deletion plan."""

from collections import Counter
from dataclasses import dataclass, field

from django.core import signing
from django.db.models.deletion import Collector

CASE_CONFLICT = (
    "Related material has inconsistent case links. "
    "Ask an operator to correct them before deleting this evidence."
)
SALT = "core.evidence.deletion-inventory"


@dataclass
class DeletionPlan:
    items: list
    kind: str
    collector: Collector | None
    entries: list = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)
    fingerprint: str = ""
    blocker: str = ""
    analysis_count: int = 0
    affected_vehicle_ids: set = field(default_factory=set)
    message_source_updates: list = field(default_factory=list)
    refresh_message_ids: set = field(default_factory=set)
    clear_source_descriptions: set = field(default_factory=set)
    inventory_bytes: int = 0

    @property
    def item(self):
        return self.items[0]

    def revision(self, actor):
        return signing.dumps(self._identity(actor), salt=SALT)

    def _identity(self, actor):
        return [
            str(actor.pk),
            str(self.item.case_id),
            self.kind,
            sorted(str(item.pk) for item in self.items),
            self.fingerprint,
        ]

    def matches(self, revision, actor):
        try:
            return signing.loads(revision, salt=SALT) == self._identity(actor)
        except signing.BadSignature, TypeError, ValueError:
            return False


def bounded_rows(rows, collector):
    results = list(rows[: collector.rows_left + 1])
    collector.reserve(len(results))
    return results
