"""Versioned, approved declarative printer profiles (no endpoint executor)."""
import uuid
import hashlib
import json
import re

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class _PrinterProfileRevisionQuerySet(models.QuerySet):
    IMMUTABLE_FIELDS = {
        'id', 'pk', 'profile', 'profile_id', 'revision', 'friendly_name', 'description',
        'change_reason', 'configuration', 'configuration_sha256', 'software_package',
        'software_package_id', 'created_by', 'created_by_id', 'created_by_snapshot', 'created_at',
    }
    GOVERNANCE_FIELDS = {
        'status', 'approved_by', 'approved_by_id', 'approved_by_snapshot', 'approved_at',
        'approval_reason', 'revoked_by', 'revoked_by_id', 'revoked_by_snapshot',
        'revoked_at', 'revocation_reason', 'superseded_at',
    }
    ACTOR_REFERENCE_FIELDS = {'created_by', 'created_by_id', 'approved_by', 'approved_by_id',
                             'revoked_by', 'revoked_by_id'}

    def update(self, **kwargs):
        protected = (self.IMMUTABLE_FIELDS | self.GOVERNANCE_FIELDS).intersection(kwargs)
        # SET_NULL cleanup after deleting a user may clear only the FK; the
        # immutable username snapshot remains the durable historical identity.
        forbidden = {name for name in protected
                     if not (name in self.ACTOR_REFERENCE_FIELDS and kwargs[name] is None)}
        if forbidden:
            raise ValidationError('Printer profile revisions must be changed through governed transitions.')
        return super().update(**kwargs)

    def delete(self):
        raise ValidationError('Printer profile revision history is retained.')


class PrinterProfile(models.Model):
    """Stable profile identity; each material edit creates a new revision."""

    STATUS_DRAFT = 'draft'
    STATUS_APPROVED = 'approved'
    STATUS_REVOKED = 'revoked'
    STATUS_CHOICES = [(value, value.title()) for value in (STATUS_DRAFT, STATUS_APPROVED, STATUS_REVOKED)]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    friendly_name = models.CharField(max_length=180)
    current_revision = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='printer_profiles_created')
    created_by_snapshot = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['friendly_name', 'id']
        permissions = [
            ('approve_printerprofile', 'Approve a printer profile revision'),
            ('revoke_printerprofile', 'Revoke a printer profile revision'),
        ]
        indexes = [models.Index(fields=['status', 'friendly_name'])]
        constraints = [models.CheckConstraint(condition=models.Q(status__in=['draft', 'approved', 'revoked']),
                                              name='printer_profile_status_valid')]

    def __str__(self):
        return self.friendly_name


