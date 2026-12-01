"""Central Authenticode publisher trust records and signed per-endpoint snapshots."""
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


PUBLISHER_OPERATION_SCOPES = (
    'msi:install', 'msi:update', 'msi:uninstall',
    'exe:install', 'exe:update', 'exe:uninstall',
)


class _PublisherPolicyRevisionQuerySet(models.QuerySet):
    IMMUTABLE_FIELDS = {'endpoint_uuid_snapshot', 'machine_id_snapshot', 'sequence', 'envelope',
                        'policy_sha256', 'signature_b64', 'signing_key_id', 'issued_at', 'expires_at',
                        'created_by'}

    def update(self, **kwargs):
        if self.IMMUTABLE_FIELDS.intersection(kwargs):
            raise ValidationError('Signed publisher policy revisions are immutable.')
        return super().update(**kwargs)

    def delete(self):
        raise ValidationError('Signed publisher policy revisions are retained as audit history.')


class _PublisherPolicyRevisionManager(models.Manager.from_queryset(_PublisherPolicyRevisionQuerySet)):
    pass


class SoftwarePublisherRecord(models.Model):
    STATUS_DRAFT = 'draft'
    STATUS_APPROVED = 'approved'
    STATUS_REVOKED = 'revoked'
    STATUS_CHOICES = [(STATUS_DRAFT, 'Draft'), (STATUS_APPROVED, 'Approved'), (STATUS_REVOKED, 'Revoked')]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    friendly_name = models.CharField(max_length=180)
    certificate_pem = models.TextField()
    fingerprint_sha256 = models.CharField(max_length=64, unique=True)
    subject = models.CharField(max_length=1000)
    issuer = models.CharField(max_length=1000)
    serial_number = models.CharField(max_length=160)
    not_before = models.DateTimeField()
    not_after = models.DateTimeField()
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    replaces = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT,
                                 related_name='renewals')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                                   related_name='software_publishers_created')
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name='software_publishers_approved')
    approved_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='software_publishers_revoked')
    revoked_at = models.DateTimeField(null=True, blank=True)
    reason = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['friendly_name', 'fingerprint_sha256']
        permissions = [
            ('approve_softwarepublisher', 'Approve an Authenticode publisher'),
            ('revoke_softwarepublisher', 'Revoke an Authenticode publisher'),
            ('assign_softwarepublisher', 'Assign an Authenticode publisher trust scope'),
            ('synchronize_softwarepublisherpolicy', 'Request publisher policy synchronization'),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(status__in=['draft', 'approved', 'revoked']),
                                   name='software_publisher_status_valid'),
            models.CheckConstraint(condition=models.Q(fingerprint_sha256__regex=r'^[0-9a-f]{64}$'),
                                   name='software_publisher_fingerprint_valid'),
        ]

    def __str__(self):
        return self.friendly_name


class SoftwarePublisherGrant(models.Model):
    SCOPE_GLOBAL = 'global'
    SCOPE_ENDPOINT = 'endpoint'
    SCOPE_CHOICES = [(SCOPE_GLOBAL, 'Global'), (SCOPE_ENDPOINT, 'Endpoint')]
    STATUS_DRAFT = 'draft'
    STATUS_APPROVED = 'approved'
    STATUS_REVOKED = 'revoked'
    STATUS_CHOICES = [(STATUS_DRAFT, 'Draft'), (STATUS_APPROVED, 'Approved'), (STATUS_REVOKED, 'Revoked')]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    publisher = models.ForeignKey(SoftwarePublisherRecord, on_delete=models.PROTECT, related_name='grants')
    scope = models.CharField(max_length=16, choices=SCOPE_CHOICES)
    endpoint = models.ForeignKey('AgentMachine', null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name='software_publisher_grants')
    endpoint_uuid_snapshot = models.UUIDField(null=True, blank=True)
    machine_id_snapshot = models.CharField(max_length=255, blank=True)
    operation_scopes = models.JSONField(default=list)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                                   related_name='software_publisher_grants_created')
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name='software_publisher_grants_approved')
    approved_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='software_publisher_grants_revoked')
    revoked_at = models.DateTimeField(null=True, blank=True)
    reason = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['publisher__friendly_name', 'scope', 'endpoint_uuid_snapshot']
        indexes = [models.Index(fields=['scope', 'status']),
                   models.Index(fields=['endpoint_uuid_snapshot', 'status'])]
        constraints = [
            models.CheckConstraint(condition=models.Q(scope__in=['global', 'endpoint']),
                                   name='software_publisher_grant_scope_valid'),
            models.CheckConstraint(condition=models.Q(status__in=['draft', 'approved', 'revoked']),
                                   name='software_publisher_grant_status_valid'),
        ]

    def clean(self):
        if self.scope == self.SCOPE_GLOBAL and (self.endpoint_id or self.endpoint_uuid_snapshot or self.machine_id_snapshot):
            raise ValidationError({'scope': 'A global grant cannot contain an endpoint identity.'})
        if self.scope == self.SCOPE_ENDPOINT and (not self.endpoint_uuid_snapshot or not self.machine_id_snapshot):
            raise ValidationError({'endpoint_uuid_snapshot': 'Endpoint grants require UUID and machine_id snapshots.'})
        if (not isinstance(self.operation_scopes, list) or not self.operation_scopes
                or any(not isinstance(item, str) for item in self.operation_scopes)
                or len(set(self.operation_scopes)) != len(self.operation_scopes)
                or set(self.operation_scopes) - set(PUBLISHER_OPERATION_SCOPES)):
            raise ValidationError({'operation_scopes': 'Invalid publisher operation scopes.'})


