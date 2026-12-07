"""Read persisted rollout evidence and reconcile targets without dispatching work."""
from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .job_progress import job_installed_version, job_stage, job_stale_info, job_target_version
from .models import (
    AgentJob,
    AgentJobResultReceipt,
    AgentOperationalStatus,
    AgentRolloutAttempt,
    AgentRolloutCampaign,
    AgentRolloutTarget,
    AuditEvent,
)
from .versioning import compare_versions
from .stable_retry import classify_retry_evidence, job_binding_valid, retry_delay, retry_evidence_valid


TERMINAL_TARGET_STATES = {'succeeded', 'already_current', 'failed', 'rolled_back', 'cancelled'}
FAILED_JOB_STATUSES = {
    AgentJob.STATUS_FAILED,
    AgentJob.STATUS_UNSUPPORTED,
    AgentJob.STATUS_INVALID_PARAMETERS,
    AgentJob.STATUS_INTERRUPTED,
    AgentJob.STATUS_EXPIRED,
    AgentJob.STATUS_TIMED_OUT,
    AgentJob.STATUS_DUPLICATE,
    AgentJob.STATUS_ROLLBACK_FAILED,
}


def _dict(value):
    return value if isinstance(value, dict) else {}


def _health_confirmed(job, operational_status):
    result = _dict(job.result)
    health = _dict(result.get('health_check'))
    primary = bool(result.get('health_check_confirmed') or health.get('confirmed') or health.get('success'))
    operational = bool(
        operational_status
        and operational_status.health_check_confirmed
        and str(operational_status.update_job_id or '') == str(job.pk)
    )
    return primary or operational, 'final_result' if primary else ('operational_status' if operational else '')


def _binding_valid(target, job):
    return job_binding_valid(target, job)


def _external_current_confirmed(target, operational_status, *, now, active_job_exists):
    endpoint = target.endpoint
    status = operational_status
    expected = target.campaign.release.version
    if (not target.campaign.release_snapshot.get('stable_desktop_profile') or active_job_exists
            or not status or status.health_indicator not in {'healthy', 'attention'}
            or not status.installed_version or compare_versions(status.installed_version, expected) != 0
            or not status.last_heartbeat_at or status.last_heartbeat_at > now
            or (now - status.last_heartbeat_at).total_seconds() > target.campaign.freshness_seconds
            or not endpoint.last_seen_at or endpoint.last_seen_at > now
            or (now - endpoint.last_seen_at).total_seconds() > target.campaign.freshness_seconds
            or endpoint.status != endpoint.STATUS_ONLINE or not endpoint.is_active
            or endpoint.agent_lifecycle_status != 'installed'
            or compare_versions(endpoint.agent_version, expected) != 0
            or endpoint.machine_id != target.endpoint_machine_id_snapshot):
        return False
    return True


