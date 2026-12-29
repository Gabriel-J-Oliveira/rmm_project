import hashlib
import hmac
import secrets
import uuid
from datetime import time

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone


class TerminalAccessGrant(models.Model):
    """Explicit, expiring operator-to-endpoint authorization, separate from staff."""
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    endpoint = models.ForeignKey('AgentMachine', on_delete=models.CASCADE)
    enabled = models.BooleanField(default=True)
    allow_conpty = models.BooleanField(default=False)
    allow_admin_auth = models.BooleanField(default=False)
    expires_at = models.DateTimeField()
    inline_session_id = models.UUIDField(null=True, blank=True, db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['operator', 'endpoint'], name='terminal_grant_operator_endpoint')]


class AdminTerminalAccessGrant(models.Model):
    """Independent, short-lived authorization for elevated Windows terminal sessions."""
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='admin_terminal_grants')
    endpoint = models.ForeignKey('AgentMachine', on_delete=models.CASCADE)
    machine_id = models.CharField(max_length=255)
    enabled = models.BooleanField(default=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='admin_terminal_grants_created')
    reason = models.CharField(max_length=500)
    approval_ref = models.CharField(max_length=200)
    inline_session_id = models.UUIDField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['operator', 'endpoint'], name='admin_terminal_grant_operator_endpoint')]


class TerminalSession(models.Model):
    ACTIVE = ('awaiting_consent', 'authorized', 'connecting', 'ready')
    AUTHORIZATION_STATES = (
        ('not_applicable', 'Not applicable'), ('pending', 'Pending'), ('active', 'Active'),
        ('expired', 'Expired'), ('not_issued', 'Not issued'), ('independent_preserved', 'Independent grant preserved'),
    )
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    endpoint = models.ForeignKey('AgentMachine', on_delete=models.CASCADE)
    machine_id = models.CharField(max_length=255)
    agent_identity = models.CharField(max_length=64)
    status = models.CharField(max_length=16, default='authorized')
    mode = models.CharField(max_length=16, default='synthetic', choices=[('synthetic', 'Synthetic'), ('conpty', 'ConPTY'), ('admin_auth', 'Administrative authentication')])
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True)
    reason = models.CharField(max_length=40, blank=True)
    grant_ttl_minutes = models.PositiveSmallIntegerField(null=True, blank=True)
    admin_auth_attempt_status = models.CharField(max_length=16, blank=True)
    consent_deadline = models.DateTimeField(null=True)
    consent_at = models.DateTimeField(null=True)
    identity_sid = models.CharField(max_length=184, blank=True)
    windows_session_id = models.PositiveIntegerField(null=True)
    identity_integrity = models.PositiveIntegerField(null=True)
    windows_account_name = models.CharField(max_length=512, blank=True)
    windows_display_name = models.CharField(max_length=256, blank=True)
    inline_authorization_state = models.CharField(max_length=24, choices=AUTHORIZATION_STATES, default='not_applicable')
    authorization_ended_at = models.DateTimeField(null=True, blank=True)
    transport_owner = models.CharField(max_length=36, blank=True)
    operator_ticket_hash = models.CharField(max_length=64, blank=True)
    agent_ticket_hash = models.CharField(max_length=64, blank=True)
    operator_ticket_expires = models.DateTimeField(null=True)
    agent_ticket_expires = models.DateTimeField(null=True)
    operator_ticket_used = models.BooleanField(default=False)
    agent_ticket_used = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['endpoint'], condition=models.Q(status__in=('awaiting_consent', 'authorized', 'connecting', 'ready')), name='terminal_active_endpoint'),
            models.UniqueConstraint(fields=['operator'], condition=models.Q(status__in=('awaiting_consent', 'authorized', 'connecting', 'ready')), name='terminal_active_operator'),
        ]


SAFE_DEPLOYMENT_FAILURE_CODES = frozenset({
    'BOOTSTRAP_WINDOWS_REQUIRED',
    'BOOTSTRAP_ADMIN_REQUIRED',
    'BOOTSTRAP_HTTPS_REQUIRED',
    'BOOTSTRAP_TOKEN_REQUIRED',
    'BOOTSTRAP_TRUST_SHA_MISMATCH',
    'BOOTSTRAP_INSTALLER_FAILED',
    'BOOTSTRAP_METADATA_REQUEST_FAILED',
    'BOOTSTRAP_DOWNLOAD_FAILED',
    'BOOTSTRAP_INSTALL_METADATA_INCOMPLETE',
    'BOOTSTRAP_CONFIRMATION_REPORT_FAILED',
    'BOOTSTRAP_STATUS_REPORT_FAILED',
    'BOOTSTRAP_FAILED',
})


def hash_agent_token(token: str) -> str:
    return hmac.new(
        settings.SECRET_KEY.encode('utf-8'),
        token.encode('utf-8'),
        hashlib.sha256,
    ).hexdigest()


def generate_enrollment_token() -> str:
    return f'enroll_{secrets.token_urlsafe(32)}'


def generate_deployment_token() -> str:
    return f'deploy_{secrets.token_urlsafe(32)}'


def generate_uninstall_authorization_token() -> str:
    return f'uninstall_{secrets.token_urlsafe(32)}'


def hash_enrollment_token(token: str) -> str:
    return hmac.new(
        settings.SECRET_KEY.encode('utf-8'),
        token.encode('utf-8'),
        hashlib.sha256,
    ).hexdigest()


def generate_manual_validation_token() -> str:
    return f'manual_{secrets.token_hex(5).upper()}'


def hash_manual_validation_token(token: str) -> str:
    return hmac.new(
        settings.SECRET_KEY.encode('utf-8'),
        token.encode('utf-8'),
        hashlib.sha256,
    ).hexdigest()