class SoftwarePublisherPolicyRevision(models.Model):
    STATUS_QUEUED = 'queued'
    STATUS_SENT = 'sent'
    STATUS_APPLIED = 'applied'
    STATUS_FAILED = 'failed'
    STATUS_EXPIRED = 'expired'
    STATUS_CANCELLED = 'cancelled'
    STATUS_CHOICES = [(value, value.title()) for value in (
        STATUS_QUEUED, STATUS_SENT, STATUS_APPLIED, STATUS_FAILED, STATUS_EXPIRED, STATUS_CANCELLED,
    )]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    endpoint = models.ForeignKey('AgentMachine', null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name='software_publisher_policy_revisions')
    endpoint_uuid_snapshot = models.UUIDField()
    machine_id_snapshot = models.CharField(max_length=255)
    sequence = models.PositiveBigIntegerField()
    envelope = models.JSONField()
    policy_sha256 = models.CharField(max_length=64)
    signature_b64 = models.TextField()
    signing_key_id = models.CharField(max_length=100)
    issued_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_QUEUED)
    job = models.OneToOneField('AgentJob', null=True, blank=True, on_delete=models.SET_NULL,
                               related_name='software_publisher_policy_revision')
    applied_at = models.DateTimeField(null=True, blank=True)
    applied_sha256 = models.CharField(max_length=64, blank=True)
    failure_code = models.CharField(max_length=80, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='software_publisher_policy_revisions_created')
    reason = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    objects = _PublisherPolicyRevisionManager()

    class Meta:
        ordering = ['-sequence']
        indexes = [models.Index(fields=['endpoint_uuid_snapshot', '-sequence']),
                   models.Index(fields=['status', 'expires_at'])]
        constraints = [models.UniqueConstraint(fields=['endpoint_uuid_snapshot', 'sequence'],
                                                name='uniq_publisher_policy_endpoint_seq'),
                       models.CheckConstraint(condition=models.Q(policy_sha256__regex=r'^[0-9a-f]{64}$'),
                                              name='publisher_policy_hash_valid'),
                       models.CheckConstraint(condition=models.Q(status__in=['queued','sent','applied','failed','expired','cancelled']),
                                              name='publisher_policy_sync_status_valid')]

    def delete(self, *args, **kwargs):
        raise ValidationError('Signed publisher policy revisions are retained as audit history.')

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            previous = type(self).objects.get(pk=self.pk)
            immutable = ('endpoint_uuid_snapshot', 'machine_id_snapshot', 'sequence', 'envelope',
                         'policy_sha256', 'signature_b64', 'signing_key_id', 'issued_at', 'expires_at',
                         'created_by_id', 'reason')
            if any(getattr(previous, name) != getattr(self, name) for name in immutable):
                raise ValueError('software_publisher_policy_revision_immutable')
        super().save(*args, **kwargs)


class SoftwarePublisherPolicyReconciliationState(models.Model):
    """Durable round-robin cursor for bounded fleet reconciliation."""
    key = models.CharField(max_length=40, primary_key=True, default='fleet')
    last_endpoint_uuid = models.UUIDField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(key='fleet'),
                                              name='publisher_policy_cursor_singleton')]