def evaluate_rollout_target(target, *, receipt=None, receipt_conflicts=0, operational_status=None,
                            active_job_exists=False, attempt=None, now=None):
    """Purely classify already-loaded evidence for one frozen rollout target."""
    now = now or timezone.now()
    job = attempt.job if attempt and attempt.job_id else target.agent_job
    target_version = job_target_version(job) if job else target.campaign.release.version
    installed_version = job_installed_version(job) if job else ''
    health_confirmed, health_source = _health_confirmed(job, operational_status) if job else (False, '')
    stale = job_stale_info(job, now=now) if job else {
        'is_stale': False, 'stale_reason': '', 'stale_since': None, 'expected_timeout_at': None,
    }
    endpoint_online = target.endpoint.status == target.endpoint.STATUS_ONLINE
    if target.endpoint.last_seen_at and now - target.endpoint.last_seen_at > timedelta(minutes=5):
        endpoint_online = False
    receipt_present = bool(
        receipt and job and job.result_id and receipt.result_id == job.result_id
        and receipt.job_id == job.pk and receipt.endpoint_id == target.endpoint_id
    )
    receipt_conflict_count = max(int(receipt_conflicts or 0), receipt.conflict_count if receipt_present else 0)
    receipt_conflict = receipt_conflict_count > 0
    binding_valid = _binding_valid(target, job)
    terminal = False
    desired_state = target.state
    classification = 'not_dispatched'
    reason = 'target_has_no_job'

    hard_stop = False
    if not binding_valid and target.agent_job_id:
        classification, reason = 'binding_invalid', 'rollout_job_binding_invalid'
        desired_state, hard_stop = 'running', True
    elif job and job.status in {AgentJob.STATUS_ROLLED_BACK, AgentJob.STATUS_ROLLBACK_FAILED}:
        desired_state = 'rolled_back' if job.status == AgentJob.STATUS_ROLLED_BACK else 'failed'
        classification = 'rolled_back' if job.status == AgentJob.STATUS_ROLLED_BACK else 'rollback_failed'
        reason, terminal, hard_stop = f'job_{job.status}', True, True
    elif receipt_conflict:
        desired_state, classification, reason, hard_stop = 'running', 'receipt_conflict', 'result_receipt_conflict', True
    elif job:
        if job.status in {AgentJob.STATUS_QUEUED, AgentJob.STATUS_SENT}:
            desired_state = 'queued'
            classification = 'queued' if job.status == AgentJob.STATUS_QUEUED else 'dispatched'
            reason = f'job_{job.status}'
        elif job.status == AgentJob.STATUS_RUNNING:
            desired_state, classification, reason = 'running', 'running', 'job_running'
        elif job.status == AgentJob.STATUS_ROLLED_BACK:
            desired_state, classification, reason, terminal = 'rolled_back', 'rolled_back', 'job_rolled_back', True
        elif job.status == AgentJob.STATUS_CANCELLED:
            desired_state, classification, reason, terminal = 'cancelled', 'cancelled', 'job_cancelled', True
        elif job.status in FAILED_JOB_STATUSES:
            desired_state, terminal = 'failed', True
            classification = 'rollback_failed' if job.status == AgentJob.STATUS_ROLLBACK_FAILED else job.status
            reason = f'job_{job.status}'
        elif job.status == AgentJob.STATUS_COMPLETED:
            version_matches = bool(target_version and installed_version and compare_versions(installed_version, target_version) == 0)
            endpoint_version_matches = bool(target_version and target.endpoint.agent_version and compare_versions(target.endpoint.agent_version, target_version) == 0)
            if job.exit_code not in (None, 0):
                desired_state, classification, reason, terminal = 'failed', 'failed', 'completed_with_nonzero_exit', True
            elif not job.result_received_at or not job.result_id or not receipt_present:
                desired_state, classification, reason = 'running', 'waiting_result_receipt', 'completed_without_final_receipt'
            elif job.exit_code is None:
                desired_state, classification, reason = 'running', 'waiting_result_evidence', 'completed_without_exit_code'
            elif not version_matches or not endpoint_version_matches:
                desired_state, classification, reason = 'running', 'waiting_version', 'target_version_not_confirmed'
            elif not health_confirmed:
                desired_state, classification, reason = 'running', 'waiting_health', 'health_not_confirmed'
            else:
                desired_state, classification, reason, terminal = 'succeeded', 'succeeded', 'complete_evidence_confirmed', True
        else:
            desired_state, classification, reason = 'running', 'running', f'job_{job.status}'

    retry_is_valid = retry_evidence_valid(
        target, job, receipt, receipt_conflicts=receipt_conflicts) if receipt else False
    if (target.campaign.release_snapshot.get('stable_desktop_profile')
            and job and job.status in FAILED_JOB_STATUSES and classification not in {
        'receipt_conflict', 'binding_invalid', 'rollback_failed', 'rolled_back',
    }):
        failure_class, failure_reason = classify_retry_evidence(
            job, valid_retry_receipt=retry_is_valid,
            receipt_conflict=receipt_conflict, binding_valid=binding_valid)
        if failure_class == 'permanent_failure':
            classification, reason = 'permanent_failure', failure_reason
            desired_state, terminal, hard_stop = 'failed', True, True
        elif failure_class == 'inconclusive':
            # A previously scheduled retry is not authorization to dispatch
            # after its receipt/result evidence becomes incomplete or stale.
            classification, reason = 'retry_evidence_invalid', failure_reason
            desired_state, terminal, hard_stop = 'running', False, True

    keep_target_open = bool(attempt and (
        attempt.outcome in {'retry_scheduled', 'retry_ready', 'awaiting_condition'}
        or attempt.outcome == 'inconclusive'
    ))
    if keep_target_open and not hard_stop and classification != 'already_current' and target.state not in TERMINAL_TARGET_STATES:
        classification = {
            'retry_scheduled': 'retry_waiting',
            'retry_ready': 'retry_ready',
            'awaiting_condition': 'waiting_condition',
            'inconclusive': 'awaiting_reconciliation',
        }.get(attempt.outcome, 'awaiting_reconciliation')
        desired_state, reason, terminal = 'running', attempt.reason_code or 'recoverable_failure_backoff', False

    if (not hard_stop and classification != 'succeeded' and target.state not in TERMINAL_TARGET_STATES
            and _external_current_confirmed(target, operational_status, now=now,
                                            active_job_exists=active_job_exists)):
        classification, reason, desired_state, terminal = 'already_current', 'healthy_version_installed_externally', 'already_current', True

    evidence_conflict = target.state in TERMINAL_TARGET_STATES and desired_state != target.state
    if target.state in TERMINAL_TARGET_STATES:
        terminal = True
        if evidence_conflict:
            classification, reason = 'terminal_evidence_conflict', 'terminal_target_conflicts_with_current_evidence'
        desired_state = target.state
    offline_post_update = bool(job and target.state not in TERMINAL_TARGET_STATES and not endpoint_online)
    return {
        'campaign_id': str(target.campaign_id), 'wave_id': str(target.wave_id) if target.wave_id else None,
        'target_id': str(target.pk), 'endpoint_id': str(target.endpoint_id),
        # The target keeps its first-job FK immutable; expose the latest
        # attempt's job for reconciliation evidence and operator diagnostics.
        'job_id': str(job.pk) if job else None,
        'current_state': target.state, 'job_status': job.status if job else None,
        'job_stage': job_stage(job) if job else None, 'classification': classification,
        'terminal': terminal, 'desired_state': desired_state,
        'target_version': target_version, 'installed_version': installed_version,
        'receipt_present': receipt_present, 'receipt_conflict_count': receipt_conflict_count,
        'health_confirmed': health_confirmed, 'health_source': health_source,
        'endpoint_online': endpoint_online, 'offline_post_update': offline_post_update,
        'is_stale': stale['is_stale'], 'stale_reason': stale['stale_reason'],
        'reason_code': reason, 'binding_valid': binding_valid, 'hard_stop': hard_stop,
        'retry_evidence_valid': retry_is_valid,
        'evidence_conflict': evidence_conflict,
    }


