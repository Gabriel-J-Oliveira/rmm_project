"""Auditable, immutable-cohort software deployment campaigns."""
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class SoftwareDeploymentCampaign(models.Model):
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
    state = models.CharField(max_length=16, choices=[(value, value) for value in STATES], default=STATE_RUNNING)
    package = models.ForeignKey('SoftwarePackageRecord', on_delete=models.PROTECT, related_name='deployment_campaigns')
    package_snapshot = models.JSONField(default=dict)
    operation = models.CharField(max_length=16, choices=[('install', 'Install'), ('update', 'Update'), ('uninstall', 'Uninstall')])
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='software_deployment_campaigns')
    operator_snapshot = models.JSONField(default=dict)
    authorization = models.CharField(max_length=100, default='agents.execute_softwarepackageoperation')
    target_selection_hash = models.CharField(max_length=64)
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
        indexes = [models.Index(fields=['state', 'scheduled_at']), models.Index(fields=['-created_at'])]
        constraints = [
            models.CheckConstraint(condition=models.Q(state__in=['scheduled', 'running', 'paused', 'cancel_requested', 'completed', 'cancelled', 'expired']), name='software_campaign_state_valid'),
            models.CheckConstraint(condition=models.Q(operation__in=['install', 'update', 'uninstall']), name='software_campaign_operation_valid'),
            models.CheckConstraint(condition=models.Q(concurrency_limit__gte=1, concurrency_limit__lte=25), name='software_campaign_concurrency_limit_valid'),
            models.CheckConstraint(condition=models.Q(admission_limit__gte=1, admission_limit__lte=25), name='software_campaign_admission_limit_valid'),
            models.CheckConstraint(condition=models.Q(max_additional_retries__lte=3), name='software_campaign_retry_limit_valid'),
        ]

    IMMUTABLE_FIELDS = (
        'request_id', 'package_id', 'package_snapshot', 'operation', 'operator_id', 'operator_snapshot',
        'authorization', 'target_selection_hash', 'preflight_summary', 'scheduled_at',
        'offline_deadline_at', 'timezone_name', 'concurrency_limit', 'admission_limit',
        'max_additional_retries', 'retry_delays_seconds',
    )

    def save(self, *args, **kwargs):
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            if previous and any(getattr(previous, name) != getattr(self, name) for name in self.IMMUTABLE_FIELDS):
                raise ValueError('software_deployment_campaign_snapshot_immutable')
        return super().save(*args, **kwargs)


