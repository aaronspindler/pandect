"""Disambiguate case records in selectors without changing saved source labels."""

from collections import Counter

from people.models import Person


def record_labels(records):
    records = list(records)
    labels = {str(row.pk): str(row) for row in records}
    repeated = Counter(label.casefold() for label in labels.values())
    for row in records:
        name = str(row)
        if repeated[name.casefold()] > 1:
            details = (
                (row.phone_number, row.email)
                if isinstance(row, Person)
                else (row.license_plate, row.vin[-6:])
            )
            labels[str(row.pk)] = " · ".join(
                dict.fromkeys(value for value in (name, *details) if value)
            )
    repeated = Counter(label.casefold() for label in labels.values())
    for key, label in labels.items():
        if repeated[label.casefold()] > 1:
            labels[key] = f"{label} · {key[:8]}"
    return labels


def set_record_choices(field, queryset):
    """Keep Django's case-scoped validation and render the same roster once."""
    field.queryset = queryset
    labels = record_labels(queryset)
    choices = [("", field.empty_label)] if field.empty_label is not None else []
    field.choices = [*choices, *labels.items()]
    return labels
