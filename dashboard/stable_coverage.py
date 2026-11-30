"""Read-only projection of persisted Stable coverage, never a fleet scan."""
from collections import Counter
from datetime import timedelta
from uuid import UUID

from django.db import connection
from django.db.models import Max, Q, Subquery, OuterRef

from agents.models import (
    AgentJob, AgentMachine, AgentRelease, AgentRolloutAttempt, AgentRolloutCampaign,
    AgentRolloutCoverageRound, AgentRolloutTarget,
)
from agents.stable_coverage import latest_stable_release_id
from agents.versioning import sort_releases_by_version


CATEGORIES = (
    'updated', 'already_current', 'running', 'awaiting_dispatch', 'offline_before',
    'offline_after', 'retry', 'condition', 'reconciliation', 'failed', 'rollback',
    'cancelled', 'excluded',
)
HEARTBEATS = ('online', 'offline', 'stale', 'unknown')
POSITION = {category: position for position, category in enumerate(CATEGORIES)}
SATISFIED = {'updated', 'already_current'}


def stable_campaigns():
    return AgentRolloutCampaign.objects.filter(release_snapshot__stable_desktop_profile=True)


def release_catalog():
    campaigns = stable_campaigns().order_by().values('release_id')
    return AgentRelease.objects.filter(
        Q(channel=AgentRelease.CHANNEL_STABLE,
          status__in=[AgentRelease.STATUS_PUBLISHED, AgentRelease.STATUS_PAUSED,
                      AgentRelease.STATUS_SUPERSEDED, AgentRelease.STATUS_REVOKED])
        | Q(pk__in=campaigns),
    ).only('id', 'version', 'status', 'rollout_paused', 'revoked').order_by('-released_at', '-created_at', 'pk')


def release_options():
    current = latest_stable_release_id()
    rows = sort_releases_by_version(release_catalog())
    return current, [{
        'id': row.pk, 'version': row.version, 'status': row.status,
        'paused': row.rollout_paused, 'revoked': row.revoked, 'current': row.pk == current,
    } for row in rows]


def release_campaigns(release):
    return stable_campaigns().filter(release_id=release)


def coverage_rounds(release):
    return AgentRolloutCoverageRound.objects.filter(campaign__in=release_campaigns(release))


def latest_observations(campaign_ids):
    """Rank JSON entries in the database; return only the latest per endpoint."""
    if not campaign_ids:
        return {}
    table = connection.ops.quote_name(AgentRolloutCoverageRound._meta.db_table)
    if connection.vendor == 'postgresql':
        fields = [f"entry.value ->> '{key}'" for key in ('endpoint_id', 'outcome', 'reason', 'version')]
        expansion = 'jsonb_array_elements(r.target_snapshot) AS entry(value)'
        ids = campaign_ids
    else:
        fields = [f"json_extract(entry.value, '$.{key}')" for key in ('endpoint_id', 'outcome', 'reason', 'version')]
        expansion = 'json_each(r.target_snapshot) AS entry'
        ids = [pk.hex for pk in campaign_ids]
    endpoint, outcome, reason, version = fields
    placeholders = ', '.join(['%s'] * len(ids))
    with connection.cursor() as cursor:
        cursor.execute(f"""
            SELECT endpoint_id, outcome, reason, version, campaign_id, execution_campaign_id
            FROM (
                SELECT {endpoint} AS endpoint_id, {outcome} AS outcome, {reason} AS reason,
                       {version} AS version, r.campaign_id, r.execution_campaign_id,
                       ROW_NUMBER() OVER (
                           PARTITION BY {endpoint}
                           ORDER BY r.evaluated_at DESC, r.sequence DESC, r.id DESC
                       ) AS position
                FROM {table} r CROSS JOIN {expansion}
                WHERE r.campaign_id IN ({placeholders}) AND {endpoint} IS NOT NULL
            ) ranked
            WHERE position = 1
        """, ids)
        result = {}
        for endpoint_id, outcome, reason, version, campaign_id, execution_campaign_id in cursor:
            try:
                pk = UUID(endpoint_id)
            except (ValueError, TypeError, AttributeError):
                continue
            result[pk] = (outcome, reason, version, UUID(str(campaign_id)),
                          UUID(str(execution_campaign_id)) if execution_campaign_id else None)
        return result