class SoftwareDeploymentTarget(models.Model):
    STATE_EXCLUDED = 'excluded'
    STATE_READY = 'ready'
    STATE_WAITING_ONLINE = 'waiting_online'
    STATE_WAITING_CONFLICT = 'waiting_conflict'
    STATE_QUEUED = 'queued'
    STATE_SENT = 'sent'
    STATE_RUNNING = 'running'
    STATE_RETRY_WAIT = 'retry_wait'
    STATE_REBOOT_PENDING = 'reboot_pending'
    STATE_SUCCEEDED = 'succeeded'
    STATE_ALREADY_SATISFIED = 'already_satisfied'
    STATE_FAILED = 'failed'
    STATE_INCONCLUSIVE = 'inconclusive'
    STATE_BLOCKED = 'blocked'
    STATE_CANCELLED = 'cancelled'
    STATE_EXPIRED = 'expired'
    STATES = (
        STATE_EXCLUDED, STATE_READY, STATE_WAITING_ONLINE, STATE_WAITING_CONFLICT, STATE_QUEUED, STATE_SENT,
        STATE_RUNNING, STATE_RETRY_WAIT, STATE_REBOOT_PENDING, STATE_SUCCEEDED,
        STATE_ALREADY_SATISFIED, STATE_FAILED, STATE_INCONCLUSIVE, STATE_BLOCKED,
        STATE_CANCELLED, STATE_EXPIRED,
    )
    ACTIVE_STATES = (STATE_READY, STATE_WAITING_ONLINE, STATE_WAITING_CONFLICT, STATE_QUEUED, STATE_SENT, STATE_RUNNING, STATE_RETRY_WAIT)
    TERMINAL_STATES = (STATE_EXCLUDED, STATE_REBOOT_PENDING, STATE_SUCCEEDED, STATE_ALREADY_SATISFIED,
                       STATE_FAILED, STATE_INCONCLUSIVE, STATE_BLOCKED, STATE_CANCELLED, STATE_EXPIRED)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    campaign = models.ForeignKey(SoftwareDeploymentCampaign, on_delete=models.PROTECT, related_name='targets')
    endpoint = models.ForeignKey('AgentMachine', null=True, blank=True, on_delete=models.SET_NULL, related_name='software_deployment_targets')
    endpoint_uuid_snapshot = models.UUIDField()
    machine_id_snapshot = models.CharField(max_length=255, blank=True)
    hostname_snapshot = models.CharField(max_length=255, blank=True)
    identity_snapshot = models.JSONField(default=dict)
    eligibility_snapshot = models.JSONField(default=dict)
    state = models.CharField(max_length=24, choices=[(value, value) for value in STATES])
    reason_code = models.CharField(max_length=80, blank=True)
    reason_message = models.CharField(max_length=300, blank=True)
    attempt_count = models.PositiveIntegerField(default=0)
    retry_count = models.PositiveSmallIntegerField(default=0)
    current_job = models.ForeignKey('AgentJob', null=True, blank=True, on_delete=models.SET_NULL, related_name='software_deployment_current_targets')
    next_retry_at = models.DateTimeField(null=True, blank=True)
    last_error_code = models.CharField(max_length=80, blank=True)
    last_result_snapshot = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['created_at', 'id']
        indexes = [
            models.Index(fields=['campaign', 'state', 'created_at']),
            models.Index(fields=['endpoint_uuid_snapshot', 'state']),
            models.Index(fields=['state', 'next_retry_at']),
        ]
        constraints = [
            models.UniqueConstraint(fields=['campaign', 'endpoint_uuid_snapshot'], name='software_campaign_target_unique_endpoint'),
            models.CheckConstraint(condition=models.Q(state__in=['excluded', 'ready', 'waiting_online', 'waiting_conflict', 'queued', 'sent', 'running', 'retry_wait', 'reboot_pending', 'succeeded', 'already_satisfied', 'failed', 'inconclusive', 'blocked', 'cancelled', 'expired']), name='software_campaign_target_state_valid'),
            models.CheckConstraint(condition=models.Q(retry_count__lte=3), name='software_campaign_target_retries_valid'),
        ]

    IMMUTABLE_FIELDS = ('campaign_id', 'endpoint_uuid_snapshot', 'machine_id_snapshot', 'hostname_snapshot',
                        'identity_snapshot', 'eligibility_snapshot')

    def save(self, *args, **kwargs):
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            if previous and any(getattr(previous, name) != getattr(self, name) for name in self.IMMUTABLE_FIELDS):
                raise ValueError('software_deployment_target_snapshot_immutable')
        return super().save(*args, **kwargs)


class SoftwareDeploymentAttempt(models.Model):
    OUTCOMES = ('queued', 'succeeded', 'reboot_pending', 'already_satisfied', 'retry_scheduled',
                'permanent_failure', 'inconclusive', 'cancelled', 'expired')
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    target = models.ForeignKey(SoftwareDeploymentTarget, on_delete=models.PROTECT, related_name='attempts')
    ordinal = models.PositiveIntegerField()
    request_id = models.UUIDField(unique=True)
    job = models.ForeignKey('AgentJob', null=True, blank=True, on_delete=models.SET_NULL, related_name='software_deployment_attempts')
    job_uuid_snapshot = models.UUIDField(null=True, blank=True)
    outcome = models.CharField(max_length=24, choices=[(value, value) for value in OUTCOMES], default='queued')
    reason_code = models.CharField(max_length=80, blank=True)
    retry_after = models.DateTimeField(null=True, blank=True)
    result_snapshot = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    reconciled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['target_id', 'ordinal']
        constraints = [
            models.UniqueConstraint(fields=['target', 'ordinal'], name='software_campaign_attempt_ordinal'),
            models.CheckConstraint(condition=models.Q(ordinal__gte=1), name='software_campaign_attempt_ordinal_valid'),
            models.CheckConstraint(condition=models.Q(outcome__in=['queued', 'succeeded', 'reboot_pending', 'already_satisfied', 'retry_scheduled', 'permanent_failure', 'inconclusive', 'cancelled', 'expired']), name='software_campaign_attempt_outcome_valid'),
        ]

    def save(self, *args, **kwargs):
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            if previous and (previous.target_id != self.target_id or previous.ordinal != self.ordinal
                             or previous.request_id != self.request_id or previous.job_uuid_snapshot != self.job_uuid_snapshot):
                raise ValueError('software_deployment_attempt_binding_immutable')
        return super().save(*args, **kwargs)


class SoftwareDeploymentSchedulerState(models.Model):
    key = models.CharField(primary_key=True, max_length=24, default='fleet')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(key='fleet'), name='software_campaign_scheduler_singleton')]