class AgentMachine(models.Model):
    STATUS_ONLINE = 'online'
    STATUS_OFFLINE = 'offline'
    STATUS_UNKNOWN = 'unknown'
    STATUS_UNINSTALLED = 'uninstalled'
    STATUS_CHOICES = [
        (STATUS_ONLINE, 'Online'),
        (STATUS_OFFLINE, 'Offline'),
        (STATUS_UNKNOWN, 'Unknown'),
        (STATUS_UNINSTALLED, 'Uninstalled'),
    ]

    UPDATE_CHANNEL_DEVELOPMENT = 'development'
    UPDATE_CHANNEL_PILOT = 'pilot'
    UPDATE_CHANNEL_STABLE = 'stable'
    UPDATE_CHANNEL_CHOICES = [
        (UPDATE_CHANNEL_DEVELOPMENT, 'Development'),
        (UPDATE_CHANNEL_PILOT, 'Pilot'),
        (UPDATE_CHANNEL_STABLE, 'Stable'),
    ]

    UPDATE_POLICY_MANUAL = 'manual'
    UPDATE_POLICY_NOTIFY_ONLY = 'notify_only'
    UPDATE_POLICY_AUTOMATIC = 'automatic'
    UPDATE_POLICY_MAINTENANCE_WINDOW = 'maintenance_window'
    UPDATE_POLICY_CHOICES = [
        (UPDATE_POLICY_MANUAL, 'Manual'),
        (UPDATE_POLICY_NOTIFY_ONLY, 'Notify only'),
        (UPDATE_POLICY_AUTOMATIC, 'Automatic'),
        (UPDATE_POLICY_MAINTENANCE_WINDOW, 'Maintenance window'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    machine_id = models.CharField(max_length=255, blank=True, db_index=True)
    hostname = models.CharField(max_length=255)
    domain = models.CharField(max_length=255, blank=True)
    fqdn = models.CharField(max_length=512, blank=True)
    agent_token_hash = models.CharField(max_length=64, unique=True)
    is_active = models.BooleanField(default=True)
    status = models.CharField(
        max_length=16,
        choices=STATUS_CHOICES,
        default=STATUS_UNKNOWN,
    )
    first_seen_at = models.DateTimeField(null=True, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    last_ip = models.GenericIPAddressField(null=True, blank=True)
    last_logged_user = models.CharField(max_length=255, blank=True)
    os_name = models.CharField(max_length=255, blank=True)
    os_version = models.CharField(max_length=128, blank=True)
    windows_build = models.CharField(max_length=128, blank=True)
    manufacturer = models.CharField(max_length=255, blank=True)
    model = models.CharField(max_length=255, blank=True)
    serial_number = models.CharField(max_length=255, blank=True)
    agent_version = models.CharField(max_length=50, blank=True)
    updater_version = models.CharField(max_length=50, blank=True)
    tray_version = models.CharField(max_length=50, blank=True)
    agent_mode = models.CharField(max_length=50, blank=True)
    agent_install_path = models.CharField(max_length=255, blank=True)
    agent_task_name = models.CharField(max_length=120, blank=True)
    agent_runtime = models.CharField(max_length=80, blank=True)
    agent_runtime_version = models.CharField(max_length=80, blank=True)
    agent_update_source = models.CharField(max_length=500, blank=True)
    agent_reported_at = models.DateTimeField(null=True, blank=True)
    agent_lifecycle_status = models.CharField(max_length=30, blank=True, db_index=True)
    agent_uninstalled_at = models.DateTimeField(null=True, blank=True)
    agent_uninstalled_by = models.CharField(max_length=150, blank=True)
    agent_uninstall_source = models.CharField(max_length=30, blank=True)
    last_installed_agent_version = models.CharField(max_length=50, blank=True)
    update_channel = models.CharField(
        max_length=20,
        choices=UPDATE_CHANNEL_CHOICES,
        default=UPDATE_CHANNEL_STABLE,
        db_index=True,
    )
    auto_update_enabled = models.BooleanField(default=False)
    update_policy = models.CharField(
        max_length=30,
        choices=UPDATE_POLICY_CHOICES,
        default=UPDATE_POLICY_MANUAL,
        db_index=True,
    )
    maintenance_window_start = models.TimeField(null=True, blank=True)
    maintenance_window_end = models.TimeField(null=True, blank=True)
    maintenance_window_timezone = models.CharField(max_length=64, blank=True)
    update_paused = models.BooleanField(default=False, db_index=True)
    pinned_agent_version = models.CharField(max_length=50, blank=True, db_index=True)
    is_pilot_endpoint = models.BooleanField(default=False, db_index=True)
    rollout_groups = models.ManyToManyField(
        'AgentReleaseGroup',
        blank=True,
        related_name='endpoints',
    )
    last_update_policy_evaluation_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['hostname', 'domain']
        permissions = [
            ('uninstall_agent', 'Can authorize NightOwl Agent uninstall'),
            ('purge_agent', 'Can authorize NightOwl Agent purge'),
            ('use_homologated_operations', 'Can use homologated NightOwl endpoint operations'),
        ]
        indexes = [
            models.Index(fields=['hostname', 'domain']),
            models.Index(fields=['last_seen_at']),
        ]

    def __str__(self) -> str:
        return self.fqdn or self.hostname

    @property
    def is_authenticated(self) -> bool:
        return True

    @classmethod
    def generate_token(cls) -> str:
        return f'rmm_live_{secrets.token_urlsafe(32)}'

    def set_agent_token(self, token: str) -> None:
        self.agent_token_hash = hash_agent_token(token)

    @classmethod
    def create_with_token(cls, **kwargs):
        token = cls.generate_token()
        machine = cls(**kwargs)
        machine.set_agent_token(token)
        machine.save()
        return machine, token

    def mark_seen(self, seen_at=None) -> None:
        now = seen_at or timezone.now()
        if self.first_seen_at is None:
            self.first_seen_at = now
        self.last_seen_at = now

    @property
    def has_terminal_lifecycle(self) -> bool:
        return str(self.agent_lifecycle_status or '').lower() in {self.STATUS_UNINSTALLED, 'purged'}


class AgentReleaseGroup(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=120, unique=True)
    slug = models.SlugField(max_length=120, unique=True)
    description = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def __str__(self) -> str:
        return self.name


class AgentReleaseSigningKey(models.Model):
    STATUS_ACTIVE = 'active'
    STATUS_REVOKED = 'revoked'
    STATUS_CHOICES = [
        (STATUS_ACTIVE, 'Active'),
        (STATUS_REVOKED, 'Revoked'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    key_id = models.CharField(max_length=120, unique=True)
    algorithm = models.CharField(max_length=40, default='RSA-PSS-SHA256')
    public_key_xml = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_ACTIVE, db_index=True)
    valid_from = models.DateTimeField(null=True, blank=True)
    valid_until = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='revoked_agent_release_keys',
    )
    revocation_reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['key_id']
        indexes = [
            models.Index(fields=['key_id', 'status']),
            models.Index(fields=['status', 'valid_from', 'valid_until']),
        ]

    def __str__(self) -> str:
        return self.key_id

    @property
    def revoked(self) -> bool:
        return self.status == self.STATUS_REVOKED or self.revoked_at is not None

    def clean(self):
        super().clean()
        if self.algorithm != 'RSA-PSS-SHA256':
            raise ValidationError({'algorithm': 'Somente RSA-PSS-SHA256 e suportado para releases do agente.'})
        if self.status == self.STATUS_REVOKED and not self.revocation_reason:
            raise ValidationError({'revocation_reason': 'Revogacao de chave exige motivo.'})
        if self.status == self.STATUS_REVOKED and self.revoked_at is None:
            self.revoked_at = timezone.now()

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)


class AgentReleaseRootKey(models.Model):
    STATUS_ACTIVE = 'active'
    STATUS_REVOKED = 'revoked'
    STATUS_RETIRED = 'retired'
    STATUS_CHOICES = [
        (STATUS_ACTIVE, 'Active'),
        (STATUS_REVOKED, 'Revoked'),
        (STATUS_RETIRED, 'Retired'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    root_key_id = models.CharField(max_length=120, unique=True)
    algorithm = models.CharField(max_length=40, default='RSA-PSS-SHA256')
    public_key_xml = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_ACTIVE, db_index=True)
    valid_from = models.DateTimeField(null=True, blank=True)
    valid_until = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revocation_reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['root_key_id']
        indexes = [
            models.Index(fields=['root_key_id', 'status'], name='agents_agen_root_ke_1b449c_idx'),
            models.Index(fields=['status', 'valid_from', 'valid_until'], name='agents_agen_status_e0f6b9_idx'),
        ]

    def __str__(self) -> str:
        return self.root_key_id

    @property
    def revoked(self) -> bool:
        return self.status == self.STATUS_REVOKED or self.revoked_at is not None

    def clean(self):
        super().clean()
        if self.algorithm != 'RSA-PSS-SHA256':
            raise ValidationError({'algorithm': 'Somente RSA-PSS-SHA256 e suportado para bundles de confianca.'})
        if self.status == self.STATUS_REVOKED and not self.revocation_reason:
            raise ValidationError({'revocation_reason': 'Revogacao de raiz exige motivo.'})
        if self.status == self.STATUS_REVOKED and self.revoked_at is None:
            self.revoked_at = timezone.now()

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)


class AgentReleaseTrustBundle(models.Model):
    STATUS_DRAFT = 'draft'
    STATUS_PUBLISHED = 'published'
    STATUS_REVOKED = 'revoked'
    STATUS_SUPERSEDED = 'superseded'
    STATUS_CHOICES = [
        (STATUS_DRAFT, 'Draft'),
        (STATUS_PUBLISHED, 'Published'),
        (STATUS_REVOKED, 'Revoked'),
        (STATUS_SUPERSEDED, 'Superseded'),
    ]
    IMMUTABLE_STATUSES = {STATUS_PUBLISHED, STATUS_REVOKED, STATUS_SUPERSEDED}
    IMMUTABLE_FIELDS = {
        'bundle_version',
        'schema_version',
        'root_key_id',
        'bundle_url',
        'signature_url',
        'metadata_url',
        'bundle_sha256',
        'signature_sha256',
        'size',
        'generated_at',
        'valid_from',
        'valid_until',
    }

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    bundle_version = models.PositiveBigIntegerField(unique=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_DRAFT, db_index=True)
    schema_version = models.PositiveSmallIntegerField(default=1)
    root_key_id = models.CharField(max_length=120, db_index=True)
    bundle_url = models.URLField(max_length=1000)
    signature_url = models.URLField(max_length=1000)
    metadata_url = models.URLField(max_length=1000)
    bundle_sha256 = models.CharField(max_length=64)
    signature_sha256 = models.CharField(max_length=64)
    size = models.BigIntegerField(default=0)
    generated_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    valid_from = models.DateTimeField(null=True, blank=True)
    valid_until = models.DateTimeField(null=True, blank=True)
    active_key_ids = models.JSONField(default=list, blank=True)
    revoked_key_ids = models.JSONField(default=list, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_agent_release_trust_bundles',
    )
    revoked_at = models.DateTimeField(null=True, blank=True)
    revocation_reason = models.TextField(blank=True)
    superseded_at = models.DateTimeField(null=True, blank=True)
    superseded_reason = models.TextField(blank=True)
    replacement_bundle = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='replaced_trust_bundles',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-bundle_version']
        indexes = [
            models.Index(fields=['status', '-bundle_version'], name='agents_agen_status_3a9462_idx'),
            models.Index(fields=['root_key_id', 'status'], name='agents_agen_root_ke_c1f0f2_idx'),
            models.Index(fields=['bundle_sha256'], name='agents_agen_bundle__68959c_idx'),
        ]

    def __str__(self) -> str:
        return f'trust bundle v{self.bundle_version}'

    def clean(self):
        super().clean()
        if self.schema_version != 1:
            raise ValidationError({'schema_version': 'Somente schema_version=1 e suportado.'})
        if self.status == self.STATUS_REVOKED and not self.revocation_reason:
            raise ValidationError({'revocation_reason': 'Revogacao do bundle exige motivo.'})
        if self.status == self.STATUS_REVOKED and self.revoked_at is None:
            self.revoked_at = timezone.now()
        if self.status == self.STATUS_SUPERSEDED and (not self.replacement_bundle_id or not self.superseded_reason):
            raise ValidationError('Supersedencia exige replacement_bundle e motivo.')
        if self.valid_from and self.valid_until and self.valid_until <= self.valid_from:
            raise ValidationError('Janela de validade do bundle e invalida.')

    def save(self, *args, **kwargs):
        if self.pk:
            previous = AgentReleaseTrustBundle.objects.filter(pk=self.pk).first()
            if previous and previous.status in self.IMMUTABLE_STATUSES:
                changed = [
                    field for field in self.IMMUTABLE_FIELDS
                    if getattr(previous, field) != getattr(self, field)
                ]
                if changed:
                    raise ValidationError(
                        f'TRUST_BUNDLE_IMMUTABILITY_VIOLATION: campos imutaveis alterados: {", ".join(changed)}'
                    )
        self.full_clean()
        super().save(*args, **kwargs)


class AgentRelease(models.Model):
    CHANNEL_DEVELOPMENT = AgentMachine.UPDATE_CHANNEL_DEVELOPMENT
    CHANNEL_PILOT = AgentMachine.UPDATE_CHANNEL_PILOT
    CHANNEL_STABLE = AgentMachine.UPDATE_CHANNEL_STABLE
    CHANNEL_CHOICES = AgentMachine.UPDATE_CHANNEL_CHOICES

    STATUS_DRAFT = 'draft'
    STATUS_PUBLISHED = 'published'
    STATUS_AVAILABLE = STATUS_PUBLISHED
    STATUS_PAUSED = 'paused'
    STATUS_REVOKED = 'revoked'
    STATUS_SUPERSEDED = 'superseded'
    STATUS_CHOICES = [
        (STATUS_DRAFT, 'Draft'),
        (STATUS_PUBLISHED, 'Published'),
        (STATUS_PAUSED, 'Paused'),
        (STATUS_REVOKED, 'Revoked'),
        (STATUS_SUPERSEDED, 'Superseded'),
    ]
    IMMUTABLE_STATUSES = {STATUS_PUBLISHED, STATUS_PAUSED, STATUS_REVOKED, STATUS_SUPERSEDED}
    IMMUTABLE_FIELDS = {
        'version',
        'package_url',
        'checksum_url',
        'sha256',
        'size',
        'manifest_url',
        'manifest_sha256',
        'signature_url',
        'signature_sha256',
        'signature_key_id',
        'source_channel',
        'released_at',
        'minimum_updater_version',
    }

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    version = models.CharField(max_length=50, unique=True)
    channel = models.CharField(max_length=20, choices=CHANNEL_CHOICES, db_index=True)
    source_channel = models.CharField(max_length=20, choices=CHANNEL_CHOICES, blank=True, db_index=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_DRAFT, db_index=True)
    package_url = models.URLField(max_length=1000)
    checksum_url = models.URLField(max_length=1000, blank=True)
    sha256 = models.CharField(max_length=64)
    size = models.BigIntegerField(default=0)
    manifest_url = models.URLField(max_length=1000, blank=True)
    manifest_sha256 = models.CharField(max_length=64, blank=True)
    signature_url = models.URLField(max_length=1000, blank=True)
    signature_sha256 = models.CharField(max_length=64, blank=True)
    signature_key_id = models.CharField(max_length=120, blank=True)
    signature_valid = models.BooleanField(default=False)
    legacy_unsigned = models.BooleanField(default=True, db_index=True)
    released_at = models.DateTimeField(null=True, blank=True)
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='published_agent_releases',
    )
    minimum_updater_version = models.CharField(max_length=50, blank=True)
    stable_approval_reason = models.TextField(blank=True)
    release_notes = models.TextField(blank=True)
    rollout_percentage = models.PositiveSmallIntegerField(default=0)
    rollout_paused = models.BooleanField(default=False, db_index=True)
    mandatory = models.BooleanField(default=False)
    revoked = models.BooleanField(default=False, db_index=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='revoked_agent_releases',
    )
    revocation_reason = models.TextField(blank=True)
    superseded_at = models.DateTimeField(null=True, blank=True)
    superseded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='superseded_agent_releases',
    )
    superseded_reason = models.TextField(blank=True)
    replacement_release = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='replaced_releases',
    )
    allowed_groups = models.ManyToManyField(
        AgentReleaseGroup,
        blank=True,
        related_name='releases',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='agent_releases',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-released_at', '-created_at']
        permissions = [
            ('view_agent_release_rollout', 'Can view agent release rollout'),
            ('create_agent_release_draft', 'Can create agent release draft'),
            ('publish_agentrelease', 'Can publish agent releases'),
            ('promote_agentrelease', 'Can promote agent releases'),
            ('promote_agentrelease_stable', 'Can promote agent releases to stable'),
            ('pause_agentrelease', 'Can pause agent releases'),
            ('revoke_agentrelease', 'Can revoke agent releases'),
            ('publish_agent_release_development', 'Can publish development agent release'),
            ('promote_agent_release_pilot', 'Can promote agent release to pilot'),
            ('promote_agent_release_stable', 'Can promote agent release to stable'),
            ('pause_agent_release_rollout', 'Can pause agent release rollout'),
            ('revoke_agent_release', 'Can revoke agent release'),
            ('force_agent_update', 'Can force agent update'),
        ]
        indexes = [
            models.Index(fields=['channel', 'status', '-released_at']),
            models.Index(fields=['revoked', 'rollout_paused']),
            models.Index(fields=['version']),
            models.Index(fields=['legacy_unsigned', 'signature_valid']),
        ]

    def __str__(self) -> str:
        return f'{self.version} ({self.channel})'

    @property
    def is_published_state(self) -> bool:
        return self.status in self.IMMUTABLE_STATUSES

    @property
    def is_selectable_manually(self) -> bool:
        return self.status in {self.STATUS_PUBLISHED, self.STATUS_PAUSED, self.STATUS_SUPERSEDED} and not self.revoked

    def clean(self):
        super().clean()
        if self.rollout_percentage < 0 or self.rollout_percentage > 100:
            raise ValidationError({'rollout_percentage': 'Rollout deve estar entre 0 e 100.'})
        if self.status == self.STATUS_REVOKED:
            self.revoked = True
            if self.revoked_at is None:
                self.revoked_at = timezone.now()
        if self.revoked:
            self.status = self.STATUS_REVOKED
        if self.status == self.STATUS_PAUSED:
            self.rollout_paused = True
        if self.status == self.STATUS_PUBLISHED and self.revoked:
            raise ValidationError('Release publicada nao pode estar marcada como revogada.')
        if not self.source_channel:
            self.source_channel = self.channel
        if self.channel == self.CHANNEL_STABLE and self.status in self.IMMUTABLE_STATUSES and self.legacy_unsigned:
            raise ValidationError('Release stable nao pode ser legacy_unsigned.')
        if self.status in {self.STATUS_PUBLISHED, self.STATUS_PAUSED} and not self.legacy_unsigned:
            if not self.signature_valid:
                raise ValidationError('Release assinada precisa ter assinatura valida.')
            missing = [
                field for field in (
                    'manifest_url',
                    'manifest_sha256',
                    'signature_url',
                    'signature_sha256',
                    'signature_key_id',
                )
                if not getattr(self, field)
            ]
            if missing:
                raise ValidationError(f'Release assinada sem metadados obrigatorios: {", ".join(missing)}')

    def save(self, *args, **kwargs):
        if self.pk:
            previous = AgentRelease.objects.filter(pk=self.pk).first()
            if previous and previous.status in self.IMMUTABLE_STATUSES:
                changed = [
                    field for field in self.IMMUTABLE_FIELDS
                    if getattr(previous, field) != getattr(self, field)
                ]
                if changed:
                    raise ValidationError(
                        f'RELEASE_IMMUTABILITY_VIOLATION: campos imutaveis alterados: {", ".join(changed)}'
                    )
        self.full_clean()
        super().save(*args, **kwargs)


class AgentReleaseAudit(models.Model):
    ACTION_CREATED = 'created'
    ACTION_UPDATED = 'updated'
    ACTION_PAUSED = 'paused'
    ACTION_RESUMED = 'resumed'
    ACTION_PROMOTED = 'promoted'
    ACTION_REVOKED = 'revoked'
    ACTION_PUBLISHED = 'published'
    ACTION_ROLLOUT_CHANGED = 'rollout_changed'
    ACTION_SUPERSEDED = 'superseded'
    ACTION_IMMUTABILITY_BLOCKED = 'immutability_blocked'
    ACTION_SIGNATURE_FAILED = 'signature_failed'
    ACTION_ENDPOINT_POLICY_CHANGED = 'endpoint_policy_changed'
    ACTION_CHOICES = [
        (ACTION_CREATED, 'Created'),
        (ACTION_UPDATED, 'Updated'),
        (ACTION_PAUSED, 'Paused'),
        (ACTION_RESUMED, 'Resumed'),
        (ACTION_PROMOTED, 'Promoted'),
        (ACTION_REVOKED, 'Revoked'),
        (ACTION_PUBLISHED, 'Published'),
        (ACTION_ROLLOUT_CHANGED, 'Rollout changed'),
        (ACTION_SUPERSEDED, 'Superseded'),
        (ACTION_IMMUTABILITY_BLOCKED, 'Immutability blocked'),
        (ACTION_SIGNATURE_FAILED, 'Signature failed'),
        (ACTION_ENDPOINT_POLICY_CHANGED, 'Endpoint policy changed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='agent_release_audits',
    )
    action = models.CharField(max_length=60, choices=ACTION_CHOICES)
    release = models.ForeignKey(
        AgentRelease,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='audits',
    )
    endpoint = models.ForeignKey(
        AgentMachine,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='release_audits',
    )
    version = models.CharField(max_length=50, blank=True)
    channel_before = models.CharField(max_length=20, blank=True)
    channel_after = models.CharField(max_length=20, blank=True)
    rollout_before = models.PositiveSmallIntegerField(null=True, blank=True)
    rollout_after = models.PositiveSmallIntegerField(null=True, blank=True)
    reason = models.TextField(blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['action', '-created_at']),
            models.Index(fields=['release', '-created_at']),
            models.Index(fields=['endpoint', '-created_at']),
        ]

    def __str__(self) -> str:
        return f'{self.action} - {self.version or self.release_id}'


class AgentEnrollmentToken(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=150)
    token_hash = models.CharField(max_length=128, unique=True)
    prefix = models.CharField(max_length=30, blank=True)
    is_active = models.BooleanField(default=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    max_uses = models.PositiveIntegerField(null=True, blank=True)
    used_count = models.PositiveIntegerField(default=0)
    allowed_domain = models.CharField(max_length=150, blank=True)
    notes = models.TextField(blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['is_active', 'expires_at']),
            models.Index(fields=['allowed_domain']),
            models.Index(fields=['created_at']),
        ]

    def __str__(self) -> str:
        return f'{self.name} ({self.prefix or "sem prefixo"})'

    @property
    def is_expired(self) -> bool:
        return bool(self.expires_at and self.expires_at <= timezone.now())

    @property
    def usage_limit_reached(self) -> bool:
        return bool(self.max_uses is not None and self.used_count >= self.max_uses)

    def can_be_used(self) -> bool:
        return self.is_active and not self.is_expired and not self.usage_limit_reached

    def mark_used(self) -> None:
        self.used_count += 1
        self.last_used_at = timezone.now()
        self.save(update_fields=['used_count', 'last_used_at', 'updated_at'])

    @classmethod
    def create_with_token(cls, **kwargs):
        token = generate_enrollment_token()
        instance = cls(
            token_hash=hash_enrollment_token(token),
            prefix=token[:18],
            **kwargs,
        )
        instance.save()
        return instance, token


class AgentDeploymentBatch(models.Model):
    """Bounded authorization; only the authenticated operator may issue deployments."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=150)
    release = models.ForeignKey(AgentRelease, on_delete=models.PROTECT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    allowed_domain = models.CharField(max_length=150)
    expires_at = models.DateTimeField(db_index=True)
    max_uses = models.PositiveIntegerField()
    used_count = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

class AgentDeploymentToken(models.Model):
    PLATFORM_WINDOWS = 'windows'
    PLATFORM_CHOICES = [
        (PLATFORM_WINDOWS, 'Windows'),
    ]

    STATUS_WAITING = 'waiting'
    STATUS_INSTALLING = 'installing'
    STATUS_COMPLETED = 'completed'
    STATUS_EXPIRED = 'expired'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = [
        (STATUS_WAITING, 'Waiting'),
        (STATUS_INSTALLING, 'Installing'),
        (STATUS_COMPLETED, 'Completed'),
        (STATUS_EXPIRED, 'Expired'),
        (STATUS_FAILED, 'Failed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    platform = models.CharField(max_length=20, choices=PLATFORM_CHOICES, default=PLATFORM_WINDOWS)
    channel = models.CharField(max_length=20, choices=AgentMachine.UPDATE_CHANNEL_CHOICES)
    release = models.ForeignKey(
        AgentRelease,
        on_delete=models.PROTECT,
        related_name='deployment_tokens',
    )
    token_hash = models.CharField(max_length=128, unique=True)
    prefix = models.CharField(max_length=30, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_WAITING, db_index=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='agent_deployment_tokens',
    )
    endpoint = models.ForeignKey(
        AgentMachine,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='deployment_tokens',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    installing_at = models.DateTimeField(null=True, blank=True)
    used_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    failed_at = models.DateTimeField(null=True, blank=True)
    failure_code = models.CharField(max_length=80, blank=True)
    failure_message = models.TextField(blank=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['platform', 'status', '-created_at']),
            models.Index(fields=['release', '-created_at']),
            models.Index(fields=['expires_at', 'status']),
        ]

    def __str__(self) -> str:
        return f'{self.platform} {self.release.version} ({self.status})'

    @property
    def is_expired(self) -> bool:
        return self.expires_at <= timezone.now()

    @property
    def is_used(self) -> bool:
        return self.used_at is not None or self.status == self.STATUS_COMPLETED

    def can_be_used(self) -> bool:
        return self.status in {self.STATUS_WAITING, self.STATUS_INSTALLING} and not self.is_expired and not self.is_used

    def token_matches(self, token: str) -> bool:
        return hmac.compare_digest(self.token_hash, hash_enrollment_token(token))

    def mark_installing(self) -> None:
        if self.status == self.STATUS_WAITING:
            self.status = self.STATUS_INSTALLING
            self.installing_at = timezone.now()
            self.save(update_fields=['status', 'installing_at'])

    def mark_enrolled(self, endpoint) -> None:
        now = timezone.now()
        self.status = self.STATUS_INSTALLING
        self.endpoint = endpoint
        self.used_at = self.used_at or now
        self.installing_at = self.installing_at or now
        self.save(update_fields=['status', 'endpoint', 'used_at', 'installing_at'])

    def mark_completed(self, endpoint) -> None:
        now = timezone.now()
        self.status = self.STATUS_COMPLETED
        self.endpoint = endpoint
        self.used_at = self.used_at or now
        self.completed_at = now
        self.save(update_fields=['status', 'endpoint', 'used_at', 'completed_at'])

    def mark_failed(self, code: str, message: str = '') -> None:
        self.status = self.STATUS_FAILED
        self.failed_at = timezone.now()
        self.failure_code = (code or '')[:80]
        self.failure_message = (message or '')[:1000]
        self.save(update_fields=['status', 'endpoint', 'failed_at', 'failure_code', 'failure_message'])

    @classmethod
    def create_with_token(cls, **kwargs):
        token = generate_deployment_token()
        instance = cls(
            token_hash=hash_enrollment_token(token),
            prefix=token[:18],
            **kwargs,
        )
        instance.save()
        return instance, token


class AgentEnrollmentLog(models.Model):
    STATUS_SUCCESS = 'success'
    STATUS_DENIED = 'denied'
    STATUS_EXPIRED = 'expired'
    STATUS_INACTIVE = 'inactive'
    STATUS_USAGE_LIMIT_REACHED = 'usage_limit_reached'
    STATUS_INVALID_TOKEN = 'invalid_token'
    STATUS_DOMAIN_DENIED = 'domain_denied'
    STATUS_MANUAL_VALIDATION_REQUIRED = 'manual_validation_required'
    STATUS_INVALID_MANUAL_VALIDATION_TOKEN = 'invalid_manual_validation_token'
    STATUS_MANUAL_VALIDATION_TOKEN_EXPIRED = 'manual_validation_token_expired'
    STATUS_MANUAL_VALIDATION_TOKEN_USED = 'manual_validation_token_used'
    STATUS_ERROR = 'error'
    STATUS_CHOICES = [
        (STATUS_SUCCESS, 'Success'),
        (STATUS_DENIED, 'Denied'),
        (STATUS_EXPIRED, 'Expired'),
        (STATUS_INACTIVE, 'Inactive'),
        (STATUS_USAGE_LIMIT_REACHED, 'Usage limit reached'),
        (STATUS_INVALID_TOKEN, 'Invalid token'),
        (STATUS_DOMAIN_DENIED, 'Domain denied'),
        (STATUS_MANUAL_VALIDATION_REQUIRED, 'Manual validation required'),
        (STATUS_INVALID_MANUAL_VALIDATION_TOKEN, 'Invalid manual validation token'),
        (STATUS_MANUAL_VALIDATION_TOKEN_EXPIRED, 'Manual validation token expired'),
        (STATUS_MANUAL_VALIDATION_TOKEN_USED, 'Manual validation token used'),
        (STATUS_ERROR, 'Error'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    enrollment_token = models.ForeignKey(
        AgentEnrollmentToken,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='logs',
    )
    endpoint = models.ForeignKey(
        AgentMachine,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='enrollment_logs',
    )
    hostname = models.CharField(max_length=150)
    domain = models.CharField(max_length=150, blank=True)
    serial_number = models.CharField(max_length=150, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    status = models.CharField(max_length=40, choices=STATUS_CHOICES)
    message = models.TextField(blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['status', '-created_at']),
            models.Index(fields=['hostname']),
            models.Index(fields=['domain']),
        ]

    def __str__(self) -> str:
        return f'{self.status} - {self.hostname}'


class AgentManualValidationToken(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    token_hash = models.CharField(max_length=128, unique=True)
    prefix = models.CharField(max_length=30, blank=True)
    name = models.CharField(max_length=150, blank=True)
    is_active = models.BooleanField(default=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    used_by_hostname = models.CharField(max_length=150, blank=True)
    used_by_domain = models.CharField(max_length=150, blank=True)
    enrollment_token = models.ForeignKey(
        AgentEnrollmentToken,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='manual_validation_tokens',
    )
    deployment = models.ForeignKey(AgentDeploymentToken, on_delete=models.CASCADE, null=True, blank=True,
                                   related_name='manual_validation_tokens')
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['is_active', 'expires_at']),
            models.Index(fields=['used_at']),
            models.Index(fields=['created_at']),
        ]

    def __str__(self) -> str:
        return self.prefix or str(self.id)

    @property
    def is_expired(self) -> bool:
        return self.expires_at <= timezone.now()

    @property
    def is_used(self) -> bool:
        return self.used_at is not None

    def can_be_used(self) -> bool:
        return self.is_active and not self.is_expired and not self.is_used

    def mark_used(self, hostname: str, domain: str) -> None:
        self.used_at = timezone.now()
        self.used_by_hostname = hostname
        self.used_by_domain = domain
        self.save(update_fields=['used_at', 'used_by_hostname', 'used_by_domain'])

    @classmethod
    def create_with_token(cls, **kwargs):
        token = generate_manual_validation_token()
        instance = cls(
            token_hash=hash_manual_validation_token(token),
            prefix=token[:10],
            **kwargs,
        )
        instance.save()
        return instance, token


class InventorySnapshot(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    machine = models.ForeignKey(
        AgentMachine,
        on_delete=models.CASCADE,
        related_name='inventory_snapshots',
    )
    collected_at = models.DateTimeField()
    received_at = models.DateTimeField(default=timezone.now)
    hostname = models.CharField(max_length=255)
    domain = models.CharField(max_length=255, blank=True)
    logged_user = models.CharField(max_length=255, blank=True)
    ips = models.JSONField(default=list)
    os_name = models.CharField(max_length=255, blank=True)
    os_version = models.CharField(max_length=128, blank=True)
    windows_build = models.CharField(max_length=128, blank=True)
    cpu = models.CharField(max_length=255, blank=True)
    memory_total_bytes = models.BigIntegerField(null=True, blank=True)
    disks = models.JSONField(default=list)
    manufacturer = models.CharField(max_length=255, blank=True)
    model = models.CharField(max_length=255, blank=True)
    serial_number = models.CharField(max_length=255, blank=True)
    uptime_seconds = models.BigIntegerField(null=True, blank=True)
    installed_software = models.JSONField(default=list)
    defender_status = models.JSONField(default=dict)
    raw_payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-received_at']
        indexes = [
            models.Index(fields=['machine', '-received_at']),
            models.Index(fields=['hostname']),
        ]

    def __str__(self) -> str:
        return f'{self.hostname} @ {self.received_at:%Y-%m-%d %H:%M:%S}'


def generate_provisional_asset_code():
    """Generate an opaque, temporary display code without a shared counter."""
    return f'PROV-{uuid.uuid4().hex.upper()}'


class PhysicalAsset(models.Model):
    """Persistent physical equipment identity, separate from agent identity."""

    STATUS_ACTIVE = 'active'
    STATUS_RETIRED = 'retired'
    STATUS_CHOICES = [
        (STATUS_ACTIVE, 'Ativo'),
        (STATUS_RETIRED, 'Baixado'),
    ]
    IDENTITY_PROVISIONAL = 'provisional'
    IDENTITY_CONFIRMED = 'confirmed'
    IDENTITY_REVIEW = 'review'
    IDENTITY_CHOICES = [
        (IDENTITY_PROVISIONAL, 'Provisória'),
        (IDENTITY_CONFIRMED, 'Confirmada'),
        (IDENTITY_REVIEW, 'Em revisão'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    asset_code = models.CharField(max_length=40, unique=True, default=generate_provisional_asset_code)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_ACTIVE, db_index=True)
    identity_status = models.CharField(max_length=16, choices=IDENTITY_CHOICES, default=IDENTITY_PROVISIONAL)
    serial_number = models.CharField(max_length=255, blank=True)
    serial_normalized = models.CharField(max_length=255, null=True, blank=True)
    smbios_uuid = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    manufacturer = models.CharField(max_length=255, blank=True)
    model = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='physical_assets_created',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['asset_code']
        constraints = [
            models.UniqueConstraint(
                fields=['serial_normalized'],
                condition=models.Q(status='active', serial_normalized__isnull=False),
                name='physical_asset_active_serial_unique',
            ),
        ]

    def save(self, *args, **kwargs):
        from .identity import meaningful_serial

        self.asset_code = str(self.asset_code or '').strip().upper()
        self.serial_number = str(self.serial_number or '').strip()
        self.serial_normalized = meaningful_serial(self.serial_number) or None
        update_fields = kwargs.get('update_fields')
        if update_fields is not None and 'serial_number' in update_fields:
            kwargs['update_fields'] = {*update_fields, 'serial_normalized'}
        super().save(*args, **kwargs)

    def __str__(self):
        return self.asset_code


class AssetAgentLink(models.Model):
    """Time-bounded association; snapshots survive endpoint deletion/purge."""

    ORIGIN_OPERATOR = 'operator'
    ORIGIN_SERIAL_SUGGESTION = 'serial_suggestion'
    ORIGIN_SMBIOS = 'smbios'
    ORIGIN_CHOICES = [
        (ORIGIN_OPERATOR, 'Confirmação do operador'),
        (ORIGIN_SERIAL_SUGGESTION, 'Sugestão por serial confirmada'),
        (ORIGIN_SMBIOS, 'Identidade SMBIOS'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    asset = models.ForeignKey(PhysicalAsset, on_delete=models.PROTECT, related_name='agent_links')
    endpoint = models.ForeignKey(
        AgentMachine, null=True, blank=True, on_delete=models.SET_NULL, related_name='asset_links',
    )
    endpoint_uuid_snapshot = models.UUIDField(db_index=True)
    machine_id_snapshot = models.CharField(max_length=255, blank=True)
    hostname_snapshot = models.CharField(max_length=255, blank=True)
    origin = models.CharField(max_length=24, choices=ORIGIN_CHOICES, default=ORIGIN_OPERATOR)
    evidence = models.JSONField(default=dict, blank=True)
    reason = models.TextField(blank=True)
    linked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='asset_agent_links_created',
    )
    linked_at = models.DateTimeField(default=timezone.now)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-linked_at']
        constraints = [
            models.UniqueConstraint(
                fields=['endpoint'], condition=models.Q(ended_at__isnull=True, endpoint__isnull=False),
                name='asset_agent_one_active_endpoint',
            ),
            models.UniqueConstraint(
                fields=['asset'], condition=models.Q(ended_at__isnull=True),
                name='asset_agent_one_active_asset',
            ),
        ]
        indexes = [models.Index(fields=['asset', 'ended_at', '-linked_at'])]


class AssetHardwareObservation(models.Model):
    endpoint = models.OneToOneField(AgentMachine, primary_key=True, on_delete=models.CASCADE,
                                    related_name='asset_hardware_observation')
    smbios_uuid = models.UUIDField(null=True, db_index=True)
    evidence = models.JSONField(default=dict)
    snapshot_id = models.UUIDField()
    observed_at = models.DateTimeField()
    state = models.CharField(max_length=40)


class AssetRecord(models.Model):
    TYPE_OBSERVATION = 'observation'
    TYPE_ISSUE = 'issue'
    TYPE_FORMATTED = 'formatted'
    TYPE_MAINTENANCE = 'maintenance'
    TYPE_UPGRADE = 'upgrade'
    TYPE_TRANSFER = 'transfer'
    TYPE_RESPONSIBILITY_CHANGE = 'responsibility_change'
    TYPE_CHOICES = [
        (TYPE_OBSERVATION, 'Observação'),
        (TYPE_ISSUE, 'Problema'),
        (TYPE_FORMATTED, 'Formatação'),
        (TYPE_MAINTENANCE, 'Manutenção'),
        (TYPE_UPGRADE, 'Upgrade'),
        (TYPE_TRANSFER, 'Transferência'),
        (TYPE_RESPONSIBILITY_CHANGE, 'Troca de responsável'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    asset = models.ForeignKey(PhysicalAsset, on_delete=models.PROTECT, related_name='records')
    record_type = models.CharField(max_length=32, choices=TYPE_CHOICES, db_index=True)
    description = models.TextField()
    occurred_at = models.DateTimeField()
    previous_responsible = models.CharField(max_length=255, blank=True)
    new_responsible = models.CharField(max_length=255, blank=True)
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='asset_records_authored',
    )
    author_label = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-occurred_at', '-created_at']
        indexes = [models.Index(fields=['asset', '-occurred_at', '-created_at'])]


class EndpointPerformanceSample(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    endpoint = models.ForeignKey(AgentMachine, on_delete=models.CASCADE, related_name='performance_samples')
    sample_id = models.UUIDField()
    schema_version = models.PositiveSmallIntegerField(default=1, db_default=1)
    resolution_seconds = models.PositiveIntegerField(default=300, db_default=300)
    window_end_at = models.DateTimeField(null=True)
    metric_summaries = models.JSONField(default=dict, db_default={})
    collected_at = models.DateTimeField()
    cpu_percent = models.FloatField(null=True)
    memory_total_bytes = models.BigIntegerField(null=True)
    memory_available_bytes = models.BigIntegerField(null=True)
    memory_used_percent = models.FloatField(null=True)
    memory_committed_bytes = models.BigIntegerField(null=True)
    memory_commit_limit_bytes = models.BigIntegerField(null=True)
    memory_committed_percent = models.FloatField(null=True)
    disk_active_percent = models.FloatField(null=True)
    disk_queue_length = models.FloatField(null=True)
    disk_read_bytes_per_sec = models.FloatField(null=True)
    disk_write_bytes_per_sec = models.FloatField(null=True)
    disk_read_latency_ms = models.FloatField(null=True)
    disk_write_latency_ms = models.FloatField(null=True)
    network_received_bytes = models.BigIntegerField(null=True)
    network_sent_bytes = models.BigIntegerField(null=True)
    uptime_seconds = models.BigIntegerField(null=True)
    process_consumers = models.JSONField(default=dict)
    collection_duration_ms = models.BigIntegerField()
    agent_working_set_bytes = models.BigIntegerField(null=True)
    telemetry_errors_count = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['endpoint', 'sample_id'], name='uniq_endpoint_telemetry_sample'),
                       models.UniqueConstraint(fields=['endpoint', 'collected_at', 'resolution_seconds'], condition=models.Q(schema_version=2), name='unique_endpoint_window_resolution')]
        indexes = [models.Index(fields=['endpoint', '-collected_at'], name='endpoint_perf_time_idx')]


class PersistedTelemetryAnalysis(models.Model):
    """Latest accepted continuous-v2 analysis and mergeable history per endpoint."""
    STATUS_NEVER = 'never'
    STATUS_SUCCEEDED = 'succeeded'
    STATUS_NO_ELIGIBLE_DATA = 'no_eligible_data'
    STATUS_ENDPOINT_OFFLINE = 'endpoint_offline'
    STATUS_REJECTED = 'rejected'
    STATUS_ALREADY_INCORPORATED = 'already_incorporated'
    STATUS_STALE_WINDOW = 'stale_window'
    STATUS_CHOICES = [
        (STATUS_NEVER, 'Never attempted'),
        (STATUS_SUCCEEDED, 'Succeeded'),
        (STATUS_NO_ELIGIBLE_DATA, 'No eligible data'),
        (STATUS_ENDPOINT_OFFLINE, 'Endpoint offline'),
        (STATUS_REJECTED, 'Rejected'),
        (STATUS_ALREADY_INCORPORATED, 'Already incorporated'),
        (STATUS_STALE_WINDOW, 'Stale window'),
    ]

    endpoint = models.OneToOneField(AgentMachine, on_delete=models.CASCADE,
                                    related_name='persisted_telemetry_analysis')
    machine_id_snapshot = models.CharField(max_length=255, blank=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    last_attempt_state = models.CharField(max_length=32, choices=STATUS_CHOICES, default=STATUS_NEVER)
    last_attempt_reason = models.CharField(max_length=80, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    latest_analysis_id = models.UUIDField(null=True, blank=True, unique=True)
    latest_idempotency_key = models.CharField(max_length=64, blank=True)
    source = models.CharField(max_length=32, blank=True)
    schema_version = models.PositiveSmallIntegerField(null=True, blank=True)
    resolution_seconds = models.PositiveIntegerField(null=True, blank=True)
    agent_version = models.CharField(max_length=50, blank=True)
    window_start_at = models.DateTimeField(null=True, blank=True)
    window_end_at = models.DateTimeField(null=True, blank=True)
    latest_analysis = models.JSONField(default=dict)
    historical_statistics = models.JSONField(default=dict)
    analysis_count = models.PositiveIntegerField(default=0)
    first_analysis_at = models.DateTimeField(null=True, blank=True)
    last_analysis_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=['last_attempt_state', 'last_attempt_at'],
                                name='telemetry_analysis_status_idx')]


class TelemetryAnalysisIncorporation(models.Model):
    """Small durable idempotency receipt; detailed data stays in the latest row/rollup."""
    endpoint = models.ForeignKey(AgentMachine, on_delete=models.CASCADE,
                                 related_name='telemetry_analysis_incorporations')
    analysis_id = models.UUIDField(unique=True)
    idempotency_key = models.CharField(max_length=64)
    sample_id = models.UUIDField()
    window_start_at = models.DateTimeField()
    window_end_at = models.DateTimeField()
    incorporated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['endpoint', 'idempotency_key'],
                                                name='uniq_telemetry_analysis_key')]
        indexes = [models.Index(fields=['endpoint', '-incorporated_at'],
                                name='telemetry_analysis_receipt_idx')]


class PersistedTelemetryAnalysisSchedule(models.Model):
    """Per-endpoint internal schedule state; it never creates an AgentJob."""
    endpoint = models.OneToOneField(AgentMachine, on_delete=models.CASCADE,
                                    related_name='persisted_telemetry_analysis_schedule')
    machine_id_snapshot = models.CharField(max_length=255)
    first_scheduled_at = models.DateTimeField(null=True, blank=True)
    scheduled_for = models.DateTimeField(null=True, blank=True)
    next_run_at = models.DateTimeField(null=True, blank=True, db_index=True)
    retry_at = models.DateTimeField(null=True, blank=True)
    retry_count = models.PositiveSmallIntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    last_attempt_state = models.CharField(max_length=32, blank=True)
    last_attempt_reason = models.CharField(max_length=80, blank=True)
    attempt_history = models.JSONField(default=list)
    review_required = models.BooleanField(default=False, db_index=True)
    review_reason = models.CharField(max_length=80, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=['review_required', 'next_run_at'],
                                name='telemetry_sched_due_idx')]


class TelemetryLiveSession(models.Model):
    endpoint = models.OneToOneField(AgentMachine, on_delete=models.CASCADE, related_name='live_telemetry_session')
    session_id = models.UUIDField(default=uuid.uuid4)
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    hard_expires_at = models.DateTimeField()


class SoftwarePolicy(models.Model):
    TYPE_PERMITTED = 'permitted'
    TYPE_PROHIBITED = 'prohibited'
    TYPE_REQUIRED = 'required'
    TYPE_RESTRICTED = 'restricted'
    TYPE_OBSERVED = 'observed'
    TYPE_CHOICES = [
        (TYPE_PERMITTED, 'Permitido'),
        (TYPE_PROHIBITED, 'Proibido'),
        (TYPE_REQUIRED, 'Obrigatorio'),
        (TYPE_RESTRICTED, 'Restrito'),
        (TYPE_OBSERVED, 'Observado'),
    ]

    MATCH_CONTAINS = 'contains'
    MATCH_EQUALS = 'equals'
    MATCH_STARTS_WITH = 'starts_with'
    MATCH_CHOICES = [
        (MATCH_CONTAINS, 'Contem'),
        (MATCH_EQUALS, 'Igual'),
        (MATCH_STARTS_WITH, 'Comeca com'),
    ]

    SCOPE_ALL = 'all'
    SCOPE_HOSTNAME_PREFIX = 'hostname_prefix'
    SCOPE_HOSTNAME_CONTAINS = 'hostname_contains'
    SCOPE_DOMAIN = 'domain'
    SCOPE_SPECIFIC_ENDPOINTS = 'specific_endpoints'
    SCOPE_CHOICES = [
        (SCOPE_ALL, 'Todos os endpoints'),
        (SCOPE_HOSTNAME_PREFIX, 'Hostname comeca com'),
        (SCOPE_HOSTNAME_CONTAINS, 'Hostname contem'),
        (SCOPE_DOMAIN, 'Dominio'),
        (SCOPE_SPECIFIC_ENDPOINTS, 'Endpoints especificos'),
    ]

    SEVERITY_CRITICAL = 'critical'
    SEVERITY_SECURITY = 'security'
    SEVERITY_WARNING = 'warning'
    SEVERITY_INFO = 'info'
    SEVERITY_CHOICES = [
        (SEVERITY_CRITICAL, 'Critical'),
        (SEVERITY_SECURITY, 'Security'),
        (SEVERITY_WARNING, 'Warning'),
        (SEVERITY_INFO, 'Info'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=180)
    description = models.TextField(blank=True)
    policy_type = models.CharField(max_length=30, choices=TYPE_CHOICES)
    software_name = models.CharField(max_length=180)
    match_type = models.CharField(max_length=30, choices=MATCH_CHOICES, default=MATCH_CONTAINS)
    publisher = models.CharField(max_length=180, blank=True)
    version_rule = models.CharField(max_length=180, blank=True)
    scope_type = models.CharField(max_length=40, choices=SCOPE_CHOICES, default=SCOPE_ALL)
    scope_value = models.CharField(max_length=255, blank=True)
    severity = models.CharField(max_length=30, choices=SEVERITY_CHOICES, default=SEVERITY_INFO)
    is_active = models.BooleanField(default=True)
    monitor_only = models.BooleanField(default=False)
    create_alert = models.BooleanField(default=True)
    show_in_noc = models.BooleanField(default=True)
    create_audit_event = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        indexes = [
            models.Index(fields=['policy_type', 'is_active']),
            models.Index(fields=['severity', 'is_active']),
            models.Index(fields=['scope_type']),
            models.Index(fields=['software_name']),
        ]

    def __str__(self) -> str:
        return self.name

    def clean(self):
        from django.core.exceptions import ValidationError

        if self.scope_type not in {self.SCOPE_ALL, self.SCOPE_SPECIFIC_ENDPOINTS} and not self.scope_value:
            raise ValidationError({'scope_value': 'Informe o valor do escopo para este tipo de politica.'})
        if self.policy_type == self.TYPE_OBSERVED and self.monitor_only is None:
            self.monitor_only = True


class SoftwarePolicyException(models.Model):
    TYPE_TEMPORARY = 'temporary'
    TYPE_PERMANENT = 'permanent'
    TYPE_CHOICES = [
        (TYPE_TEMPORARY, 'Temporaria'),
        (TYPE_PERMANENT, 'Permanente'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    policy = models.ForeignKey(
        SoftwarePolicy,
        on_delete=models.CASCADE,
        related_name='exceptions',
    )
    endpoint = models.ForeignKey(
        AgentMachine,
        on_delete=models.CASCADE,
        related_name='software_policy_exceptions',
    )
    reason = models.TextField(blank=True)
    exception_type = models.CharField(max_length=30, choices=TYPE_CHOICES, default=TYPE_TEMPORARY)
    expires_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['policy', 'is_active']),
            models.Index(fields=['endpoint', 'is_active']),
            models.Index(fields=['exception_type', 'expires_at']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['policy', 'endpoint'],
                condition=models.Q(is_active=True),
                name='unique_active_software_policy_exception',
            ),
        ]

    def __str__(self) -> str:
        return f'{self.policy} - {self.endpoint}'

    def clean(self):
        from django.core.exceptions import ValidationError

        if self.exception_type == self.TYPE_TEMPORARY and self.expires_at is None:
            raise ValidationError({'expires_at': 'Excecao temporaria exige data de expiracao.'})

    @property
    def status_key(self) -> str:
        if not self.is_active:
            return 'inactive'
        if self.exception_type == self.TYPE_PERMANENT:
            return 'permanent'
        if self.expires_at and self.expires_at <= timezone.now():
            return 'expired'
        return 'active'

    @property
    def status_label(self) -> str:
        return {
            'inactive': 'Inativa',
            'permanent': 'Permanente',
            'expired': 'Expirada',
            'active': 'Ativa',
        }[self.status_key]


class SoftwarePolicyTargetEndpoint(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    policy = models.ForeignKey(
        SoftwarePolicy,
        on_delete=models.CASCADE,
        related_name='target_endpoints',
    )
    endpoint = models.ForeignKey(
        AgentMachine,
        on_delete=models.CASCADE,
        related_name='targeted_software_policies',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['endpoint__hostname']
        indexes = [
            models.Index(fields=['policy']),
            models.Index(fields=['endpoint']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['policy', 'endpoint'],
                name='unique_software_policy_target_endpoint',
            ),
        ]

    def __str__(self) -> str:
        return f'{self.policy} -> {self.endpoint}'


class SoftwarePolicyViolation(models.Model):
    STATUS_OPEN = 'open'
    STATUS_RESOLVED = 'resolved'
    STATUS_IGNORED = 'ignored'
    STATUS_EXCEPTION_APPLIED = 'exception_applied'
    STATUS_CHOICES = [
        (STATUS_OPEN, 'Open'),
        (STATUS_RESOLVED, 'Resolved'),
        (STATUS_IGNORED, 'Ignored'),
        (STATUS_EXCEPTION_APPLIED, 'Exception applied'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    policy = models.ForeignKey(
        SoftwarePolicy,
        on_delete=models.CASCADE,
        related_name='violations',
    )
    endpoint = models.ForeignKey(
        AgentMachine,
        on_delete=models.CASCADE,
        related_name='software_policy_violations',
    )
    snapshot = models.ForeignKey(
        InventorySnapshot,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='software_policy_violations',
    )
    software_name = models.CharField(max_length=180, blank=True)
    software_version = models.CharField(max_length=120, blank=True)
    publisher = models.CharField(max_length=180, blank=True)
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default=STATUS_OPEN)
    severity = models.CharField(max_length=30, choices=SoftwarePolicy.SEVERITY_CHOICES)
    first_seen_at = models.DateTimeField()
    last_seen_at = models.DateTimeField()
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution_reason = models.CharField(max_length=120, blank=True)
    alert = models.ForeignKey(
        'EndpointAlert',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='software_policy_violations',
    )
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-last_seen_at']
        indexes = [
            models.Index(fields=['policy', 'endpoint', 'status']),
            models.Index(fields=['endpoint', 'status', '-last_seen_at']),
            models.Index(fields=['severity', 'status']),
            models.Index(fields=['software_name']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['policy', 'endpoint', 'software_name'],
                condition=models.Q(status='open'),
                name='unique_open_software_policy_violation',
            ),
        ]

    def __str__(self) -> str:
        return f'{self.policy} - {self.endpoint} - {self.software_name or "software"}'


class SoftwarePackageRecord(models.Model):
    """Current package metadata and private artifact pointer; deployment belongs to a later increment."""

    TYPE_MSI = 'msi'
    TYPE_EXE = 'exe'
    TYPE_CHOICES = [(TYPE_MSI, 'MSI'), (TYPE_EXE, 'EXE')]
    STATUS_DRAFT = 'draft'
    STATUS_APPROVED = 'approved'
    STATUS_REVOKED = 'revoked'
    STATUS_CHOICES = [
        (STATUS_DRAFT, 'Rascunho'),
        (STATUS_APPROVED, 'Aprovado'),
        (STATUS_REVOKED, 'Revogado'),
    ]
    SIGNATURE_UNKNOWN = 'unknown'
    SIGNATURE_VALID = 'valid'
    SIGNATURE_INVALID = 'invalid'
    SIGNATURE_CHOICES = [
        (SIGNATURE_UNKNOWN, 'Não verificada'),
        (SIGNATURE_VALID, 'Válida'),
        (SIGNATURE_INVALID, 'Inválida'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    friendly_name = models.CharField(max_length=180)
    original_filename = models.CharField(max_length=255, blank=True)
    description = models.TextField(blank=True)
    package_type = models.CharField(max_length=8, choices=TYPE_CHOICES)
    version = models.CharField(max_length=120, blank=True)
    # A relative key inside the private package store. Never a URL or user supplied path.
    artifact_key = models.CharField(max_length=500, blank=True)
    artifact_uploaded_at = models.DateTimeField(null=True, blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='software_packages_uploaded',
    )
    last_modified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='software_packages_modified',
    )
    revision = models.PositiveIntegerField(default=1)
    # Artifact identity is independent of metadata edits; execution profiles bind
    # to this revision and the exact SHA-256 of the current private binary.
    artifact_revision = models.PositiveIntegerField(default=1)
    execution_profile = models.JSONField(default=dict, blank=True)
    execution_profile_revision = models.PositiveIntegerField(default=0)
    execution_profile_sha256 = models.CharField(max_length=64, blank=True)
    execution_profile_artifact_sha256 = models.CharField(max_length=64, blank=True)
    execution_profile_artifact_revision = models.PositiveIntegerField(null=True, blank=True)
    execution_profile_status = models.CharField(
        max_length=16,
        choices=[('unconfigured', 'Não configurado'), ('draft', 'Rascunho'), ('approved', 'Aprovado')],
        default='unconfigured',
    )
    execution_profile_approved_at = models.DateTimeField(null=True, blank=True)
    execution_profile_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='software_execution_profiles_approved',
    )
    size_bytes = models.PositiveBigIntegerField(null=True, blank=True)
    sha256 = models.CharField(max_length=64, blank=True)
    signature_status = models.CharField(max_length=16, choices=SIGNATURE_CHOICES, default=SIGNATURE_UNKNOWN)
    signer = models.CharField(max_length=255, blank=True)
    approval_status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='software_packages_approved',
    )
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='software_packages_revoked',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='software_packages_created',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['friendly_name', 'created_at']
        permissions = [
            ('download_softwarepackage', 'Download a private software installer'),
            ('approve_softwarepackage', 'Approve a software installer'),
            ('revoke_softwarepackage', 'Revoke a software installer'),
            ('configure_softwarepackageprofile', 'Configure a software execution profile'),
            ('approve_softwarepackageprofile', 'Approve a software execution profile'),
            ('execute_softwarepackageoperation', 'Authorize software operations on endpoints'),
        ]
        indexes = [
            models.Index(fields=['approval_status', 'package_type']),
            models.Index(fields=['friendly_name']),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(package_type__in=['msi', 'exe']), name='software_package_type_valid'),
            models.CheckConstraint(condition=models.Q(approval_status__in=['draft', 'approved', 'revoked']), name='software_package_status_valid'),
            models.CheckConstraint(condition=models.Q(signature_status__in=['unknown', 'valid', 'invalid']), name='software_package_signature_valid'),
            models.CheckConstraint(condition=models.Q(execution_profile_status__in=['unconfigured', 'draft', 'approved']), name='software_execution_profile_status_valid'),
        ]

    def __str__(self) -> str:
        return self.friendly_name


class SoftwarePackageOperation(models.Model):
    """Immutable authorization snapshot for a future software AgentJob."""

    OPERATION_CHOICES = [('install', 'Install'), ('update', 'Update'), ('uninstall', 'Uninstall')]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    request_id = models.UUIDField(unique=True)
    job = models.OneToOneField(
        'AgentJob', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='software_operation',
    )
    endpoint = models.ForeignKey(
        AgentMachine, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='software_operations',
    )
    endpoint_uuid_snapshot = models.UUIDField()
    machine_id_snapshot = models.CharField(max_length=255)
    package = models.ForeignKey(
        SoftwarePackageRecord, on_delete=models.PROTECT, related_name='operations',
    )
    operation = models.CharField(max_length=16, choices=OPERATION_CHOICES)
    artifact_sha256 = models.CharField(max_length=64)
    artifact_revision = models.PositiveIntegerField()
    profile_revision = models.PositiveIntegerField()
    profile_sha256 = models.CharField(max_length=64)
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='software_package_operations',
    )
    authorization = models.CharField(max_length=100)
    snapshot = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['endpoint_uuid_snapshot', '-created_at']),
            models.Index(fields=['package', '-created_at']),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(operation__in=['install', 'update', 'uninstall']),
                name='software_package_operation_valid',
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            previous = type(self).objects.get(pk=self.pk)
            immutable = (
                'request_id', 'endpoint_uuid_snapshot', 'machine_id_snapshot', 'package_id',
                'operation', 'artifact_sha256', 'artifact_revision', 'profile_revision',
                'profile_sha256', 'operator_id', 'authorization', 'snapshot',
            )
            def comparable(value):
                return str(value) if isinstance(value, uuid.UUID) else value
            if any(comparable(getattr(previous, field)) != comparable(getattr(self, field))
                   for field in immutable):
                raise ValueError('software_operation_snapshot_immutable')
            if previous.job_id is not None and previous.job_id != self.job_id:
                raise ValueError('software_operation_job_link_immutable')
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f'{self.operation} - {self.request_id}'


class SoftwareOperationReconciliation(models.Model):
    """Immutable operator decision backed by a complete, authenticated inventory snapshot."""

    OUTCOME_TARGET_STATE_REACHED = 'target_state_reached'
    OUTCOME_TARGET_STATE_NOT_REACHED = 'target_state_not_reached'
    OUTCOME_CHOICES = [
        (OUTCOME_TARGET_STATE_REACHED, 'Target state confirmed'),
        (OUTCOME_TARGET_STATE_NOT_REACHED, 'Target state not reached'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    operation = models.ForeignKey(
        SoftwarePackageOperation, on_delete=models.PROTECT, related_name='reconciliations',
    )
    job = models.ForeignKey('AgentJob', on_delete=models.PROTECT, related_name='software_reconciliations')
    package = models.ForeignKey(
        SoftwarePackageRecord, on_delete=models.PROTECT, related_name='operation_reconciliations',
    )
    endpoint_uuid_snapshot = models.UUIDField()
    machine_id_snapshot = models.CharField(max_length=255)
    outcome = models.CharField(max_length=32, choices=OUTCOME_CHOICES)
    evidence = models.JSONField()
    evidence_sha256 = models.CharField(max_length=64)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
        related_name='software_operation_reconciliations',
    )
    actor_snapshot = models.CharField(max_length=150)
    reason_code = models.CharField(max_length=80, default='authenticated_inventory_after_operation')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['endpoint_uuid_snapshot', '-created_at'])]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(outcome__in=['target_state_reached', 'target_state_not_reached']),
                name='software_operation_reconcile_outcome_valid',
            ),
            models.UniqueConstraint(
                fields=['operation', 'evidence_sha256'],
                name='software_operation_reconcile_evidence_uniq',
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            raise ValueError('software_operation_reconciliation_immutable')
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f'{self.operation_id} - {self.outcome}'


class AlertPolicy(models.Model):
    class Metric(models.TextChoices):
        CPU = 'cpu', 'Uso de CPU'
        RAM = 'ram', 'Uso de RAM'
        DISK = 'disk', 'Ocupação de disco'
        OFFLINE = 'offline', 'Tempo offline'
        UPTIME = 'uptime', 'Uptime'
        ANTIVIRUS = 'antivirus', 'Antivírus'
        JOB_FAILURES = 'job_failures', 'Falhas de jobs'

    class Severity(models.TextChoices):
        INFO = 'info', 'Informativo'
        WARNING = 'warning', 'Atenção'
        CRITICAL = 'critical', 'Crítico'

    class Scope(models.TextChoices):
        ALL = 'all', 'Todos os endpoints'
        SERVERS = 'servers', 'Servidores'
        DESKTOPS = 'desktops', 'Desktops'
        ENDPOINTS = 'endpoints', 'Endpoints selecionados'

    class AntivirusCondition(models.TextChoices):
        DISABLED = 'disabled', 'Proteção desativada'
        MISSING = 'missing', 'Antivírus ausente'
        EITHER = 'either', 'Proteção desativada ou antivírus ausente'

    key = models.SlugField(primary_key=True, max_length=50)
    name = models.CharField(max_length=100)
    enabled = models.BooleanField(default=False)
    metric = models.CharField(max_length=24, choices=Metric.choices)
    severity = models.CharField(max_length=16, choices=Severity.choices)
    threshold = models.PositiveIntegerField(null=True, blank=True)
    duration_minutes = models.PositiveIntegerField()
    recovery_threshold = models.PositiveIntegerField(null=True, blank=True)
    antivirus_condition = models.CharField(max_length=16, blank=True, choices=AntivirusCondition.choices)
    job_window_minutes = models.PositiveIntegerField(null=True, blank=True)
    max_age_minutes = models.PositiveIntegerField(null=True, blank=True)
    min_coverage_percent = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(100)],
    )
    scope = models.CharField(max_length=16, choices=Scope.choices, default=Scope.ALL)
    endpoints = models.ManyToManyField(AgentMachine, blank=True, related_name='alert_policies')
    notify_visual = models.BooleanField(default=True)
    notify_sound = models.BooleanField(default=False)
    revision = models.PositiveIntegerField(default=0, editable=False)

    class Meta:
        ordering = ['key']


class EndpointAlert(models.Model):
    SEVERITY_INFO = 'info'
    SEVERITY_WARNING = 'warning'
    SEVERITY_CRITICAL = 'critical'
    SEVERITY_SECURITY = 'security'
    SEVERITY_CHOICES = [
        (SEVERITY_INFO, 'Info'),
        (SEVERITY_WARNING, 'Warning'),
        (SEVERITY_CRITICAL, 'Critical'),
        (SEVERITY_SECURITY, 'Security'),
    ]

    STATUS_OPEN = 'open'
    STATUS_ACKNOWLEDGED = 'acknowledged'
    STATUS_RESOLVED = 'resolved'
    STATUS_CHOICES = [
        (STATUS_OPEN, 'Open'),
        (STATUS_ACKNOWLEDGED, 'Acknowledged'),
        (STATUS_RESOLVED, 'Resolved'),
    ]
    RESOLUTION_AUTOMATIC = 'automatic'
    RESOLUTION_MANUAL = 'manual'
    RESOLUTION_CHOICES = [
        (RESOLUTION_AUTOMATIC, 'Automatic'),
        (RESOLUTION_MANUAL, 'Manual'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    endpoint = models.ForeignKey(
        AgentMachine,
        on_delete=models.CASCADE,
        related_name='alerts',
    )
    alert_type = models.CharField(max_length=128)
    severity = models.CharField(max_length=16, choices=SEVERITY_CHOICES)
    title = models.CharField(max_length=255)
    description = models.TextField()
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_OPEN)
    first_seen_at = models.DateTimeField(default=timezone.now)
    last_seen_at = models.DateTimeField(default=timezone.now)
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution_type = models.CharField(max_length=16, choices=RESOLUTION_CHOICES, blank=True)
    muted_until = models.DateTimeField(null=True, blank=True)
    muted_at = models.DateTimeField(null=True, blank=True)
    muted_reason = models.TextField(blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    is_temporary = models.BooleanField(default=False)
    source = models.CharField(max_length=50, blank=True, default='')
    metadata = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-last_seen_at']
        indexes = [
            models.Index(fields=['endpoint', 'alert_type', 'status']),
            models.Index(fields=['severity', 'status']),
            models.Index(fields=['last_seen_at']),
            models.Index(fields=['is_temporary', 'expires_at']),
        ]

    def __str__(self) -> str:
        return f'{self.get_severity_display()} - {self.title}'

    @property
    def is_muted(self) -> bool:
        return bool(self.muted_until and self.muted_until > timezone.now())


class AlertEvent(models.Model):
    TYPE_CREATED = 'created'
    TYPE_UPDATED = 'updated'
    TYPE_ACKNOWLEDGED = 'acknowledged'
    TYPE_RESOLVED_MANUAL = 'resolved_manual'
    TYPE_RESOLVED_AUTOMATIC = 'resolved_automatic'
    TYPE_MUTED = 'muted'
    TYPE_COMMENT = 'comment'
    TYPE_REOPENED = 'reopened'
    TYPE_CHOICES = [
        (TYPE_CREATED, 'Created'),
        (TYPE_UPDATED, 'Updated'),
        (TYPE_ACKNOWLEDGED, 'Acknowledged'),
        (TYPE_RESOLVED_MANUAL, 'Resolved manually'),
        (TYPE_RESOLVED_AUTOMATIC, 'Resolved automatically'),
        (TYPE_MUTED, 'Muted'),
        (TYPE_COMMENT, 'Comment'),
        (TYPE_REOPENED, 'Reopened'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    alert = models.ForeignKey(
        EndpointAlert,
        on_delete=models.CASCADE,
        related_name='events',
    )
    event_type = models.CharField(max_length=32, choices=TYPE_CHOICES)
    message = models.TextField()
    metadata = models.JSONField(default=dict)
    actor = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['alert', '-created_at']),
            models.Index(fields=['event_type', '-created_at']),
        ]

    def __str__(self) -> str:
        return f'{self.get_event_type_display()} - {self.alert_id}'


class AuditEvent(models.Model):
    SEVERITY_DEBUG = 'debug'
    SEVERITY_INFO = 'info'
    SEVERITY_SUCCESS = 'success'
    SEVERITY_WARNING = 'warning'
    SEVERITY_CRITICAL = 'critical'
    SEVERITY_SECURITY = 'security'
    SEVERITY_CHOICES = [
        (SEVERITY_DEBUG, 'Debug'),
        (SEVERITY_INFO, 'Info'),
        (SEVERITY_SUCCESS, 'Success'),
        (SEVERITY_WARNING, 'Warning'),
        (SEVERITY_CRITICAL, 'Critical'),
        (SEVERITY_SECURITY, 'Security'),
    ]

    ACTOR_SYSTEM = 'system'
    ACTOR_USER = 'user'
    ACTOR_AGENT = 'agent'
    ACTOR_SCHEDULER = 'scheduler'
    ACTOR_CHOICES = [
        (ACTOR_SYSTEM, 'System'),
        (ACTOR_USER, 'User'),
        (ACTOR_AGENT, 'Agent'),
        (ACTOR_SCHEDULER, 'Scheduler'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event_type = models.CharField(max_length=80)
    severity = models.CharField(max_length=20, choices=SEVERITY_CHOICES, default=SEVERITY_INFO)
    actor_type = models.CharField(max_length=30, choices=ACTOR_CHOICES, default=ACTOR_SYSTEM)
    actor_name = models.CharField(max_length=150, blank=True)
    endpoint = models.ForeignKey(
        AgentMachine,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='audit_events',
    )
    alert = models.ForeignKey(
        EndpointAlert,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='audit_events',
    )
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['-created_at']),
            models.Index(fields=['event_type']),
            models.Index(fields=['severity']),
            models.Index(fields=['actor_type']),
            models.Index(fields=['endpoint', '-created_at']),
            models.Index(fields=['alert', '-created_at']),
        ]

    def __str__(self) -> str:
        return f'{self.event_type} - {self.title}'


class ApprovedScriptVersion(models.Model):
    """Governance record for code-reviewed, repository-owned script bytes."""
    STATUS_PENDING = 'pending'
    STATUS_APPROVED = 'approved'
    STATUS_REVOKED = 'revoked'
    STATUS_CHOICES = [(value, value.title()) for value in
                      (STATUS_PENDING, STATUS_APPROVED, STATUS_REVOKED)]

    script_id = models.SlugField(max_length=80)
    version = models.PositiveIntegerField()
    name = models.CharField(max_length=120)
    description = models.CharField(max_length=500)
    category = models.CharField(max_length=40)
    sha256 = models.CharField(max_length=64)
    content_path = models.CharField(max_length=180)
    provenance = models.CharField(max_length=220, default='')
    trust_binding = models.CharField(max_length=40, default='signed_agent_release_bundle')
    runtime = models.CharField(max_length=40, default='windows_powershell_5_1')
    execution_context = models.CharField(max_length=40, default='agent_service_identity')
    execution_modes = models.JSONField(default=list)
    parameter_schema = models.JSONField(default=dict)
    result_schema = models.JSONField(default=dict)
    risk = models.CharField(max_length=16, default='low')
    effect = models.CharField(max_length=16, default='read_only',
                              choices=[('read_only', 'Read only'), ('mutating', 'Mutating')])
    timeout_seconds = models.PositiveSmallIntegerField(default=15)
    max_output_bytes = models.PositiveIntegerField(default=4096)
    automation_approved = models.BooleanField(default=False)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name='approved_script_versions')
    approved_by_snapshot = models.CharField(max_length=150, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name='revoked_script_versions')
    revoked_by_snapshot = models.CharField(max_length=150, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['script_id', '-version']
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(fields=['script_id', 'version'], name='approved_script_identity_uniq'),
            models.CheckConstraint(condition=models.Q(version__gte=1), name='approved_script_version_positive'),
            models.CheckConstraint(condition=models.Q(timeout_seconds__gte=1, timeout_seconds__lte=120),
                                   name='approved_script_timeout_bounded'),
            models.CheckConstraint(condition=models.Q(max_output_bytes__gte=256, max_output_bytes__lte=32768),
                                   name='approved_script_output_bounded'),
        ]
        permissions = [
            ('view_approvedscriptversion', 'Can view approved script library'),
            ('approve_approvedscriptversion', 'Can approve an approved script version'),
            ('execute_approvedscriptversion', 'Can execute approved scripts'),
            ('revoke_approvedscriptversion', 'Can revoke an approved script version'),
        ]

    def save(self, *args, **kwargs):
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).values(
                'script_id', 'version', 'name', 'description', 'category', 'sha256', 'content_path',
                'provenance', 'trust_binding',
                'runtime', 'execution_context', 'execution_modes', 'parameter_schema', 'result_schema', 'risk', 'effect', 'timeout_seconds',
                'max_output_bytes', 'automation_approved').first()
            if previous and any(previous[field] != getattr(self, field) for field in previous):
                raise ValueError('approved_script_version_is_immutable')
        super().save(*args, **kwargs)


class AgentJob(models.Model):
    TYPE_FORCE_INVENTORY = 'force_inventory'
    TYPE_COLLECT_DISKS = 'collect_disks'
    TYPE_COLLECT_SECURITY = 'collect_security'
    TYPE_COLLECT_SOFTWARE = 'collect_software'
    TYPE_PING = 'ping'
    TYPE_COLLECT_LOGS = 'collect_logs'
    TYPE_WINDOWS_UPDATE_SCAN = 'windows_update_scan'
    TYPE_UPDATE_AGENT = 'update_agent'
    TYPE_UPDATE_TRUSTED_RELEASE_KEYS = 'update_trusted_release_keys'
    TYPE_REPAIR_AGENT = 'repair_agent'
    TYPE_UNINSTALL_AGENT = 'uninstall_agent'
    TYPE_RESTART_AGENT = 'restart_agent'
    TYPE_CONFIGURE_TELEMETRY = 'configure_telemetry'
    TYPE_COLLECT_SERVICES = 'collect_services'
    TYPE_COLLECT_PRINTERS = 'collect_printers'
    TYPE_INSTALL_SOFTWARE = 'install_software'
    TYPE_SYNC_SOFTWARE_PUBLISHER_POLICY = 'sync_software_publisher_policy'
    TYPE_OPERATIONAL_ACTION = 'operational_action'
    TYPE_CHOICES = [
        (TYPE_FORCE_INVENTORY, 'Force inventory'),
        (TYPE_COLLECT_DISKS, 'Collect disks'),
        (TYPE_COLLECT_SECURITY, 'Collect security'),
        (TYPE_COLLECT_SOFTWARE, 'Collect software'),
        (TYPE_PING, 'Ping'),
        (TYPE_COLLECT_LOGS, 'Collect logs'),
        (TYPE_WINDOWS_UPDATE_SCAN, 'Windows Update scan'),
        (TYPE_UPDATE_AGENT, 'Update agent'),
        (TYPE_UPDATE_TRUSTED_RELEASE_KEYS, 'Update trusted release keys'),
        (TYPE_REPAIR_AGENT, 'Repair agent'),
        (TYPE_UNINSTALL_AGENT, 'Uninstall agent'),
        (TYPE_RESTART_AGENT, 'Restart agent'),
        (TYPE_CONFIGURE_TELEMETRY, 'Configure telemetry'),
        (TYPE_COLLECT_SERVICES, 'Collect services (internal)'),
        (TYPE_INSTALL_SOFTWARE, 'Install approved software (internal)'),
        (TYPE_SYNC_SOFTWARE_PUBLISHER_POLICY, 'Synchronize software publisher trust policy (internal)'),
        (TYPE_OPERATIONAL_ACTION, 'Approved operational action'),
    ]

    STATUS_QUEUED = 'queued'
    STATUS_SENT = 'sent'
    STATUS_RUNNING = 'running'
    STATUS_COMPLETED = 'completed'
    STATUS_FAILED = 'failed'
    STATUS_EXPIRED = 'expired'
    STATUS_CANCELLED = 'cancelled'
    STATUS_TIMED_OUT = 'timed_out'
    STATUS_DUPLICATE = 'duplicate'
    STATUS_UNSUPPORTED = 'unsupported'
    STATUS_INVALID_PARAMETERS = 'invalid_parameters'
    STATUS_INTERRUPTED = 'interrupted'
    STATUS_ROLLED_BACK = 'rolled_back'
    STATUS_ROLLBACK_FAILED = 'rollback_failed'
    STATUS_CHOICES = [
        (STATUS_QUEUED, 'Queued'),
        (STATUS_SENT, 'Sent'),
        (STATUS_RUNNING, 'Running'),
        (STATUS_COMPLETED, 'Completed'),
        (STATUS_FAILED, 'Failed'),
        (STATUS_EXPIRED, 'Expired'),
        (STATUS_CANCELLED, 'Cancelled'),
        (STATUS_TIMED_OUT, 'Timed out'),
        (STATUS_DUPLICATE, 'Duplicate'),
        (STATUS_UNSUPPORTED, 'Unsupported'),
        (STATUS_INVALID_PARAMETERS, 'Invalid parameters'),
        (STATUS_INTERRUPTED, 'Interrupted'),
        (STATUS_ROLLED_BACK, 'Rolled back'),
        (STATUS_ROLLBACK_FAILED, 'Rollback failed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    endpoint = models.ForeignKey(
        AgentMachine,
        on_delete=models.CASCADE,
        related_name='jobs',
    )
    agent_release = models.ForeignKey(
        AgentRelease,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='jobs',
    )
    job_type = models.CharField(max_length=80, choices=TYPE_CHOICES)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_QUEUED)
    created_by = models.CharField(max_length=150, blank=True)
    payload = models.JSONField(default=dict, blank=True)
    result = models.JSONField(default=dict, blank=True)
    result_id = models.CharField(max_length=80, blank=True, db_index=True)
    correlation_id = models.CharField(max_length=120, blank=True)
    attempt = models.PositiveIntegerField(default=1)
    timeout_seconds = models.PositiveIntegerField(null=True, blank=True)
    error_code = models.CharField(max_length=80, blank=True)
    output_truncated = models.BooleanField(default=False)
    stdout = models.TextField(blank=True)
    stderr = models.TextField(blank=True)
    error_message = models.TextField(blank=True)
    exit_code = models.IntegerField(null=True, blank=True)
    duration_seconds = models.FloatField(null=True, blank=True)
    queued_at = models.DateTimeField(default=timezone.now)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    result_received_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        permissions = [
            ('start_windows_service', 'Start an explicitly authorized Windows service'),
            ('stop_windows_service', 'Stop an explicitly authorized Windows service'),
            ('restart_windows_service', 'Restart an explicitly authorized Windows service'),
            ('refresh_computer_policy', 'Request local computer policy refresh'),
            ('create_local_account', 'Create an authorized local account'),
            ('set_local_account_enabled', 'Enable or disable an authorized local account'),
            ('reset_local_account_password', 'Reset an authorized local account password'),
        ]
        indexes = [
            models.Index(fields=['endpoint', 'status', '-created_at']),
            models.Index(fields=['status', '-created_at']),
            models.Index(fields=['job_type', '-created_at']),
        ]

    def __str__(self) -> str:
        return f'{self.job_type} - {self.endpoint} - {self.status}'

    @property
    def is_pending_for_agent(self) -> bool:
        if self.status != self.STATUS_QUEUED:
            return False
        return not self.expires_at or self.expires_at > timezone.now()


class EndpointRestartIntent(models.Model):
    """Durable, identity-bound restart request and reconciliation state."""

    MODE_INFORM = 'inform'
    MODE_NO_USERS = 'when_no_users'
    MODE_NOTIFY_DEFER = 'notify_defer'
    MODE_WINDOW = 'authorized_window'
    MODE_APPROVAL = 'technician_approval'
    MODE_CHOICES = [(value, value) for value in (
        MODE_INFORM, MODE_NO_USERS, MODE_NOTIFY_DEFER, MODE_WINDOW, MODE_APPROVAL)]

    STATUS_PENDING_APPROVAL = 'pending_approval'
    STATUS_QUEUED = 'queued'
    STATUS_NOTIFIED = 'notified'
    STATUS_DEFERRED = 'deferred'
    STATUS_WAITING_WINDOW = 'waiting_window'
    STATUS_APPROVED = 'approved'
    STATUS_REBOOT_REQUESTED = 'reboot_requested'
    STATUS_AWAITING_RETURN = 'awaiting_return'
    STATUS_CONFIRMED = 'reboot_confirmed'
    STATUS_REPORTED = 'reported'
    STATUS_FAILED = 'failed'
    STATUS_INCONCLUSIVE = 'inconclusive'
    STATUS_CANCELLED = 'cancelled'
    STATUS_EXPIRED = 'expired'
    STATUS_CHOICES = [(value, value) for value in (
        STATUS_PENDING_APPROVAL, STATUS_QUEUED, STATUS_NOTIFIED, STATUS_DEFERRED,
        STATUS_WAITING_WINDOW, STATUS_APPROVED, STATUS_REBOOT_REQUESTED,
        STATUS_AWAITING_RETURN, STATUS_CONFIRMED, STATUS_FAILED,
        STATUS_INCONCLUSIVE, STATUS_CANCELLED, STATUS_EXPIRED, STATUS_REPORTED)]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    endpoint = models.ForeignKey('AgentMachine', on_delete=models.PROTECT,
                                 related_name='restart_intents')
    machine_id_snapshot = models.CharField(max_length=255)
    request_id = models.UUIDField()
    policy_context = models.JSONField(default=dict, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                              related_name='endpoint_restart_intents')
    actor_snapshot = models.CharField(max_length=150)
    mode = models.CharField(max_length=24, choices=MODE_CHOICES)
    reason = models.CharField(max_length=500)
    maintenance_authorized = models.BooleanField(default=False)
    window_timezone = models.CharField(max_length=80, default='America/Sao_Paulo')
    window_start = models.TimeField(default=time(19, 0))
    window_end = models.TimeField(default=time(23, 0))
    notice_minutes = models.PositiveSmallIntegerField(default=15)
    defer_minutes = models.PositiveSmallIntegerField(default=30)
    max_deferrals = models.PositiveSmallIntegerField(default=3)
    deferral_count = models.PositiveSmallIntegerField(default=0)
    force = models.BooleanField(default=False)
    status = models.CharField(max_length=24, choices=STATUS_CHOICES, default=STATUS_QUEUED)
    status_reason = models.CharField(max_length=80, blank=True)
    expires_at = models.DateTimeField()
    reconciliation_expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    next_action_at = models.DateTimeField(null=True, blank=True, db_index=True)
    baseline_last_boot_at = models.DateTimeField(null=True, blank=True)
    baseline_uptime_seconds = models.BigIntegerField(null=True, blank=True)
    reboot_requested_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name='endpoint_restart_intents_approved')
    approved_by_snapshot = models.CharField(max_length=150, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    evidence = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        permissions = [
            ('request_endpoint_restart', 'Request an authorized endpoint restart'),
            ('approve_endpoint_restart', 'Approve a pending endpoint restart'),
            ('control_endpoint_restart', 'Cancel or defer an endpoint restart'),
        ]
        constraints = [
            models.UniqueConstraint(fields=['endpoint', 'actor_snapshot', 'request_id'],
                                    name='restart_intent_actor_request_uniq'),
            models.UniqueConstraint(fields=['endpoint'], condition=models.Q(status__in=[
                'pending_approval', 'queued', 'notified', 'deferred', 'waiting_window',
                'approved', 'reboot_requested', 'awaiting_return']),
                name='restart_one_active_per_endpoint'),
            models.CheckConstraint(condition=models.Q(force=False), name='restart_intent_never_force'),
            models.CheckConstraint(condition=models.Q(notice_minutes__gte=5), name='restart_notice_min_5'),
            models.CheckConstraint(condition=models.Q(max_deferrals__lte=3), name='restart_deferrals_max_3'),
        ]
        indexes = [models.Index(fields=['endpoint', 'status', '-created_at']),
                   models.Index(fields=['status', 'next_action_at'])]


class EndpointRestartAttempt(models.Model):
    PHASES = [(value, value) for value in ('inspect', 'notify', 'execute', 'reconcile')]
    OUTCOMES = [(value, value) for value in (
        'queued', 'observed', 'notified', 'deferred', 'approved', 'no_response',
        'blocked', 'reboot_requested', 'reboot_confirmed', 'failed', 'inconclusive', 'cancelled')]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    intent = models.ForeignKey(EndpointRestartIntent, on_delete=models.PROTECT,
                               related_name='attempts')
    job = models.OneToOneField(AgentJob, on_delete=models.PROTECT,
                               related_name='restart_attempt')
    sequence = models.PositiveSmallIntegerField()
    phase = models.CharField(max_length=16, choices=PHASES)
    outcome = models.CharField(max_length=24, choices=OUTCOMES, default='queued')
    evidence = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['intent', 'sequence'], name='restart_attempt_sequence_uniq')]
        ordering = ['sequence']


class AutomationDefinition(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=120)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    state = models.CharField(max_length=16, default='active', choices=[('active', 'Active'), ('paused', 'Paused'), ('cancelled', 'Cancelled'), ('finished', 'Finished')])
    revision = models.PositiveIntegerField(default=1)
    job_type = models.CharField(max_length=80)
    payload = models.JSONField(default=dict)
    targets = models.JSONField(default=list)
    schedule = models.JSONField(default=dict)
    timezone_name = models.CharField(max_length=80)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField(null=True, blank=True)
    validity_seconds = models.PositiveIntegerField(default=900)
    offline_policy = models.CharField(max_length=16, default='expire', choices=[('wait', 'Wait within window'), ('skip', 'Skip if offline'), ('expire', 'Expire if offline')])
    next_due_at = models.DateTimeField(null=True, blank=True, db_index=True)
    retry_count = models.PositiveIntegerField(default=0)
    retry_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=80, blank=True)
    last_processed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        permissions = [('control_automation', 'Pause, resume and cancel automations'), ('execute_automation', 'Run an automation immediately')]
        indexes = [models.Index(fields=['state', 'next_due_at'])]


class AutomationOccurrence(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    definition = models.ForeignKey(AutomationDefinition, on_delete=models.PROTECT, related_name='occurrences')
    endpoint = models.ForeignKey(AgentMachine, on_delete=models.PROTECT)
    revision = models.PositiveIntegerField()
    scheduled_for = models.DateTimeField()
    expires_at = models.DateTimeField()
    job = models.OneToOneField(AgentJob, null=True, blank=True, on_delete=models.PROTECT, related_name='automation_occurrence')
    status = models.CharField(max_length=20)
    reason = models.CharField(max_length=80, blank=True)
    snapshot = models.JSONField(default=dict)
    invocation_key = models.CharField(max_length=40, default='scheduled')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['definition', 'revision', 'scheduled_for', 'endpoint', 'invocation_key'], name='automation_occurrence_unique')]
        indexes = [models.Index(fields=['definition', '-scheduled_for'])]


class AutomationSchedulerHealth(models.Model):
    key = models.CharField(max_length=32, primary_key=True, default='jobs')
    last_started_at = models.DateTimeField(null=True)
    last_success_at = models.DateTimeField(null=True)
    processed = models.PositiveIntegerField(default=0)
    failed = models.PositiveIntegerField(default=0)
    last_attempt_status = models.CharField(max_length=24, blank=True)
    last_duration_ms = models.PositiveBigIntegerField(null=True, blank=True)
    consecutive_systemic_failures = models.PositiveSmallIntegerField(default=0)
    processed_endpoints = models.PositiveIntegerField(default=0)
    blocked_endpoints = models.PositiveIntegerField(default=0)
    review_required_endpoints = models.PositiveIntegerField(default=0)
    last_failure_class = models.CharField(max_length=32, blank=True)
    last_failure_code = models.CharField(max_length=80, blank=True)
    suspended_at = models.DateTimeField(null=True, blank=True)
    suspension_reason = models.CharField(max_length=80, blank=True)
    recovered_at = models.DateTimeField(null=True, blank=True)
    recovered_by = models.CharField(max_length=150, blank=True)
    recovery_reason = models.CharField(max_length=500, blank=True)


class IntelligentExecutionPolicy(models.Model):
    """Versioned policy identity attached to the existing automation runner."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    automation_definition = models.OneToOneField(
        AutomationDefinition, on_delete=models.PROTECT, related_name='intelligent_policy')
    description = models.TextField(blank=True, max_length=2000)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        permissions = [
            ('execute_policy', 'Run intelligent execution policies'),
            ('control_policy', 'Pause, resume and cancel intelligent execution policies'),
        ]
        ordering = ['-updated_at']