def heartbeat(endpoint, now, freshness):
    if not endpoint or not endpoint['is_active']:
        return 'unknown'
    if endpoint['status'] == AgentMachine.STATUS_OFFLINE:
        return 'offline'
    seen = endpoint['last_seen_at']
    if not seen:
        return 'unknown'
    if not timedelta(0) <= now - seen <= timedelta(seconds=freshness):
        return 'stale'
    return 'online' if endpoint['status'] == AgentMachine.STATUS_ONLINE else 'unknown'


def target_category(target, attempt, availability):
    state = target['state']
    outcome = attempt['outcome'] if attempt else ''
    attempt_reason = attempt['reason_code'] if attempt else ''
    job_status = attempt['job__status'] if attempt else target['agent_job__status']
    delivered = (attempt['job__dispatched_at'] if attempt else target['agent_job__dispatched_at'])
    terminal = {
        'succeeded': 'updated', 'already_current': 'already_current', 'rolled_back': 'rollback',
        'failed': 'failed', 'cancelled': 'cancelled',
    }
    if state in terminal:
        return terminal[state], attempt_reason or f'target_{state}'
    if outcome == 'permanent_failure' or outcome == 'exhausted':
        return 'failed', attempt_reason
    if outcome == 'rolled_back' or job_status == AgentJob.STATUS_ROLLED_BACK:
        return 'rollback', attempt_reason or 'job_rolled_back'
    if outcome in {'retry_scheduled', 'retry_ready', 'awaiting_condition', 'inconclusive'}:
        return ({
            'retry_scheduled': 'retry', 'retry_ready': 'retry', 'awaiting_condition': 'condition',
            'inconclusive': 'reconciliation',
        }[outcome], attempt_reason or outcome)
    if job_status in {AgentJob.STATUS_FAILED, AgentJob.STATUS_COMPLETED,
                      AgentJob.STATUS_INTERRUPTED, AgentJob.STATUS_TIMED_OUT,
                      AgentJob.STATUS_EXPIRED, AgentJob.STATUS_CANCELLED, AgentJob.STATUS_ROLLBACK_FAILED}:
        return 'reconciliation', f'job_{job_status}'
    if availability in {'offline', 'stale'}:
        return ('offline_after' if delivered or job_status in {AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING}
                else 'offline_before'), f'endpoint_{availability}'
    if delivered or job_status in {AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING}:
        return 'running', f'job_{job_status}' if job_status else 'job_dispatched'
    return 'awaiting_dispatch', f'job_{job_status}' if job_status else target['reason_code']


