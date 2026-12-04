from __future__ import annotations

import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("accounts", "0054_profile_totp_last_timecode"),
    ]

    operations = [
        migrations.CreateModel(
            name="WriteKeyRotation",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("version", models.PositiveIntegerField()),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Overlap active"),
                            ("expired", "Overlap expired"),
                            ("completed", "Completed"),
                            ("rolled_back", "Rolled back"),
                            ("revoked", "Revoked"),
                        ],
                        db_index=True,
                        default="pending",
                        max_length=20,
                    ),
                ),
                ("old_key_hash", models.CharField(max_length=128)),
                ("new_key_hash", models.CharField(max_length=128)),
                ("new_key_prefix", models.CharField(db_index=True, max_length=8)),
                ("overlap_seconds", models.PositiveIntegerField(default=600)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("expires_at", models.DateTimeField(db_index=True)),
                ("expired_at", models.DateTimeField(blank=True, null=True)),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                ("rolled_back_at", models.DateTimeField(blank=True, null=True)),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="write_key_rotations_created",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "project",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="write_key_rotations",
                        to="accounts.project",
                    ),
                ),
            ],
            options={
                "ordering": ["-version"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("project", "version"),
                        name="accounts_wkr_project_ver_uniq",
                    ),
                ],
                "indexes": [
                    models.Index(
                        fields=("project", "status", "expires_at"),
                        name="accounts_wkr_proj_status_idx",
                    ),
                ],
            },
        ),
        migrations.AddField(
            model_name="project",
            name="write_key_version",
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddField(
            model_name="project",
            name="active_write_rotation",
            field=models.OneToOneField(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="active_project",
                to="accounts.writekeyrotation",
            ),
        ),
    ]
