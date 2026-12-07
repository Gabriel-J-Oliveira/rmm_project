"""Explicit transactional execution of an approved, already-running wave."""
from datetime import timedelta

from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from .fleet_policy import PolicyContractError
from .lifecycle_jobs import lock_lifecycle_endpoints
from .models import AgentJob, AgentRelease, AgentReleaseSigningKey, AgentRolloutAttempt, AgentRolloutCampaign, AgentRolloutTarget, AuditEvent
from .rollout_planning import build_rollout_dispatch_plan, rollout_orchestration_enabled
from .services import AgentUpdateDecision, build_update_agent_job_payload


def dispatch_rollout_campaign(campaign, *, now):
    if timezone.is_naive(now):
        raise ValueError('Dispatch requires an aware timestamp')
    if not rollout_orchestration_enabled():
        raise PolicyContractError('rollout_orchestrator_disabled', status=409)
    with transaction.atomic():
        campaign = AgentRolloutCampaign.objects.select_for_update().get(pk=getattr(campaign, 'pk', campaign))
        if campaign.state != 'running':
            raise PolicyContractError('campaign_not_running', status=409)
        wave = campaign.waves.select_for_update().filter(pk=campaign.current_wave_id, state='running').first()
        if wave is None:
            raise PolicyContractError('wave_not_running', status=409)
        list(AgentRolloutTarget.objects.select_for_update().filter(campaign=campaign, wave=wave).order_by('pk'))
        # A key-share lock is taken by FK checks when a manual update job is
        # inserted. NO KEY UPDATE still serializes release-policy changes, but
        # remains compatible with that FK lock while the endpoint lock is
        # contended by the manual writer.
        AgentRelease.objects.select_for_update(no_key=True).get(pk=campaign.release_id)
        stable_profile = bool(campaign.release_snapshot.get('stable_desktop_profile'))
        if stable_profile:
            from .stable_coverage import latest_stable_release_id
            if latest_stable_release_id() != campaign.release_id:
                raise PolicyContractError('stable_release_superseded', status=409)
        list(AgentReleaseSigningKey.objects.select_for_update().filter(key_id=campaign.release.signature_key_id))
        if stable_profile:
            locked_attempts = list(AgentRolloutAttempt.objects.select_for_update(of=('self',)).filter(
                target__campaign=campaign, target__wave=wave).order_by('target_id', 'ordinal'))
            # Serialize final-result/receipt reconciliation against the exact
            # jobs authorizing a retry. Result ingestion locks AgentJob before
            # AgentMachine, so acquire those jobs before endpoint locks too.
            retry_job_ids = {attempt.job_id for attempt in locked_attempts if attempt.job_id}
            list(AgentJob.objects.select_for_update().filter(pk__in=retry_job_ids).order_by('pk'))
        # Lock all approved endpoints after retry jobs, matching result ingestion's
        # Job -> Endpoint order while still freezing occupancy before planning.
        lock_lifecycle_endpoints(campaign.targets.filter(eligibility_at_selection=True).values('endpoint_id'))
        plan = build_rollout_dispatch_plan(campaign, now=now, wave_id=wave.pk)
        selected = plan['selected_for_dispatch']
        targets = {str(t.pk): t for t in campaign.targets.filter(pk__in=selected).select_related('endpoint')}
        release = AgentRelease.objects.get(pk=campaign.release_id)
        jobs, changed = [], []
        previous_attempts = {}
        if stable_profile:
            for attempt in AgentRolloutAttempt.objects.filter(target_id__in=selected).order_by('ordinal'):
                previous_attempts[attempt.target_id] = attempt
        for target_id in selected:
            target = targets[target_id]
            decision = AgentUpdateDecision(True, 'eligible_for_dispatch', target.endpoint, release=release,
                current_version=target.endpoint.agent_version, target_version=release.version,
                selected_release_id=str(release.pk), channel=release.channel, rollout_bucket=target.rollout_bucket)
            payload = build_update_agent_job_payload(target.endpoint, decision, force=False, source='rollout_campaign')
            payload['rollout_metadata'] = {'campaign_id': str(campaign.pk), 'wave_id': str(wave.pk),
                'wave_sequence': wave.sequence, 'target_id': target_id, 'cohort_hash': campaign.cohort_hash,
                'cohort_schema': campaign.cohort_schema}
            job = AgentJob(endpoint=target.endpoint, agent_release=release, job_type='update_agent',
                created_by='rollout_orchestrator', payload=payload, correlation_id=target_id, attempt=1,
                timeout_seconds=900, expires_at=now + timedelta(minutes=30))
            jobs.append(job)
            retrying = bool(previous_attempts.get(target.pk)
                            and previous_attempts[target.pk].outcome == 'retry_ready')
            if not retrying:
                target.agent_job = job
                target.state = 'queued'
                target.started_at = now
                target.updated_at = now
                changed.append(target)
        AgentJob.objects.bulk_create(jobs)
        AgentRolloutTarget.objects.bulk_update(changed, ['agent_job', 'state', 'started_at', 'updated_at'])
        if stable_profile:
            prior_counts = {target_id: count for target_id, count in AgentRolloutAttempt.objects.filter(
                target_id__in=selected,
                target__campaign__release_id=campaign.release_id,
            ).values_list('target_id').annotate(count=Count('pk'))}
            if any(prior_counts.get(targets[target_id].pk, 0) >= 4 for target_id in selected):
                raise PolicyContractError('rollout_attempts_exhausted', status=409)
            for target_id in selected:
                previous = previous_attempts.get(targets[target_id].pk)
                if previous and previous.outcome == 'retry_ready':
                    previous.outcome = 'retry_consumed'
                    previous.reason_code = 'retry_dispatched'
                    previous.save(update_fields=['outcome', 'reason_code'])
            AgentRolloutAttempt.objects.bulk_create([
                AgentRolloutAttempt(target=targets[target_id], ordinal=prior_counts.get(targets[target_id].pk, 0) + 1,
                                    job=job, outcome='dispatched', dispatched_at=now)
                for target_id, job in zip(selected, jobs)
            ])
        if jobs:
            AuditEvent.objects.create(event_type='rollout.dispatch_created', title='Rollout dispatch created',
                actor_type=AuditEvent.ACTOR_SCHEDULER, actor_name='RolloutOrchestrator',
                metadata={'campaign_id': str(campaign.pk), 'wave_id': str(wave.pk), 'wave_sequence': wave.sequence,
                    'count': len(jobs), 'target_ids': selected, 'job_ids': [str(j.pk) for j in jobs],
                    'release_id': str(release.pk), 'cohort_hash': campaign.cohort_hash})
        return {'campaign_id': str(campaign.pk), 'wave_id': str(wave.pk), 'created_count': len(jobs),
                'job_ids': [str(j.pk) for j in jobs], 'target_ids': selected, 'plan': plan}
