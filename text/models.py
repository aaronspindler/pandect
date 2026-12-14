import hashlib
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, router, transaction

from core.evidence.capacity import check_text_capacity
from core.models import Evidence


class TextEvidence(Evidence):
    body = models.TextField()
    language = models.CharField(max_length=35, blank=True)

    immutable_fields = (*Evidence.immutable_fields, "body")

    class Meta(Evidence.Meta):
        constraints = [
            *Evidence.Meta.constraints,
            models.CheckConstraint(
                condition=~models.Q(body=""), name="evidence_text_body_present"
            ),
        ]

    def _prepare_original(self):
        if not isinstance(self.body, str) or not self.body:
            raise ValidationError({"body": "Supply the original text."})
        self.sha256 = hashlib.sha256(self.body.encode("utf-8")).hexdigest()

    def save(self, *, using=None, **kwargs):
        if not self._state.adding:
            return super().save(using=using, **kwargs)
        using = using or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            return super().save(using=using, **kwargs)

    def _check_storage_capacity(self, using):
        check_text_capacity(self, using, len(self.body.encode("utf-8")))


class WrittenAttribution(models.Model):
    """An investigator's attribution of an exact span in retained writing."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey("cases.Case", on_delete=models.CASCADE)
    person = models.ForeignKey("people.Person", on_delete=models.RESTRICT)
    text_evidence = models.ForeignKey(
        TextEvidence, on_delete=models.CASCADE, null=True, blank=True
    )
    passage = models.ForeignKey(
        "core.ExtractedPassage", on_delete=models.CASCADE, null=True, blank=True
    )
    start = models.PositiveIntegerField()
    end = models.PositiveIntegerField()
    source_sha256 = models.CharField(max_length=64)
    text_sha256 = models.CharField(max_length=64)
    confirmed = models.BooleanField(default=False)
    attributed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(text_evidence__isnull=False, passage__isnull=True)
                    | models.Q(text_evidence__isnull=True, passage__isnull=False)
                ),
                name="written_attribution_one_source",
            ),
            models.CheckConstraint(
                condition=models.Q(start__lt=models.F("end")),
                name="written_attribution_nonempty",
            ),
            models.UniqueConstraint(
                fields=("text_evidence", "start", "end"),
                condition=models.Q(text_evidence__isnull=False),
                name="written_attribution_text_range",
            ),
            models.UniqueConstraint(
                fields=("passage", "start", "end"),
                condition=models.Q(passage__isnull=False),
                name="written_attribution_passage_range",
            ),
        ]

    def __str__(self):
        return f"Written attribution {self.pk}"

    def save(self, *args, **kwargs):
        self.clean()
        return super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        if self.person_id and self.person.case_id != self.case_id:
            raise ValidationError({"person": "Choose a person in this case."})
        if self.text_evidence_id and self.text_evidence.case_id != self.case_id:
            raise ValidationError("The attributed source must be in this case.")
        if self.passage_id and (
            self.passage.case_id != self.case_id
            or self.passage.result.case_id != self.case_id
            or self.passage.result.run.case_id != self.case_id
        ):
            raise ValidationError("The attributed source must be in this case.")


class EventDateReview(models.Model):
    """A decision about one occurrence, optionally compared with a dated correction."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    case = models.ForeignKey("cases.Case", on_delete=models.CASCADE)
    result = models.ForeignKey("core.AnalysisResult", on_delete=models.CASCADE)
    item_index = models.PositiveIntegerField()
    # The claim itself supplies the reference unless a correction is selected.
    reference_result = models.ForeignKey(
        "core.AnalysisResult", on_delete=models.CASCADE, related_name="+"
    )
    reference_index = models.PositiveIntegerField()
    snapshot = models.JSONField(default=dict)
    selected = models.PositiveSmallIntegerField(null=True, blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    # Deleting a correction must never promote a previously superseded decision.
    current = models.BooleanField(default=True)

    class Meta:
        ordering = ["-created_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=("result", "item_index"),
                condition=models.Q(current=True),
                name="one_current_event_date",
            ),
        ]

    def __str__(self):
        return f"Event date review {self.pk}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Add a new date review to change the decision.")
        self.clean()
        kwargs["force_insert"] = True
        return super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        if not isinstance(self.snapshot, dict) or not isinstance(
            self.snapshot.get("timezone"), str
        ):
            raise ValidationError("Choose a timezone for the date review.")
        candidates = self.snapshot.get("candidates")
        if not isinstance(candidates, list) or (
            self.selected is not None and not 0 <= self.selected < len(candidates)
        ):
            raise ValidationError("Choose one of the reviewed dates.")
        self._check_occurrence(
            self.result,
            self.item_index,
            self.snapshot.get("claim"),
            self.snapshot.get("clock"),
        )
        correction = self.snapshot.get("correction")
        clock = self.snapshot.get("correction_clock")
        if self.correction_key:
            reference = (
                self.result
                if self.result_id == self.reference_result_id
                else self.reference_result
            )
            self._check_occurrence(reference, self.reference_index, correction, clock)
        elif correction is not None or clock is not None:
            raise ValidationError("The correction needs its own date reference.")

    def _check_occurrence(self, result, index, wording, clock):
        """Bind saved quotations to retained inputs without recalculating readings."""
        if (
            result.case_id != self.case_id
            or result.run.case_id != self.case_id
            or result.run.operation != "entities"
            or not 0 <= index < len(result.data["items"])
        ):
            raise ValidationError("Choose a date reference from this case.")
        item = result.data["items"][index]
        if (
            item.get("label") != "Date candidate"
            or len(item.get("anchors", [])) != 1
            or not isinstance(wording, dict)
            or (clock is not None and not isinstance(clock, dict))
        ):
            raise ValidationError("Choose a reviewed date occurrence.")
        date = item["anchors"][0]
        source = next(
            (s for s in result.run.inputs if s["id"] == date["source_id"]), None
        )
        if (
            not source
            or item["source_ids"] != [source["id"]]
            or date.get("derived_result_id") != source.get("result_id")
            or not wording.get("source_sha256")
            or wording.get("source_sha256") != source["sha256"]
            or not wording.get("text_sha256")
            or wording.get("text_sha256") != item["values"]["text_sha256"]
            or wording.get("date_text") != item["text"]
        ):
            raise ValidationError("The reviewed date does not match its source.")

        # A correction marker or adjoining time can extend the quoted date.
        anchor = self._quote_anchor(wording, date)
        start, end = anchor["start"], anchor["end"]
        if (
            not start <= date["start"] < date["end"] <= end
            or wording["quote"][date["start"] - start : date["end"] - start]
            != item["text"]
        ):
            raise ValidationError("The quotation does not match the reviewed date.")
        if clock is not None and ("quote" in clock or "anchor" in clock):
            self._quote_anchor(clock, date)

    @staticmethod
    def _quote_anchor(citation, date):
        anchor = citation.get("anchor")
        if (
            not isinstance(anchor, dict)
            or type(anchor.get("start")) is not int
            or type(anchor.get("end")) is not int
            or not 0 <= anchor["start"] < anchor["end"]
            or not isinstance(citation.get("quote"), str)
            or len(citation["quote"]) != anchor["end"] - anchor["start"]
        ):
            raise ValidationError("The quotation does not match its source.")
        start, end = anchor["start"], anchor["end"]
        expected = date | {"start": start, "end": end}
        if date.get("derived_result_id"):
            # Wording stays on one extracted line. An email and its Date header
            # share one decoded passage, with offsets relative to that passage.
            parts = date.get("extraction_ranges", [])
            if len(parts) != 1:
                raise ValidationError("Choose an exact date passage.")
            part = parts[0]
            offset = date["start"] - part["start"]
            if not 0 <= offset <= start or date["end"] - offset != part["end"]:
                raise ValidationError("The date no longer matches its passage.")
            expected["extraction_ranges"] = [
                part | {"start": start - offset, "end": end - offset}
            ]
        if anchor != expected:
            raise ValidationError("The quotation does not match the date source.")
        return anchor

    @property
    def correction_key(self):
        key = self.reference_result_id, self.reference_index
        if key != (self.result_id, self.item_index):
            return key
        return None
