"""Re-arm due, explicitly authorized Stable retries within the same campaign."""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import (AgentJob, AgentJobResultReceipt, AgentRelease, AgentReleaseSigningKey,
                     AgentRolloutAttempt, AgentRolloutCampaign, AgentRolloutTarget,
                     AuditEvent, InventorySnapshot)
from .rollout_planning import release_safety
from .stable_retry import retry_evidence_valid


@transaction.atomic
def prepare_due_stable_retries(campaign_id, *, now=None):
    now = now or timezone.now()
    campaign = AgentRolloutCampaign.objects.select_for_update().get(pk=campaign_id)
    if campaign.state != 'running' or not campaign.release_snapshot.get('stable_desktop_profile'):
        return 0
    release = AgentRelease.objects.select_for_update().get(pk=campaign.release_id)
    from .stable_coverage import latest_stable_release_id
    if latest_stable_release_id() != release.pk:
        return 0
    key = AgentReleaseSigningKey.objects.select_for_update().filter(key_id=release.signature_key_id).first()
    if release_safety(release, key, now):
        return 0
    candidate_attempts = AgentRolloutAttempt.objects.filter(
        target__campaign=campaign, outcome__in=['retry_scheduled', 'awaiting_condition'],
        ordinal__lt=4, job__status=AgentJob.STATUS_FAILED,
    ).select_related('target').order_by('target__endpoint_id', 'ordinal')
    target_ids = list(candidate_attempts.values_list('target_id', flat=True).distinct())
    # Keep the same Campaign -> Target -> Attempt lock order as reconciliation
    # so a retry scheduler cannot deadlock a concurrent result reconciliation.
    locked_targets = {
        target.pk: target for target in AgentRolloutTarget.objects.select_for_update(of=('self',))
        .filter(pk__in=target_ids).order_by('endpoint_id', 'pk')
    }
    attempts = list(AgentRolloutAttempt.objects.select_for_update(of=('self',)).filter(
        pk__in=candidate_attempts.values('pk'), target_id__in=locked_targets,
    ).select_related('job').order_by('target__endpoint_id', 'ordinal'))
    receipts_by_job = {}
    job_ids = [attempt.job_id for attempt in attempts if attempt.job_id]
    for receipt in AgentJobResultReceipt.objects.filter(job_id__in=job_ids).order_by('received_at'):
        receipts_by_job.setdefault(receipt.job_id, []).append(receipt)
    for attempt in attempts:
        target = locked_targets[attempt.target_id]
        if target.state != 'running':
            continue
        job_receipts = receipts_by_job.get(attempt.job_id, [])
        receipt = next((row for row in job_receipts if row.result_id == attempt.job.result_id), None) if attempt.job else None
        valid_evidence = retry_evidence_valid(
            target, attempt.job, receipt,
            receipt_conflicts=sum(row.conflict_count for row in job_receipts))
        if attempt.outcome == 'retry_scheduled':
            if not attempt.retry_after or attempt.retry_after > now:
                continue
            if not valid_evidence:
                attempt.outcome, attempt.failure_class, attempt.reason_code = (
                    'inconclusive', 'evidence_changed', 'retry_evidence_no_longer_valid')
                attempt.retry_after = None
                attempt.reconciled_at = now
                attempt.evidence = {'retry_evidence_valid': False, 'job_status': attempt.job.status if attempt.job else ''}
                attempt.save(update_fields=['outcome', 'failure_class', 'reason_code', 'retry_after', 'reconciled_at', 'evidence'])
                AuditEvent.objects.create(event_type='rollout.retry_blocked', title='Stable retry blocked by invalid evidence',
                    severity=AuditEvent.SEVERITY_WARNING, actor_type=AuditEvent.ACTOR_SCHEDULER,
                    actor_name='RolloutRetryScheduler', metadata={'campaign_id': str(campaign.pk),
                        'target_id': str(target.pk), 'attempt_id': str(attempt.pk),
                        'previous_job_id': str(attempt.job_id), 'reason_code': attempt.reason_code})
                continue
        else:
            if not valid_evidence:
                continue
            snapshot = InventorySnapshot.objects.filter(
                machine_id=target.endpoint_id, received_at__gte=now - timedelta(hours=24),
                received_at__lte=now).order_by('-received_at').first()
            required = release.size * 2
            # The updater stages under ProgramData on the Windows system
            # volume. Unknown drive identity is not proof of recovered space.
            system_disks = [row for row in (snapshot.disks or []) if isinstance(row, dict)
                            and row.get('is_system_drive') is True] if snapshot else []
            if not required or not system_disks or not any(
                type(row.get('free_bytes')) is int and row['free_bytes'] >= required
                for row in system_disks
            ):
                continue
        if AgentJob.objects.filter(endpoint_id=target.endpoint_id, job_type__in=('update_agent', 'repair_agent', 'uninstall_agent'),
                                   status__in=('queued', 'sent', 'running')).exists():
            continue
        attempt.outcome = 'retry_ready'
        attempt.reason_code = 'backoff_elapsed_ready_for_dispatch'
        attempt.save(update_fields=['outcome', 'reason_code'])
        AuditEvent.objects.create(event_type='rollout.retry_ready', title='Stable retry ready for dispatch',
            actor_type=AuditEvent.ACTOR_SCHEDULER, actor_name='RolloutRetryScheduler',
            metadata={'campaign_id': str(campaign.pk), 'target_id': str(target.pk),
                      'attempt_id': str(attempt.pk), 'ordinal': attempt.ordinal + 1,
                      'previous_job_id': str(attempt.job_id), 'release_id': str(campaign.release_id)})
    return sum(1 for attempt in attempts if attempt.outcome == 'retry_ready')