class IntelligentExecutionPolicyRevision(models.Model):
    """Immutable normalized policy contract used by future occurrences."""

    TRIGGER_MANUAL = 'manual'
    TRIGGER_RECURRING = 'recurring'
    TRIGGER_CHOICES = [(TRIGGER_MANUAL, 'Manual'), (TRIGGER_RECURRING, 'Recurring')]
    CONDITION_WAIT = 'wait'
    CONDITION_IGNORE = 'ignore'
    CONDITION_HANDLING_CHOICES = [(CONDITION_WAIT, 'Wait within execution window'),
                                  (CONDITION_IGNORE, 'Ignore this occurrence')]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    policy = models.ForeignKey(IntelligentExecutionPolicy, on_delete=models.PROTECT,
                               related_name='revisions')
    revision = models.PositiveIntegerField()
    name_snapshot = models.CharField(max_length=120)
    description_snapshot = models.TextField(blank=True, max_length=2000)
    action_id = models.CharField(max_length=80)
    action_version = models.PositiveIntegerField()
    parameters = models.JSONField(default=dict)
    scope_snapshot = models.JSONField(default=list)
    scope_spec = models.JSONField(default=dict)
    trigger = models.CharField(max_length=16, choices=TRIGGER_CHOICES)
    schedule_snapshot = models.JSONField(default=dict)
    timezone_name = models.CharField(max_length=80)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField(null=True, blank=True)
    window_seconds = models.PositiveIntegerField()
    conditions = models.JSONField(default=dict)
    concurrency_limit = models.PositiveSmallIntegerField(default=1)
    offline_policy = models.CharField(max_length=16, choices=AutomationDefinition._meta.get_field('offline_policy').choices)
    condition_handling = models.CharField(max_length=16, choices=CONDITION_HANDLING_CHOICES)
    snapshot_sha256 = models.CharField(max_length=64)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                                   related_name='execution_policy_revisions')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['policy_id', 'revision']
        constraints = [
            models.UniqueConstraint(fields=['policy', 'revision'], name='exec_policy_revision_unique'),
            models.CheckConstraint(condition=models.Q(revision__gte=1), name='exec_policy_revision_positive'),
            models.CheckConstraint(condition=models.Q(concurrency_limit__gte=1, concurrency_limit__lte=25),
                                   name='exec_policy_concurrency_valid'),
            models.CheckConstraint(condition=models.Q(window_seconds__gte=60, window_seconds__lte=86400),
                                   name='exec_policy_window_valid'),
        ]
        indexes = [models.Index(fields=['policy', '-created_at'], name='exec_policy_rev_time_idx')]

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            raise ValueError('execution_policy_revision_immutable')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError('execution_policy_revision_immutable')