def _load_campaign_evaluations(campaign, *, now=None, lock=False, include_attempts=False):
    targets = campaign.targets.select_related('campaign__release', 'wave', 'endpoint', 'agent_job__agent_release')
    if lock:
        # PostgreSQL cannot lock nullable joined rows; Campaign is locked separately.
        targets = targets.select_for_update(of=('self',))
    targets = list(targets.order_by('endpoint_id', 'pk'))
    attempt_rows = []
    if campaign.release_snapshot.get('stable_desktop_profile'):
        attempt_rows = list(AgentRolloutAttempt.objects.filter(
            target_id__in=[target.pk for target in targets]
        ).select_related('job').order_by('target_id', 'ordinal'))
    attempts = {}
    for attempt in attempt_rows:
        attempts[attempt.target_id] = attempt
    job_ids = [attempt.job_id for attempt in attempts.values() if attempt.job_id]
    job_ids.extend(target.agent_job_id for target in targets if target.agent_job_id and target.agent_job_id not in job_ids)
    endpoint_ids = [target.endpoint_id for target in targets]
    receipts = defaultdict(list)
    for receipt in AgentJobResultReceipt.objects.filter(job_id__in=job_ids).order_by('received_at'):
        receipts[receipt.job_id].append(receipt)
    statuses = {status.endpoint_id: status for status in AgentOperationalStatus.objects.filter(endpoint_id__in=endpoint_ids)}
    active_job_endpoints = set()
    if campaign.release_snapshot.get('stable_desktop_profile'):
        active_job_endpoints = set(AgentJob.objects.filter(
            endpoint_id__in=endpoint_ids, job_type__in=('update_agent', 'repair_agent', 'uninstall_agent'),
            status__in=(AgentJob.STATUS_QUEUED, AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING),
        ).values_list('endpoint_id', flat=True))
    evaluations = []
    for target in targets:
        attempt = attempts.get(target.pk)
        job = attempt.job if attempt and attempt.job_id else target.agent_job
        job_receipts = receipts.get(job.pk, ()) if job else ()
        receipt = next((item for item in job_receipts if item.result_id == job.result_id), None) if job else None
        conflicts = sum(item.conflict_count for item in job_receipts)
        evaluations.append((target, evaluate_rollout_target(target, receipt=receipt, operational_status=statuses.get(target.endpoint_id),
                                                              receipt_conflicts=conflicts,
                                                              active_job_exists=target.endpoint_id in active_job_endpoints,
                                                              attempt=attempt, now=now)))
    return (evaluations, attempt_rows) if include_attempts else evaluations


