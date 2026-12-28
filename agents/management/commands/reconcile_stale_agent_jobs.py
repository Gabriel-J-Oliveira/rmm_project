"""Reconcile stale sent/running jobs without creating or redispatching work."""

import json
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from agents.models import AgentJob
from agents.stale_job_reconciliation import (
    apply_stale_sent_job_timeout,
    evaluate_stale_sent_job_timeout,
)


DEFAULT_LIMIT = 100
MAX_LIMIT = 1000
RUNNING_STALE_AFTER = timedelta(minutes=15)
SENT_STALE_AFTER = timedelta(minutes=5)


def stale_job_candidate_ids(*, now, limit):
    """Select a bounded candidate set; the shared evaluator remains authoritative."""
    sent_cutoff = now - SENT_STALE_AFTER
    running_cutoff = now - RUNNING_STALE_AFTER
    candidates = AgentJob.objects.filter(
        Q(
            status=AgentJob.STATUS_SENT,
        ) & (
            Q(expires_at__lte=now)
            | Q(dispatched_at__lte=sent_cutoff)
            | Q(dispatched_at__isnull=True, updated_at__lte=sent_cutoff)
        )
        | Q(
            status=AgentJob.STATUS_RUNNING,
        ) & (
            Q(expires_at__lte=now)
            | Q(result_received_at__lte=running_cutoff)
            | Q(result_received_at__isnull=True, updated_at__lte=running_cutoff)
            # The authoritative evaluator applies each job's own timeout.
            # This broader candidate bound also finds jobs whose explicit
            # timeout is shorter than the no-update threshold and whose
            # expires_at was not populated by an older producer.
            | Q(started_at__lte=now - SENT_STALE_AFTER)
            | Q(started_at__isnull=True, dispatched_at__lte=now - SENT_STALE_AFTER)
        )
    )
    return list(candidates.order_by('updated_at', 'pk').values_list('pk', flat=True)[:limit])


class Command(BaseCommand):
    help = 'Audit and time out stale sent/running jobs; never creates or redispatches jobs.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=DEFAULT_LIMIT)
        parser.add_argument('--dry-run', action='store_true', help='Report eligible jobs without changing them.')

    def handle(self, *args, **options):
        limit = options['limit']
        if limit < 1 or limit > MAX_LIMIT:
            raise CommandError(f'limit_must_be_between_1_and_{MAX_LIMIT}')

        now = timezone.now()
        job_ids = stale_job_candidate_ids(now=now, limit=limit)
        eligible = blocked = 0
        applied_ids = []
        for job_id in job_ids:
            try:
                if options['dry_run']:
                    decision = evaluate_stale_sent_job_timeout(AgentJob.objects.get(pk=job_id), now=now)
                else:
                    decision = apply_stale_sent_job_timeout(
                        job_id,
                        reason='Periodic stale job reconciliation; no valid terminal result was available.',
                        now=now,
                    )
            except AgentJob.DoesNotExist:
                # A concurrent terminal transition or deletion makes this row
                # irrelevant; do not retry or recreate it.
                blocked += 1
                continue
            if decision.get('eligible_for_timeout'):
                eligible += 1
            elif decision.get('applied'):
                applied_ids.append(str(job_id))
            else:
                blocked += 1
        transitioned = len(applied_ids)
        self.stdout.write(json.dumps({
            'mode': 'dry_run' if options['dry_run'] else 'apply',
            'examined': len(job_ids),
            'eligible_for_timeout': eligible,
            'timed_out': transitioned,
            'blocked_or_changed_concurrently': blocked,
            'job_ids_timed_out': applied_ids,
            'limit': limit,
            'redispatches_created': 0,
        }, sort_keys=True))
