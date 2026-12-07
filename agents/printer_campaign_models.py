"""Auditable, immutable-cohort printer operation campaigns."""
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class PrinterOperationCampaign(models.Model):
    STATE_SCHEDULED = 'scheduled'
    STATE_RUNNING = 'running'
    STATE_PAUSED = 'paused'
    STATE_CANCEL_REQUESTED = 'cancel_requested'
    STATE_COMPLETED = 'completed'
    STATE_CANCELLED = 'cancelled'
    STATE_EXPIRED = 'expired'
    STATES = (STATE_SCHEDULED, STATE_RUNNING, STATE_PAUSED, STATE_CANCEL_REQUESTED,
              STATE_COMPLETED, STATE_CANCELLED, STATE_EXPIRED)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    request_id = models.UUIDField(unique=True)
    request_sha256 = models.CharField(max_length=64)
    state = models.CharField(max_length=24, choices=[(value, value) for value in STATES], default=STATE_RUNNING)
    profile = models.ForeignKey('PrinterProfile', on_delete=models.PROTECT, related_name='operation_campaigns')
    profile_revision = models.ForeignKey('PrinterProfileRevision', on_delete=models.PROTECT,
                                         related_name='operation_campaigns')
    # Policy-origin campaigns share the 08D lifecycle and executor. The policy
    # revision/window binding makes campaign creation idempotent across workers.
    source_policy_revision = models.ForeignKey('IntelligentExecutionPolicyRevision', null=True, blank=True,
        on_delete=models.PROTECT, related_name='printer_campaigns')
    source_window_start = models.DateTimeField(null=True, blank=True)
    source_policy_snapshot = models.JSONField(default=dict, blank=True)
    profile_snapshot = models.JSONField(default=dict)
    operation = models.CharField(max_length=16, choices=[(value, value) for value in
        ('install', 'update', 'repair', 'remove')])
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                                 related_name='printer_operation_campaigns')
    operator_snapshot = models.JSONField(default=dict)
    authorization = models.CharField(max_length=100, default='agents.execute_printeroperationcampaign')
    target_selection_sha256 = models.CharField(max_length=64)
    preflight_summary = models.JSONField(default=dict)
    scheduled_at = models.DateTimeField()
    offline_deadline_at = models.DateTimeField()
    timezone_name = models.CharField(max_length=80, default='America/Sao_Paulo')
    concurrency_limit = models.PositiveSmallIntegerField(default=5)
    admission_limit = models.PositiveSmallIntegerField(default=25)
    max_additional_retries = models.PositiveSmallIntegerField(default=3)
    retry_delays_seconds = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(default=timezone.now)
    started_at = models.DateTimeField(null=True, blank=True)
    paused_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    last_processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        permissions = [('execute_printeroperationcampaign', 'Create and control printer operation campaigns')]
        indexes = [models.Index(fields=['state', 'scheduled_at']), models.Index(fields=['-created_at'])]
        constraints = [
            models.CheckConstraint(condition=models.Q(state__in=['scheduled', 'running', 'paused',
                'cancel_requested', 'completed', 'cancelled', 'expired']), name='printer_campaign_state_valid'),
            models.CheckConstraint(condition=models.Q(operation__in=['install', 'update', 'repair', 'remove']),
                                   name='printer_campaign_operation_valid'),
            models.CheckConstraint(condition=models.Q(concurrency_limit__gte=1, concurrency_limit__lte=25),
                                   name='printer_campaign_concurrency_valid'),
            models.CheckConstraint(condition=models.Q(admission_limit__gte=1, admission_limit__lte=25),
                                   name='printer_campaign_admission_valid'),
            models.CheckConstraint(condition=models.Q(max_additional_retries__lte=3),
                                   name='printer_campaign_retry_limit_valid'),
            models.UniqueConstraint(fields=['source_policy_revision', 'source_window_start'],
                condition=models.Q(source_policy_revision__isnull=False, source_window_start__isnull=False),
                name='printer_policy_campaign_window_unique'),
        ]

    IMMUTABLE_FIELDS = ('request_id', 'request_sha256', 'profile_id', 'profile_revision_id', 'profile_snapshot', 'operation',
        'operator_id', 'operator_snapshot', 'authorization', 'target_selection_sha256', 'preflight_summary',
        'scheduled_at', 'offline_deadline_at', 'timezone_name', 'concurrency_limit', 'admission_limit',
        'max_additional_retries', 'retry_delays_seconds', 'source_policy_revision_id', 'source_window_start',
        'source_policy_snapshot')

    def save(self, *args, **kwargs):
        if self.pk:
            old = type(self).objects.filter(pk=self.pk).first()
            if old and any(getattr(old, name) != getattr(self, name) for name in self.IMMUTABLE_FIELDS):
                raise ValueError('printer_campaign_snapshot_immutable')
        return super().save(*args, **kwargs)