def _rate(numerator, denominator):
    return round((numerator / denominator) * 100, 2) if denominator else 0.0


def _metrics(items, *, excluded=0):
    counts = Counter(item['desired_state'] for item in items)
    classes = Counter(item['classification'] for item in items)
    total = len(items) + excluded
    eligible = len(items)
    dispatched = sum(bool(item['job_id']) for item in items)
    terminal = sum(item['desired_state'] in TERMINAL_TARGET_STATES for item in items)
    failed = counts['failed']
    result = {
        'total': total, 'excluded': excluded, 'eligible_initial': eligible, 'dispatched': dispatched,
        'queued': counts['queued'], 'running': counts['running'], 'succeeded': counts['succeeded'],
        'already_current': counts['already_current'],
        'coverage_satisfied': counts['succeeded'] + counts['already_current'],
        'failed': failed, 'rolled_back': counts['rolled_back'], 'cancelled': counts['cancelled'],
        'terminal': terminal, 'in_flight': counts['queued'] + counts['running'],
        'waiting_health': classes['waiting_health'], 'stalled': sum(item['is_stale'] for item in items),
        'offline_post_update': sum(item['offline_post_update'] for item in items),
        'rollback_failed': classes['rollback_failed'], 'receipt_conflict': classes['receipt_conflict'],
        'binding_invalid': classes['binding_invalid'],
    }
    result.update({
        'success_rate': _rate(result['succeeded'], dispatched),
        # rollback_failed already contributes to the failed Target state.
        'failure_rate': _rate(failed + result['rolled_back'], dispatched),
        'completion_rate': _rate(terminal, eligible),
    })
    return result