def coverage_projection(release, now):
    campaigns = list(release_campaigns(release).order_by('created_at', 'pk').values(
        'id', 'state', 'preview_generated_at', 'freshness_seconds', 'source_coverage_round',
        'current_wave_id', 'updated_at', 'total_candidates', 'eligible_count',
    ))
    originals = [row for row in campaigns if row['source_coverage_round'] is None]
    original = originals[0] if originals else None
    active = next((row for row in campaigns if row['state'] not in {'completed', 'aborted'}), None)
    latest_round = coverage_rounds(release).aggregate(latest=Max('evaluated_at'))['latest'] if campaigns else None
    last_evaluated = max([row['preview_generated_at'] for row in campaigns]
                         + ([latest_round] if latest_round else []), default=None)
    if not campaigns:
        return [], original, active, last_evaluated

    freshness_by_campaign = {row['id']: row['freshness_seconds'] for row in campaigns}
    observations = latest_observations(freshness_by_campaign.keys())
    targets = {}
    for target in AgentRolloutTarget.objects.filter(campaign__in=release_campaigns(release)).order_by(
        'endpoint_id', '-eligibility_at_selection', '-selected_at', 'pk',
    ).values('id', 'endpoint_id', 'campaign_id', 'endpoint_hostname_snapshot', 'current_version_snapshot',
             'state', 'eligibility_at_selection', 'reason_code', 'agent_job_id',
             'agent_job__status', 'agent_job__dispatched_at').iterator(chunk_size=1000):
        targets.setdefault(target['endpoint_id'], target)

    attempts = AgentRolloutAttempt.objects.filter(target__campaign__in=release_campaigns(release))
    latest = attempts.filter(target_id=OuterRef('target_id')).order_by('-ordinal').values('pk')[:1]
    latest_attempts = {row['target_id']: row for row in attempts.filter(pk=Subquery(latest)).values(
        'target_id', 'ordinal', 'outcome', 'reason_code', 'retry_after', 'job_id',
        'job__status', 'job__dispatched_at',
    )}

    scope = targets.keys() | observations.keys()
    endpoints = {}
    endpoint_ids = sorted(scope)
    for offset in range(0, len(endpoint_ids), 500):
        existing = AgentMachine.objects.filter(pk__in=endpoint_ids[offset:offset + 500]).values(
            'id', 'hostname', 'agent_version', 'status', 'last_seen_at', 'is_active',
        )
        endpoints.update((row['id'], row) for row in existing)
    rows = []
    for pk in scope:
        target, observation, endpoint = targets.get(pk), observations.get(pk), endpoints.get(pk)
        approved = target and target['eligibility_at_selection']
        campaign_id = target['campaign_id'] if target and (approved or not observation) else (
            (observation[4] or observation[3]) if observation else None)
        available = heartbeat(endpoint, now, freshness_by_campaign[campaign_id])
        attempt = None
        if approved:
            attempt = latest_attempts.get(target['id'])
            category, reason = target_category(target, attempt, available)
        elif observation and observation[0] == 'already_current':
            category, reason = 'already_current', observation[1]
        elif observation and observation[0] == 'included':
            category, reason = 'awaiting_dispatch', observation[1]
        elif observation:
            category, reason = 'excluded', observation[1]
        else:
            category, reason = 'excluded', target['reason_code']
        rows.append({
            'id': pk, 'target_id': target['id'] if approved else None, 'campaign_id': campaign_id,
            'hostname': (endpoint or {}).get('hostname') or (target or {}).get('endpoint_hostname_snapshot') or str(pk),
            'observed_version': observation[2] if observation and not approved else target['current_version_snapshot'],
            'current_version': (endpoint or {}).get('agent_version') or '', 'category': category,
            'reason': reason or '', 'heartbeat': available, 'last_seen_at': (endpoint or {}).get('last_seen_at'),
            'attempt_number': attempt['ordinal'] if attempt else None,
            'retry_after': attempt['retry_after'] if attempt and attempt['outcome'] == 'retry_scheduled' else None,
        })
    rows.sort(key=lambda row: (row['category'] in SATISFIED, POSITION[row['category']],
                               row['hostname'].casefold(), row['id']))
    return rows, original, active, last_evaluated


def summarize(rows):
    counts = Counter(row['category'] for row in rows)
    eligible = len(rows) - counts['excluded']
    covered = sum(counts[key] for key in SATISFIED)
    return {
        'observed': len(rows), 'eligible': eligible, 'covered': covered,
        'percentage': round(covered * 100 / eligible, 2) if eligible else None,
        'counts': {key: counts[key] for key in CATEGORIES},
    }


def attempt_history(target):
    fields = (
        'ordinal', 'job_id', 'job__status', 'job__started_at', 'job__dispatched_at',
        'dispatched_at', 'outcome', 'failure_class', 'reason_code', 'retry_after',
        'reconciled_at', 'evidence',
    )
    evidence_keys = (
        'result_received', 'receipt_present', 'receipt_conflicts', 'retry_evidence_valid',
        'binding_valid', 'version_confirmed', 'health_confirmed', 'installation_attributed_to_campaign',
    )
    rows = []
    for attempt in target.attempts.order_by('ordinal').values(*fields)[:4]:
        evidence = attempt.pop('evidence')
        attempt['evidence'] = {key: evidence[key] for key in evidence_keys
                               if isinstance(evidence, dict) and type(evidence.get(key)) in {bool, int}}
        if attempt['outcome'] != 'retry_scheduled':
            attempt['retry_after'] = None
        rows.append(attempt)
    return rows