class PrinterOperationCampaignTarget(models.Model):
    STATE_EXCLUDED = 'excluded'
    STATE_READY = 'ready'
    STATE_WAITING_ONLINE = 'waiting_online'
    STATE_WAITING_CONFLICT = 'waiting_conflict'
    STATE_WAITING_CONDITION = 'waiting_condition'
    STATE_QUEUED = 'queued'
    STATE_SENT = 'sent'
    STATE_RUNNING = 'running'
    STATE_RETRY_WAIT = 'retry_wait'
    STATE_PENDING_INSTALL = 'pending_install'
    STATE_PENDING_REMOVE = 'pending_remove'
    STATE_SUCCEEDED = 'succeeded'
    STATE_FAILED = 'failed'
    STATE_INCONCLUSIVE = 'inconclusive'
    STATE_BLOCKED = 'blocked'
    STATE_CANCELLED = 'cancelled'
    STATE_EXPIRED = 'expired'
    STATES = (STATE_EXCLUDED, STATE_READY, STATE_WAITING_ONLINE, STATE_WAITING_CONFLICT,
        STATE_WAITING_CONDITION, STATE_QUEUED,
        STATE_SENT, STATE_RUNNING, STATE_RETRY_WAIT, STATE_PENDING_INSTALL, STATE_PENDING_REMOVE,
        STATE_SUCCEEDED, STATE_FAILED, STATE_INCONCLUSIVE, STATE_BLOCKED, STATE_CANCELLED, STATE_EXPIRED)
    ACTIVE_STATES = (STATE_READY, STATE_WAITING_ONLINE, STATE_WAITING_CONFLICT, STATE_WAITING_CONDITION, STATE_QUEUED,
                     STATE_SENT, STATE_RUNNING, STATE_RETRY_WAIT)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    campaign = models.ForeignKey(PrinterOperationCampaign, on_delete=models.PROTECT, related_name='targets')
    endpoint = models.ForeignKey('AgentMachine', null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name='printer_operation_campaign_targets')
    endpoint_uuid_snapshot = models.UUIDField(db_index=True)
    machine_id_snapshot = models.CharField(max_length=255, blank=True)
    hostname_snapshot = models.CharField(max_length=255, blank=True)
    identity_snapshot = models.JSONField(default=dict)
    eligibility_snapshot = models.JSONField(default=dict)
    automation_occurrence = models.OneToOneField('AutomationOccurrence', null=True, blank=True,
        on_delete=models.PROTECT, related_name='printer_campaign_target')
    state = models.CharField(max_length=24, choices=[(value, value) for value in STATES])
    reason_code = models.CharField(max_length=80, blank=True)
    reason_message = models.CharField(max_length=300, blank=True)
    materialized_count = models.PositiveIntegerField(default=0)
    dispatched_count = models.PositiveIntegerField(default=0)
    retry_count = models.PositiveSmallIntegerField(default=0)
    current_job = models.ForeignKey('AgentJob', null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name='printer_campaign_current_targets')
    next_retry_at = models.DateTimeField(null=True, blank=True)
    last_result_snapshot = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['created_at', 'id']
        indexes = [models.Index(fields=['campaign', 'state', 'created_at']),
                   models.Index(fields=['endpoint_uuid_snapshot', 'state']),
                   models.Index(fields=['state', 'next_retry_at'])]
        constraints = [
            models.UniqueConstraint(fields=['campaign', 'endpoint_uuid_snapshot'], name='printer_campaign_target_endpoint_unique'),
            models.CheckConstraint(condition=models.Q(state__in=['excluded', 'ready', 'waiting_online',
                'waiting_conflict', 'waiting_condition', 'queued', 'sent', 'running', 'retry_wait', 'pending_install',
                'pending_remove', 'succeeded', 'failed', 'inconclusive', 'blocked', 'cancelled', 'expired']),
                name='printer_campaign_target_state_valid'),
            models.CheckConstraint(condition=models.Q(retry_count__lte=3), name='printer_campaign_target_retry_valid'),
        ]

    IMMUTABLE_FIELDS = ('campaign_id', 'endpoint_uuid_snapshot', 'machine_id_snapshot', 'hostname_snapshot',
                        'identity_snapshot', 'eligibility_snapshot')

    def save(self, *args, **kwargs):
        if self.pk:
            old = type(self).objects.filter(pk=self.pk).first()
            if old and any(getattr(old, name) != getattr(self, name) for name in self.IMMUTABLE_FIELDS):
                raise ValueError('printer_campaign_target_snapshot_immutable')
        return super().save(*args, **kwargs)