def summarize_rollout_campaign(campaign, *, now=None):
    """Read-only campaign/wave metrics with bounded query count."""
    campaign = AgentRolloutCampaign.objects.select_related('release').get(pk=getattr(campaign, 'pk', campaign))
    pairs, attempt_rows = _load_campaign_evaluations(campaign, now=now, include_attempts=True)
    active = [evaluation for target, evaluation in pairs if target.eligibility_at_selection]
    excluded = sum(not target.eligibility_at_selection for target, _ in pairs)
    by_wave = defaultdict(list)
    for target, evaluation in pairs:
        if target.wave_id:
            by_wave[target.wave_id].append(evaluation)
    metrics = _metrics(active, excluded=excluded)
    attempt_counts = Counter(attempt.outcome for attempt in attempt_rows)
    metrics.update({
        'attempts_total': len(attempt_rows),
        'attempts_retry_scheduled': attempt_counts['retry_scheduled'],
        'attempts_waiting_condition': attempt_counts['awaiting_condition'],
        'attempts_inconclusive': attempt_counts['inconclusive'],
        'attempts_permanent_failure': attempt_counts['permanent_failure'],
        'attempts_exhausted': attempt_counts['exhausted'],
        'attempts_retry_ready': attempt_counts['retry_ready'],
        'attempts_retry_consumed': attempt_counts['retry_consumed'],
        'attempts_already_current': attempt_counts['already_current'],
    })
    return {
        'campaign_id': str(campaign.pk), 'metrics': metrics,
        'waves': {str(wave.pk): _metrics(by_wave.get(wave.pk, [])) for wave in campaign.waves.order_by('sequence')},
        'targets': [evaluation for _, evaluation in pairs],
    }


