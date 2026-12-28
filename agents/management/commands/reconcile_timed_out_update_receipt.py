"""Reconcile one timed-out agent update from its authenticated stored receipt."""

import json

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from agents.models import AgentJob, AgentJobResultReceipt, AuditEvent
from agents.job_progress import sanitize_job_value
from agents.versioning import compare_versions
from agents.views import (
    _is_late_timed_out_update_completion,
    _parse_agent_datetime,
    _payload_result,
    _sanitize_agent_payload,
    _sanitize_agent_text,
)


def reconcile_stored_update_receipt(*, job_id, result_id, actor, reason):
    if not actor or not actor.strip():
        raise CommandError('actor_required')
    if not reason or not reason.strip():
        raise CommandError('reason_required')
    safe_reason = sanitize_job_value(reason.strip(), max_string=500)

    with transaction.atomic():
        job = AgentJob.objects.select_for_update().select_related('endpoint').filter(pk=job_id).first()
        if job is None or job.job_type != AgentJob.TYPE_UPDATE_AGENT:
            raise CommandError('update_job_not_found')
        if job.status == AgentJob.STATUS_COMPLETED and job.result_id == result_id:
            return {'status': 'already_reconciled', 'job_id': str(job.pk), 'result_id': result_id}
        if job.status != AgentJob.STATUS_TIMED_OUT:
            raise CommandError('job_not_timed_out')

        receipt = AgentJobResultReceipt.objects.select_for_update().filter(result_id=result_id).first()
        if receipt is None or receipt.job_id != job.pk or receipt.endpoint_id != job.endpoint_id:
            raise CommandError('authenticated_receipt_not_found_for_job')
        if receipt.conflict_count or receipt.last_conflict_at:
            raise CommandError('receipt_conflict_blocks_reconciliation')
        if AgentJobResultReceipt.objects.filter(job=job, conflict_count__gt=0).exists():
            raise CommandError('job_has_conflicted_receipts')

        payload = receipt.first_payload if isinstance(receipt.first_payload, dict) else {}
        if not _is_late_timed_out_update_completion(job, 'completed', payload, result_id):
            raise CommandError('stored_receipt_lacks_verified_update_completion')

        result = _payload_result(payload)
        target_version = str(result.get('target_version') or result.get('targetVersion') or '').strip()
        installed_version = str(result.get('installed_version') or result.get('installedVersion') or '').strip()
        current_version = str(job.endpoint.agent_version or '').strip()
        if not current_version or compare_versions(current_version, installed_version) != 0:
            raise CommandError('endpoint_version_does_not_match_receipt')

        previous_status = job.status
        previous_error_code = job.error_code or ''
        previous_finished_at = job.finished_at
        clean_payload = _sanitize_agent_payload(payload)
        clean_result = clean_payload.get('result') if isinstance(clean_payload, dict) else {}
        if not isinstance(clean_result, dict):
            raise CommandError('stored_result_invalid')

        job.status = AgentJob.STATUS_COMPLETED
        job.error_code = ''
        job.error_message = _sanitize_agent_text(payload.get('error_message'))
        job.stdout = _sanitize_agent_text(payload.get('stdout'))
        job.stderr = _sanitize_agent_text(payload.get('stderr'))
        job.result = clean_result
        job.result_id = result_id
        job.exit_code = payload.get('exit_code')
        job.duration_seconds = payload.get('duration_seconds')
        job.started_at = _parse_agent_datetime(payload.get('started_at'), job.started_at)
        job.finished_at = _parse_agent_datetime(payload.get('finished_at'), timezone.now())
        job.result_received_at = timezone.now()
        job.save(update_fields=[
            'status', 'error_code', 'error_message', 'stdout', 'stderr', 'result', 'result_id',
            'exit_code', 'duration_seconds', 'started_at', 'finished_at', 'result_received_at', 'updated_at',
        ])

        AuditEvent.objects.create(
            event_type='update.reconciled',
            title='Update reconciliado por recibo autenticado',
            description=safe_reason,
            severity=AuditEvent.SEVERITY_SUCCESS,
            actor_type=AuditEvent.ACTOR_USER,
            actor_name=actor.strip(),
            endpoint=job.endpoint,
            metadata={
                'job_id': str(job.pk),
                'result_id': result_id,
                'previous_status': previous_status,
                'previous_error_code': previous_error_code,
                'previous_finished_at': previous_finished_at.isoformat() if previous_finished_at else None,
                'reconciliation_source': 'authenticated_stored_receipt',
                'target_version': target_version,
                'installed_version': installed_version,
                'endpoint_version': current_version,
                'health_check_confirmed': True,
                'redispatch_created': False,
                'reason': safe_reason,
            },
        )
        return {'status': 'reconciled', 'job_id': str(job.pk), 'result_id': result_id}


class Command(BaseCommand):
    help = 'Reconcile one timed-out update_agent job from its authenticated, conflict-free stored receipt.'

    def add_arguments(self, parser):
        parser.add_argument('--job-id', required=True)
        parser.add_argument('--result-id', required=True)
        parser.add_argument('--actor', required=True)
        parser.add_argument('--reason', required=True)

    def handle(self, *args, **options):
        try:
            result = reconcile_stored_update_receipt(
                job_id=options['job_id'],
                result_id=options['result_id'],
                actor=options['actor'],
                reason=options['reason'],
            )
        except (ValueError, TypeError) as exc:
            raise CommandError('invalid_reconciliation_argument') from exc
        self.stdout.write(json.dumps(result, sort_keys=True))