class PrinterOperationCampaignAttempt(models.Model):
    OUTCOMES = ('materialized', 'sent', 'running', 'succeeded', 'pending_install', 'pending_remove',
                'retry_scheduled', 'failed', 'inconclusive', 'cancelled', 'expired', 'blocked')
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    target = models.ForeignKey(PrinterOperationCampaignTarget, on_delete=models.PROTECT, related_name='attempts')
    ordinal = models.PositiveIntegerField()
    request_id = models.UUIDField(unique=True)
    job = models.ForeignKey('AgentJob', null=True, blank=True, on_delete=models.SET_NULL,
                            related_name='printer_operation_campaign_attempts')
    job_uuid_snapshot = models.UUIDField(null=True, blank=True)
    outcome = models.CharField(max_length=24, choices=[(value, value) for value in OUTCOMES], default='materialized')
    reason_code = models.CharField(max_length=80, blank=True)
    retry_after = models.DateTimeField(null=True, blank=True)
    retry_proof = models.JSONField(default=dict, blank=True)
    result_snapshot = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    reconciled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['target_id', 'ordinal']
        constraints = [
            models.UniqueConstraint(fields=['target', 'ordinal'], name='printer_campaign_attempt_ordinal'),
            models.CheckConstraint(condition=models.Q(ordinal__gte=1), name='printer_campaign_attempt_ordinal_valid'),
            models.CheckConstraint(condition=models.Q(outcome__in=['materialized', 'sent', 'running', 'succeeded',
                'pending_install', 'pending_remove', 'retry_scheduled', 'failed', 'inconclusive', 'cancelled',
                'expired', 'blocked']), name='printer_campaign_attempt_outcome_valid'),
        ]

    def save(self, *args, **kwargs):
        if self.pk:
            old = type(self).objects.filter(pk=self.pk).first()
            if old and (old.target_id != self.target_id or old.ordinal != self.ordinal
                        or old.request_id != self.request_id or old.job_uuid_snapshot != self.job_uuid_snapshot):
                raise ValueError('printer_campaign_attempt_binding_immutable')
        return super().save(*args, **kwargs)


class PrinterOperationCampaignSchedulerState(models.Model):
    """Shared serialization point for printer campaign and individual dispatches."""
    key = models.CharField(primary_key=True, max_length=24, default='fleet')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(key='fleet'), name='printer_campaign_scheduler_singleton')]