def reconcile_rollout_campaign(campaign, *, now=None):
    """Idempotently persist Target outcomes; never mutates jobs, endpoints, waves or campaigns."""
    now = now or timezone.now()
    with transaction.atomic():
        campaign = AgentRolloutCampaign.objects.select_for_update().select_related('release').get(pk=getattr(campaign, 'pk', campaign))
        pairs = _load_campaign_evaluations(campaign, now=now, lock=True)
        changed, transitions, issues = [], [], []
        for target, evaluation in pairs:
            attempt = None
            if campaign.release_snapshot.get('stable_desktop_profile'):
                attempt = AgentRolloutAttempt.objects.select_for_update(of=('self',)).filter(
                    target=target,
                ).order_by('-ordinal').first()
            open_attempt_outcomes = {'dispatched', 'inconclusive', 'retry_scheduled', 'retry_ready', 'awaiting_condition'}
            attempt_changed = False
            if attempt and attempt.outcome in open_attempt_outcomes:
                previous = (attempt.outcome, attempt.failure_class, attempt.reason_code, attempt.retry_after)
                if evaluation['hard_stop']:
                    if evaluation['classification'] == 'binding_invalid':
                        attempt.outcome, attempt.failure_class, attempt.reason_code = (
                            'permanent_failure', 'integrity_conflict', 'rollout_job_binding_invalid')
                    elif evaluation['classification'] == 'receipt_conflict':
                        attempt.outcome, attempt.failure_class, attempt.reason_code = (
                            'inconclusive', 'integrity_conflict', 'result_receipt_conflict')
                    elif evaluation['classification'] == 'rolled_back':
                        attempt.outcome, attempt.failure_class, attempt.reason_code = (
                            'rolled_back', 'operator_intervention_required', 'rollback_detected')
                    elif evaluation['classification'] == 'rollback_failed':
                        attempt.outcome, attempt.failure_class, attempt.reason_code = (
                            'permanent_failure', 'operator_intervention_required', 'rollback_failed')
                    elif evaluation['classification'] == 'permanent_failure':
                        attempt.outcome, attempt.failure_class, attempt.reason_code = (
                            'permanent_failure', 'permanent_failure', evaluation['reason_code'])
                    elif evaluation['classification'] == 'retry_evidence_invalid':
                        attempt.outcome, attempt.failure_class, attempt.reason_code = (
                            'inconclusive', 'evidence_changed', evaluation['reason_code'])
                    attempt.retry_after = None
                elif evaluation['classification'] == 'already_current':
                    attempt.outcome, attempt.failure_class, attempt.reason_code = (
                        'already_current', 'satisfied_externally', 'healthy_version_installed_externally')
                    attempt.retry_after = None
                    evaluation['attempt_resolution'] = 'external_install_not_attributed_to_campaign'
                elif evaluation['desired_state'] == 'succeeded':
                    attempt.outcome, attempt.failure_class, attempt.reason_code = 'succeeded', '', 'healthy_install_confirmed'
                    attempt.retry_after = None
                elif evaluation['desired_state'] == 'rolled_back':
                    attempt.outcome, attempt.failure_class, attempt.reason_code = (
                        'rolled_back', 'operator_intervention_required', 'rollback_detected')
                    attempt.retry_after = None
                elif evaluation['desired_state'] == 'failed' and attempt.job:
                    failure_class, reason_code = classify_retry_evidence(
                        attempt.job, valid_retry_receipt=evaluation['retry_evidence_valid'],
                        receipt_conflict=evaluation['receipt_conflict_count'] > 0,
                        binding_valid=evaluation['binding_valid'])
                    attempt.failure_class, attempt.reason_code = failure_class, reason_code
                    if failure_class == 'retryable':
                        if attempt.ordinal < 4:
                            if attempt.outcome not in {'retry_scheduled', 'retry_ready'}:
                                attempt.outcome = 'retry_scheduled'
                                attempt.retry_after = now + retry_delay(attempt.ordinal + 1)
                        else:
                            attempt.outcome, attempt.reason_code = 'exhausted', 'retry_attempts_exhausted'
                            attempt.retry_after = None
                    elif failure_class == 'awaiting_condition':
                        if attempt.ordinal >= 4:
                            attempt.outcome, attempt.failure_class, attempt.reason_code = (
                                'exhausted', 'retry_limit', 'retry_attempts_exhausted')
                            attempt.retry_after = None
                        else:
                            attempt.outcome = 'awaiting_condition'
                            attempt.retry_after = None
                    elif failure_class in {'inconclusive'}:
                        attempt.outcome = 'inconclusive'
                        attempt.retry_after = None
                        evaluation['desired_state'], evaluation['terminal'] = 'running', False
                    else:
                        attempt.outcome = 'permanent_failure'
                        attempt.retry_after = None
                elif attempt.outcome in {'retry_scheduled', 'retry_ready', 'awaiting_condition'}:
                    # Never preserve a retry state if its supporting evidence has
                    # disappeared or no longer classifies as retryable.
                    if attempt.outcome in {'retry_scheduled', 'retry_ready'}:
                        valid_still = bool(attempt.job and evaluation['retry_evidence_valid']
                                           and classify_retry_evidence(attempt.job,
                                               valid_retry_receipt=True,
                                               receipt_conflict=False,
                                               binding_valid=evaluation['binding_valid'])[0] == 'retryable')
                        if not valid_still:
                            attempt.outcome, attempt.failure_class, attempt.reason_code = (
                                'inconclusive', 'evidence_changed', 'retry_evidence_no_longer_valid')
                            attempt.retry_after = None
                            evaluation['desired_state'], evaluation['terminal'] = 'running', False
                    elif evaluation['classification'] != 'waiting_condition':
                        attempt.outcome, attempt.failure_class, attempt.reason_code = (
                            'inconclusive', 'condition_changed', 'condition_evidence_changed')
                        attempt.retry_after = None
                        evaluation['desired_state'], evaluation['terminal'] = 'running', False

                current = (attempt.outcome, attempt.failure_class, attempt.reason_code, attempt.retry_after)
                attempt_changed = current != previous
                if attempt_changed:
                    attempt.reconciled_at = now
                    attempt.evidence = {
                        'job_status': attempt.job.status if attempt.job else '',
                        'job_error_code': attempt.job.error_code if attempt.job else '',
                        'result_received': bool(attempt.job and attempt.job.result_received_at),
                        'receipt_present': bool(evaluation['receipt_present']),
                        'receipt_conflicts': evaluation['receipt_conflict_count'],
                        'retry_evidence_valid': evaluation['retry_evidence_valid'],
                        'binding_valid': evaluation['binding_valid'],
                        'version_confirmed': bool(evaluation['desired_state'] in {'succeeded', 'already_current'}),
                        'health_confirmed': bool(evaluation['health_confirmed']),
                        'installation_attributed_to_campaign': evaluation['desired_state'] == 'succeeded',
                    }
                    attempt.save(update_fields=['outcome', 'failure_class', 'reason_code', 'retry_after', 'reconciled_at', 'evidence'])
                    AuditEvent.objects.create(event_type='rollout.attempt_reconciled', title='Stable rollout attempt reconciled',
                        actor_type=AuditEvent.ACTOR_SCHEDULER, actor_name='RolloutReconciler',
                        metadata={'campaign_id': str(campaign.pk), 'target_id': str(target.pk),
                                  'attempt_id': str(attempt.pk), 'ordinal': attempt.ordinal,
                                  'outcome': attempt.outcome, 'failure_class': attempt.failure_class,
                                  'reason_code': attempt.reason_code,
                                  'retry_after': attempt.retry_after.isoformat() if attempt.retry_after else None,
                                  'resolution': evaluation.get('attempt_resolution', '')})
                if attempt.outcome in {'retry_scheduled', 'retry_ready', 'awaiting_condition', 'inconclusive'}:
                    if evaluation['classification'] not in {'receipt_conflict', 'binding_invalid'}:
                        evaluation['classification'] = {
                            'retry_scheduled': 'retry_waiting', 'retry_ready': 'retry_ready',
                            'awaiting_condition': 'waiting_condition', 'inconclusive': 'awaiting_reconciliation',
                        }[attempt.outcome]
                        evaluation['reason_code'] = attempt.reason_code or 'recoverable_failure_backoff'
                    evaluation['desired_state'], evaluation['terminal'] = 'running', False
            if evaluation['evidence_conflict'] or evaluation['classification'] == 'binding_invalid':
                issues.append({'target_id': str(target.pk), 'classification': evaluation['classification'], 'job_id': evaluation['job_id']})
            if attempt and (
                attempt.outcome in {'retry_scheduled', 'retry_ready', 'awaiting_condition'}
                or attempt.outcome == 'inconclusive' and attempt.job and
                (attempt.job.status in {AgentJob.STATUS_TIMED_OUT, AgentJob.STATUS_EXPIRED, AgentJob.STATUS_INTERRUPTED}
                 or not attempt.job.result_received_at)
            ) and evaluation['desired_state'] == 'running':
                evaluation['terminal'] = False
            # Invalid bindings are a hard stop, not a state transition. Keep
            # the last persisted target state intact for operator review.
            if (evaluation['classification'] == 'binding_invalid'
                    or target.state in TERMINAL_TARGET_STATES
                    or target.state == evaluation['desired_state']):
                continue
            target.state = evaluation['desired_state']
            target.completed_at = now if target.state in TERMINAL_TARGET_STATES else None
            target.updated_at = now
            changed.append(target)
            transitions.append({'target_id': str(target.pk), 'job_id': evaluation['job_id'],
                                'from': evaluation['current_state'], 'to': target.state,
                                'classification': evaluation['classification']})
        if changed:
            AgentRolloutTarget.objects.bulk_update(changed, ['state', 'completed_at', 'updated_at'])
            AuditEvent.objects.create(event_type='rollout.reconciled', title='Rollout targets reconciled',
                actor_type=AuditEvent.ACTOR_SCHEDULER, actor_name='RolloutReconciler',
                metadata={'campaign_id': str(campaign.pk), 'transition_count': len(transitions), 'transitions': transitions})
        if issues:
            fingerprint = hashlib.sha256(json.dumps(issues, sort_keys=True).encode()).hexdigest()
            known = {event.metadata.get('fingerprint') for event in AuditEvent.objects.filter(
                event_type='rollout.reconcile_integrity', metadata__campaign_id=str(campaign.pk))}
            if fingerprint not in known:
                AuditEvent.objects.create(event_type='rollout.reconcile_integrity', title='Rollout evidence integrity issue',
                    severity=AuditEvent.SEVERITY_WARNING, actor_type=AuditEvent.ACTOR_SCHEDULER,
                    actor_name='RolloutReconciler', metadata={'campaign_id': str(campaign.pk), 'fingerprint': fingerprint, 'issues': issues})
        summary = summarize_rollout_campaign(campaign, now=now)
        summary['transition_count'] = len(transitions)
        summary['transitions'] = transitions
        return summary