class ADComputerScopeSnapshot(models.Model):
    STATUS_COMPLETE = 'complete'
    STATUS_INCOMPLETE = 'incomplete'
    STATUS_CHOICES = [(STATUS_COMPLETE, 'Complete'), (STATUS_INCOMPLETE, 'Incomplete')]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, db_index=True)
    started_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    configuration_sha256 = models.CharField(max_length=64)
    content_sha256 = models.CharField(max_length=64, blank=True)
    computers = models.JSONField(default=list)
    groups = models.JSONField(default=list)
    warnings = models.JSONField(default=list)
    error_code = models.CharField(max_length=80, blank=True)
    active = models.BooleanField(default=False, db_index=True)

    class Meta:
        ordering = ['-started_at']
        constraints = [models.UniqueConstraint(fields=['active'], condition=models.Q(active=True),
                                                name='ad_scope_one_active_snapshot')]

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            previous = type(self).objects.only('status', 'started_at', 'completed_at', 'expires_at',
                'configuration_sha256', 'content_sha256', 'computers', 'groups', 'warnings', 'error_code').get(pk=self.pk)
            immutable_fields = ('status', 'started_at', 'completed_at', 'expires_at',
                'configuration_sha256', 'content_sha256', 'computers', 'groups', 'warnings', 'error_code')
            if any(getattr(previous, field) != getattr(self, field) for field in immutable_fields):
                raise ValueError('ad_scope_snapshot_immutable')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError('ad_scope_snapshot_immutable')


