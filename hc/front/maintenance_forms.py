from __future__ import annotations

from datetime import datetime

from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone

from hc.api.models import Maintenance

DATETIME_INPUT_FORMATS = [
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
]


class MaintenanceForm(forms.ModelForm):
    starts_at = forms.DateTimeField(
        input_formats=DATETIME_INPUT_FORMATS,
        widget=forms.DateTimeInput(
            attrs={
                "class": "form-control",
                "type": "datetime-local",
                "step": "1",
                "required": True,
            },
            format="%Y-%m-%dT%H:%M:%S",
        ),
    )
    ends_at = forms.DateTimeField(
        input_formats=DATETIME_INPUT_FORMATS,
        widget=forms.DateTimeInput(
            attrs={
                "class": "form-control",
                "type": "datetime-local",
                "step": "1",
                "required": True,
            },
            format="%Y-%m-%dT%H:%M:%S",
        ),
    )

    class Meta:
        model = Maintenance
        fields = ("name", "starts_at", "ends_at")
        labels = {
            "name": "Window name",
            "starts_at": "Start (UTC)",
            "ends_at": "End (UTC)",
        }
        widgets = {
            "name": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "maxlength": "200",
                    "placeholder": "e.g. Database upgrade",
                    "required": True,
                }
            ),
        }

    def clean_name(self) -> str:
        name = self.cleaned_data["name"].strip()
        if not name:
            raise ValidationError("Please enter a maintenance window name.")
        return name

    def clean(self) -> dict[str, object]:
        cleaned = super().clean()
        starts_at = cleaned.get("starts_at")
        ends_at = cleaned.get("ends_at")

        if not isinstance(starts_at, datetime) or not isinstance(ends_at, datetime):
            return cleaned

        if timezone.is_naive(starts_at):
            cleaned["starts_at"] = timezone.make_aware(starts_at, timezone.utc)
        if timezone.is_naive(ends_at):
            cleaned["ends_at"] = timezone.make_aware(ends_at, timezone.utc)

        if cleaned["ends_at"] <= cleaned["starts_at"]:
            raise ValidationError(
                "The maintenance end time must be after the start time."
            )

        if (cleaned["ends_at"] - cleaned["starts_at"]).days > 366:
            raise ValidationError(
                "A maintenance window cannot be longer than one year."
            )

        return cleaned