class PrinterProfileRevision(models.Model):
    """Revision content is immutable; governance state can advance one way."""

    STATUS_DRAFT = 'draft'
    STATUS_APPROVED = 'approved'
    STATUS_REVOKED = 'revoked'
    STATUS_SUPERSEDED = 'superseded'
    STATUS_CHOICES = [(value, value.title()) for value in
                      (STATUS_DRAFT, STATUS_APPROVED, STATUS_REVOKED, STATUS_SUPERSEDED)]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    profile = models.ForeignKey(PrinterProfile, on_delete=models.PROTECT, related_name='revisions')
    revision = models.PositiveIntegerField()
    friendly_name = models.CharField(max_length=180)
    description = models.CharField(max_length=1000, blank=True)
    change_reason = models.CharField(max_length=500)
    configuration = models.JSONField(default=dict)
    configuration_sha256 = models.CharField(max_length=64)
    # Binary storage remains in SoftwarePackageRecord. The JSON snapshot also
    # captures its exact revision/hash so replacement cannot rewrite history.
    software_package = models.ForeignKey('SoftwarePackageRecord', null=True, blank=True,
                                         on_delete=models.PROTECT, related_name='printer_profile_revisions')
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='printer_profile_revisions_created')
    created_by_snapshot = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name='printer_profile_revisions_approved')
    approved_by_snapshot = models.CharField(max_length=150, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    approval_reason = models.CharField(max_length=500, blank=True)
    revoked_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='printer_profile_revisions_revoked')
    revoked_by_snapshot = models.CharField(max_length=150, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revocation_reason = models.CharField(max_length=500, blank=True)
    superseded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-revision']
        indexes = [models.Index(fields=['profile', '-revision']),
                   models.Index(fields=['status', 'created_at'])]
        constraints = [
            models.UniqueConstraint(fields=['profile', 'revision'], name='uniq_printer_profile_revision'),
            models.CheckConstraint(condition=models.Q(status__in=['draft', 'approved', 'revoked', 'superseded']),
                                   name='printer_profile_revision_status_valid'),
            models.CheckConstraint(condition=models.Q(configuration_sha256__regex=r'^[0-9a-f]{64}$'),
                                   name='printer_profile_config_hash_valid'),
        ]

    IMMUTABLE_FIELDS = ('profile_id', 'revision', 'friendly_name', 'description', 'change_reason', 'configuration',
                        'configuration_sha256', 'software_package_id', 'created_by_id',
                        'created_by_snapshot', 'created_at')
    objects = models.Manager.from_queryset(_PrinterProfileRevisionQuerySet)()

    def save(self, *args, **kwargs):
        if not isinstance(self.configuration, dict):
            raise ValidationError('Printer profile configuration must be an object.')
        canonical = json.dumps(self.configuration, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
        expected_hash = hashlib.sha256(canonical).hexdigest()
        if not re.fullmatch(r'[0-9a-f]{64}', self.configuration_sha256 or '') or self.configuration_sha256 != expected_hash:
            raise ValidationError('Printer profile configuration hash does not match its content.')
        if self._state.adding and (self.status != self.STATUS_DRAFT or any((self.approved_at, self.revoked_at, self.superseded_at))):
            raise ValidationError('A printer profile revision must be created as a draft.')
        if not self._state.adding:
            previous = type(self).objects.filter(pk=self.pk).first()
            if previous:
                if any(getattr(previous, name) != getattr(self, name) for name in self.IMMUTABLE_FIELDS):
                    raise ValidationError('Printer profile revision content is immutable.')
                allowed = {
                    self.STATUS_DRAFT: {self.STATUS_DRAFT, self.STATUS_APPROVED, self.STATUS_SUPERSEDED},
                    self.STATUS_APPROVED: {self.STATUS_APPROVED, self.STATUS_REVOKED, self.STATUS_SUPERSEDED},
                    self.STATUS_REVOKED: {self.STATUS_REVOKED},
                    self.STATUS_SUPERSEDED: {self.STATUS_SUPERSEDED},
                }
                if self.status not in allowed.get(previous.status, set()):
                    raise ValidationError('Invalid printer profile revision state transition.')
                governance = ('approved_by_id', 'approved_by_snapshot', 'approved_at', 'approval_reason',
                              'revoked_by_id', 'revoked_by_snapshot', 'revoked_at', 'revocation_reason',
                              'superseded_at')
                if previous.status == self.STATUS_DRAFT and self.status == self.STATUS_APPROVED:
                    if (not self.approved_by_id or not self.approved_at or not self.approved_by_snapshot or not self.approval_reason
                            or any(getattr(previous, name) != getattr(self, name) for name in
                                   ('revoked_by_id', 'revoked_by_snapshot', 'revoked_at', 'revocation_reason', 'superseded_at'))):
                        raise ValidationError('Approval requires immutable actor, time and reason metadata.')
                elif previous.status in {self.STATUS_DRAFT, self.STATUS_APPROVED} and self.status == self.STATUS_SUPERSEDED:
                    if any(getattr(previous, name) != getattr(self, name) for name in
                           ('approved_by_id', 'approved_by_snapshot', 'approved_at', 'approval_reason',
                            'revoked_by_id', 'revoked_by_snapshot', 'revoked_at', 'revocation_reason')):
                        raise ValidationError('Superseding a revision cannot rewrite governance metadata.')
                    if not self.superseded_at:
                        raise ValidationError('Superseding a revision requires a timestamp.')
                elif previous.status == self.STATUS_APPROVED and self.status == self.STATUS_REVOKED:
                    if (not self.revoked_by_id or not self.revoked_at or not self.revoked_by_snapshot or not self.revocation_reason
                            or any(getattr(previous, name) != getattr(self, name) for name in
                                   ('approved_by_id', 'approved_by_snapshot', 'approved_at', 'approval_reason', 'superseded_at'))):
                        raise ValidationError('Revocation requires immutable actor, time and reason metadata.')
                elif any(getattr(previous, name) != getattr(self, name) for name in governance):
                    raise ValidationError('Printer profile revision governance metadata is immutable.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Printer profile revision history is retained.')

    def __str__(self):
        return f'{self.friendly_name} r{self.revision}'