class ADComputerScopeState(models.Model):
    SCOPE_COMPUTERS = 'computers'
    scope_key = models.CharField(max_length=24, primary_key=True, default=SCOPE_COMPUTERS)
    current_snapshot = models.ForeignKey(ADComputerScopeSnapshot, null=True, blank=True,
                                         on_delete=models.SET_NULL, related_name='current_for_states')
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    last_status = models.CharField(max_length=16, blank=True)
    last_error_code = models.CharField(max_length=80, blank=True)
    lease_token = models.UUIDField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)


class ADComputerEndpointBinding(models.Model):
    """Explicit, audited association between an AD object and an agent identity."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    object_guid = models.CharField(max_length=36, db_index=True)
    object_sid = models.CharField(max_length=184)
    domain_dns = models.CharField(max_length=255)
    endpoint = models.ForeignKey(AgentMachine, on_delete=models.PROTECT,
                                 related_name='ad_scope_bindings')
    endpoint_uuid_snapshot = models.UUIDField()
    machine_id_snapshot = models.CharField(max_length=255)
    active = models.BooleanField(default=True, db_index=True)
    verified_at = models.DateTimeField()
    verified_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                                    related_name='verified_ad_computer_bindings')
    verification_reason = models.CharField(max_length=500)

    class Meta:
        ordering = ['domain_dns', 'object_guid']
        permissions = [('manage_adcomputerscopebinding', 'Manage audited AD computer identity bindings')]
        constraints = [
            models.UniqueConstraint(fields=['object_guid'], condition=models.Q(active=True),
                                    name='ad_scope_active_object_unique'),
            models.UniqueConstraint(fields=['object_sid'], condition=models.Q(active=True),
                                    name='ad_scope_active_sid_unique'),
            models.UniqueConstraint(fields=['endpoint'], condition=models.Q(active=True),
                                    name='ad_scope_active_endpoint_unique'),
        ]
        indexes = [models.Index(fields=['object_sid', 'active'], name='ad_scope_sid_active_idx')]


class AgentRemovalAudit(models.Model):
    """Removal evidence deliberately independent from endpoint and job FKs."""

    request_id = models.UUIDField(primary_key=True)
    job_id = models.UUIDField(unique=True)
    endpoint_id = models.UUIDField(db_index=True)
    asset_id = models.UUIDField(null=True)
    correlation_id = models.CharField(max_length=100, blank=True)
    machine_id = models.CharField(max_length=255, blank=True)
    hostname = models.CharField(max_length=255)
    requested_by = models.CharField(max_length=150)
    authorized_by = models.CharField(max_length=150)
    requested_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True)
    observed_user = models.CharField(max_length=255, null=True)
    observed_user_at = models.DateTimeField(null=True)
    observed_user_source = models.CharField(max_length=30, blank=True)
    outcome = models.CharField(max_length=32, default='pending')
    result_id = models.CharField(max_length=80, blank=True)
    agent_error_code = models.CharField(max_length=80, blank=True)
    binary_removed = models.BooleanField(null=True)
    persistent_data_preserved = models.BooleanField(null=True)
    receipt_digest = models.CharField(max_length=64, blank=True)
    auth_identity_stamp = models.CharField(max_length=64, blank=True, editable=False)


class AgentUninstallRequest(models.Model):
    STATUS_REQUESTED = 'requested'
    STATUS_WAITING_FOR_AGENT = 'waiting_for_agent'
    STATUS_DISPATCHED = 'dispatched'
    STATUS_RUNNING = 'running'
    STATUS_COMPLETED = 'completed'
    STATUS_FAILED = 'failed'
    STATUS_EXPIRED = 'expired'
    STATUS_CANCELLED = 'cancelled'
    STATUS_OUTCOME_UNKNOWN = 'outcome_unknown'
    STATUS_CHOICES = [
        (STATUS_REQUESTED, 'Requested'),
        (STATUS_WAITING_FOR_AGENT, 'Waiting for agent'),
        (STATUS_DISPATCHED, 'Dispatched'),
        (STATUS_RUNNING, 'Running'),
        (STATUS_COMPLETED, 'Completed'),
        (STATUS_FAILED, 'Failed'),
        (STATUS_EXPIRED, 'Expired'),
        (STATUS_CANCELLED, 'Cancelled'),
        (STATUS_OUTCOME_UNKNOWN, 'Outcome unknown'),
    ]

    SOURCE_PANEL = 'panel'
    SOURCE_TRAY = 'tray'
    SOURCE_CHOICES = [
        (SOURCE_PANEL, 'Panel'),
        (SOURCE_TRAY, 'Tray'),
    ]

    MODE_UNINSTALL = 'uninstall'
    MODE_PURGE = 'purge'
    MODE_CHOICES = [
        (MODE_UNINSTALL, 'Uninstall'),
        (MODE_PURGE, 'Purge'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    endpoint = models.ForeignKey(AgentMachine, on_delete=models.CASCADE, related_name='uninstall_requests')
    agent_job = models.OneToOneField(AgentJob, null=True, blank=True, on_delete=models.SET_NULL, related_name='uninstall_request')
    mode = models.CharField(max_length=20, choices=MODE_CHOICES, default=MODE_UNINSTALL)
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES)
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default=STATUS_REQUESTED, db_index=True)
    requested_by = models.CharField(max_length=150, blank=True)
    authorized_by = models.CharField(max_length=150, blank=True)
    requested_at = models.DateTimeField(default=timezone.now)
    authorized_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()
    dispatched_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    error_code = models.CharField(max_length=80, blank=True)
    error_message = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['endpoint', 'status', '-created_at']),
            models.Index(fields=['source', 'status']),
            models.Index(fields=['expires_at']),
        ]

    @property
    def is_active(self) -> bool:
        return self.status in {
            self.STATUS_REQUESTED,
            self.STATUS_WAITING_FOR_AGENT,
            self.STATUS_DISPATCHED,
            self.STATUS_RUNNING,
        }

    def mark_completed(self, status_value, error_code='', error_message=''):
        self.status = status_value
        self.completed_at = timezone.now()
        self.error_code = error_code or ''
        self.error_message = (error_message or '')[:1000]
        self.save(update_fields=['status', 'completed_at', 'error_code', 'error_message', 'updated_at'])


class AgentLocalUninstallAuthorization(models.Model):
    STATUS_ACTIVE = 'active'
    STATUS_CONSUMED = 'consumed'
    STATUS_EXPIRED = 'expired'
    STATUS_REVOKED = 'revoked'
    STATUS_CHOICES = [
        (STATUS_ACTIVE, 'Active'),
        (STATUS_CONSUMED, 'Consumed'),
        (STATUS_EXPIRED, 'Expired'),
        (STATUS_REVOKED, 'Revoked'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    endpoint = models.ForeignKey(AgentMachine, on_delete=models.CASCADE, related_name='local_uninstall_authorizations')
    uninstall_request = models.ForeignKey(AgentUninstallRequest, on_delete=models.CASCADE, related_name='local_authorizations')
    token_hash = models.CharField(max_length=64, unique=True)
    authorized_by = models.CharField(max_length=150, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_ACTIVE, db_index=True)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['endpoint', 'status', '-created_at']),
            models.Index(fields=['expires_at']),
        ]

    @classmethod
    def create_with_token(cls, *, endpoint, uninstall_request, authorized_by, ttl):
        token = generate_uninstall_authorization_token()
        auth = cls.objects.create(
            endpoint=endpoint,
            uninstall_request=uninstall_request,
            token_hash=hash_enrollment_token(token),
            authorized_by=authorized_by,
            expires_at=timezone.now() + ttl,
        )
        return auth, token

    @property
    def is_expired(self) -> bool:
        return self.expires_at <= timezone.now()

    def consume(self):
        self.status = self.STATUS_CONSUMED
        self.consumed_at = timezone.now()
        self.save(update_fields=['status', 'consumed_at'])


class AgentJobResultReceipt(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    result_id = models.CharField(max_length=80, unique=True)
    job = models.ForeignKey(
        AgentJob,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='result_receipts',
    )
    endpoint = models.ForeignKey(
        AgentMachine,
        on_delete=models.CASCADE,
        related_name='job_result_receipts',
    )
    payload_sha256 = models.CharField(max_length=64)
    first_payload = models.JSONField(default=dict, blank=True)
    conflict_count = models.PositiveIntegerField(default=0)
    last_conflict_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(default=timezone.now)
    last_seen_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-received_at']
        indexes = [
            models.Index(fields=['endpoint', '-received_at']),
            models.Index(fields=['job', '-received_at']),
        ]

    def __str__(self) -> str:
        return f'{self.result_id} - {self.endpoint}'


class AgentJobResultReceiptProgression(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    receipt = models.ForeignKey(AgentJobResultReceipt, on_delete=models.CASCADE, related_name='progressions')
    payload_sha256 = models.CharField(max_length=64)
    payload = models.JSONField(default=dict)
    job_status = models.CharField(max_length=32)
    update_id = models.CharField(max_length=80, blank=True)
    received_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['received_at']
        constraints = [
            models.UniqueConstraint(fields=['receipt', 'payload_sha256'], name='uniq_job_receipt_progression_hash'),
        ]


class AgentOperationalStatus(models.Model):
    HEALTH_HEALTHY = 'healthy'
    HEALTH_ATTENTION = 'attention'
    HEALTH_CRITICAL = 'critical'
    HEALTH_OFFLINE = 'offline'
    HEALTH_CHOICES = [
        (HEALTH_HEALTHY, 'Healthy'),
        (HEALTH_ATTENTION, 'Attention'),
        (HEALTH_CRITICAL, 'Critical'),
        (HEALTH_OFFLINE, 'Offline'),
    ]

    endpoint = models.OneToOneField(
        AgentMachine,
        on_delete=models.CASCADE,
        related_name='operational_status',
    )
    installed_version = models.CharField(max_length=50, blank=True)
    available_version = models.CharField(max_length=50, blank=True)
    last_heartbeat_at = models.DateTimeField(null=True, blank=True)
    last_inventory_at = models.DateTimeField(null=True, blank=True)
    last_agent_start_at = models.DateTimeField(null=True, blank=True)
    agent_uptime_seconds = models.BigIntegerField(null=True, blank=True)
    service_status = models.CharField(max_length=80, blank=True)
    current_user = models.CharField(max_length=255, blank=True)
    current_ip = models.GenericIPAddressField(null=True, blank=True)
    pending_result_count = models.PositiveIntegerField(default=0)
    running_job_count = models.PositiveIntegerField(default=0)
    last_error_code = models.CharField(max_length=80, blank=True)
    last_error_message = models.TextField(blank=True)
    last_error_component = models.CharField(max_length=80, blank=True)
    last_error_at = models.DateTimeField(null=True, blank=True)

    update_id = models.CharField(max_length=80, blank=True)
    update_job_id = models.CharField(max_length=80, blank=True)
    from_version = models.CharField(max_length=50, blank=True)
    target_version = models.CharField(max_length=50, blank=True)
    update_current_stage = models.CharField(max_length=80, blank=True)
    update_status = models.CharField(max_length=40, blank=True)
    update_started_at = models.DateTimeField(null=True, blank=True)
    update_completed_at = models.DateTimeField(null=True, blank=True)
    rollback_status = models.CharField(max_length=40, blank=True)
    rollback_attempt = models.PositiveIntegerField(default=0)
    health_check_confirmed = models.BooleanField(default=False)
    update_error_code = models.CharField(max_length=80, blank=True)
    update_error_message = models.TextField(blank=True)
    rollback_error_code = models.CharField(max_length=80, blank=True)
    rollback_error_message = models.TextField(blank=True)
    package_url_sanitized = models.CharField(max_length=500, blank=True)

    result_pending_count = models.PositiveIntegerField(default=0)
    result_oldest_pending_at = models.DateTimeField(null=True, blank=True)
    result_retrying_count = models.PositiveIntegerField(default=0)
    result_quarantined_count = models.PositiveIntegerField(default=0)
    result_queue_full = models.BooleanField(default=False)
    result_last_send_error = models.TextField(blank=True)

    health_indicator = models.CharField(max_length=20, choices=HEALTH_CHOICES, default=HEALTH_HEALTHY)
    raw_payload = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['endpoint__hostname']
        indexes = [
            models.Index(fields=['health_indicator']),
            models.Index(fields=['service_status']),
            models.Index(fields=['update_status']),
            models.Index(fields=['result_queue_full']),
            models.Index(fields=['last_error_code']),
        ]

    def __str__(self) -> str:
        return f'{self.endpoint} - {self.health_indicator}'


class MaintenanceRun(models.Model):
    STATUS_RUNNING = 'running'
    STATUS_SUCCESS = 'success'
    STATUS_PARTIAL = 'partial'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = [
        (STATUS_RUNNING, 'Running'),
        (STATUS_SUCCESS, 'Success'),
        (STATUS_PARTIAL, 'Partial'),
        (STATUS_FAILED, 'Failed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_RUNNING)
    triggered_by = models.CharField(max_length=80, default='manual')
    dry_run = models.BooleanField(default=False)
    total_tasks = models.PositiveIntegerField(default=0)
    successful_tasks = models.PositiveIntegerField(default=0)
    failed_tasks = models.PositiveIntegerField(default=0)
    skipped_tasks = models.PositiveIntegerField(default=0)
    duration_seconds = models.FloatField(null=True, blank=True)
    summary = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-started_at']
        indexes = [
            models.Index(fields=['status', '-started_at']),
            models.Index(fields=['-started_at']),
            models.Index(fields=['dry_run', '-started_at']),
        ]

    def __str__(self) -> str:
        return f'Maintenance {self.started_at:%Y-%m-%d %H:%M:%S} - {self.status}'


class MaintenanceTaskResult(models.Model):
    STATUS_SUCCESS = 'success'
    STATUS_FAILED = 'failed'
    STATUS_SKIPPED = 'skipped'
    STATUS_CHOICES = [
        (STATUS_SUCCESS, 'Success'),
        (STATUS_FAILED, 'Failed'),
        (STATUS_SKIPPED, 'Skipped'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    run = models.ForeignKey(
        MaintenanceRun,
        on_delete=models.CASCADE,
        related_name='task_results',
    )
    task_name = models.CharField(max_length=120)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES)
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True, blank=True)
    duration_seconds = models.FloatField(null=True, blank=True)
    output = models.TextField(blank=True)
    error = models.TextField(blank=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['started_at']
        indexes = [
            models.Index(fields=['run', 'started_at']),
            models.Index(fields=['task_name']),
            models.Index(fields=['status']),
        ]

    def __str__(self) -> str:
        return f'{self.task_name} - {self.status}'


from .rollout_models import AgentRolloutAttempt, AgentRolloutCampaign, AgentRolloutCoverageRound, AgentRolloutWave, AgentRolloutTarget
from .software_publisher_models import (SoftwarePublisherGrant, SoftwarePublisherPolicyReconciliationState,
                                        SoftwarePublisherPolicyRevision, SoftwarePublisherRecord)
from .software_campaign_models import (SoftwareDeploymentAttempt, SoftwareDeploymentCampaign,
                                        SoftwareDeploymentSchedulerState, SoftwareDeploymentTarget)
from .printer_profile_models import PrinterProfile, PrinterProfileRevision
from .printer_campaign_models import (PrinterOperationCampaign, PrinterOperationCampaignAttempt,
                                      PrinterOperationCampaignSchedulerState, PrinterOperationCampaignTarget)
