"""Conservative retry classification for Stable rollout attempts."""
from datetime import timedelta

from django.conf import settings


RETRYABLE_PRE_EXECUTION_CODES = {
    # UPDATE_DOWNLOAD_FAILED is emitted by the Windows updater before the
    # install/staging phase. Generic transport errors are intentionally not
    # enough to prove that the updater did not begin execution.
    'UPDATE_DOWNLOAD_FAILED',
}


def retry_delay(ordinal):
    """Delay before retry ordinal 2, 3 or 4; ordinal 1 is the initial attempt."""
    delays = list(settings.NIGHTOWL_STABLE_ROLLOUT_RETRY_DELAYS_SECONDS)
    if len(delays) != 3 or any(type(value) is not int or value < 1 for value in delays):
        raise ValueError('Stable retry delays must contain three positive integer seconds.')
    return timedelta(seconds=delays[ordinal - 2]) if 2 <= ordinal <= 4 else None


def job_binding_valid(target, job):
    """Verify that this exact job is the immutable update bound to the target."""
    if not target or not job or not target.wave_id:
        return False
    payload = job.payload if isinstance(job.payload, dict) else {}
    metadata = payload.get('rollout_metadata')
    metadata = metadata if isinstance(metadata, dict) else {}
    campaign = target.campaign
    return (
        job.job_type == 'update_agent'
        and job.endpoint_id == target.endpoint_id
        and job.agent_release_id == campaign.release_id
        and job.correlation_id == str(target.pk)
        and str(metadata.get('campaign_id', '')) == str(campaign.pk)
        and str(metadata.get('wave_id', '')) == str(target.wave_id)
        and str(metadata.get('target_id', '')) == str(target.pk)
        and str(metadata.get('cohort_hash', '')) == campaign.cohort_hash
        and metadata.get('cohort_schema') == campaign.cohort_schema
        and metadata.get('wave_sequence') == target.wave.sequence
    )


def receipt_error_code(receipt):
    payload = receipt.first_payload if receipt and isinstance(receipt.first_payload, dict) else {}
    result = payload.get('result') if isinstance(payload.get('result'), dict) else {}
    output = result.get('output') if isinstance(result.get('output'), dict) else {}
    return str(payload.get('error_code') or result.get('error_code') or output.get('error_code') or '').strip().upper()


def retry_evidence_valid(target, job, receipt, *, receipt_conflicts=0):
    """Require a non-conflicting final receipt bound to this job and target."""
    code = (job.error_code or '').strip().upper() if job else ''
    return bool(
        code in (RETRYABLE_PRE_EXECUTION_CODES | {'INSUFFICIENT_DISK_SPACE', 'DISK_SPACE_INSUFFICIENT'})
        and job and target and receipt and job_binding_valid(target, job)
        and job.status == 'failed' and job.result_received_at and job.result_id
        and receipt.result_id == job.result_id and receipt.job_id == job.pk
        and receipt.endpoint_id == target.endpoint_id and not receipt.conflict_count
        and not receipt_conflicts
        and isinstance(receipt.first_payload, dict)
        and str(receipt.first_payload.get('job_id') or '') == str(job.pk)
        and str(receipt.first_payload.get('status') or '').strip().lower() == 'failed'
        and code and receipt_error_code(receipt) == code
    )


def classify_retry_evidence(job, *, valid_retry_receipt=False, receipt_conflict=False, binding_valid=True):
    """Only explicit, receipt-backed terminal pre-execution errors permit retry."""
    code = (job.error_code or '').strip().upper()
    if job.status == 'rolled_back':
        return 'rolled_back', 'operator_intervention_required'
    if not binding_valid:
        return 'permanent_failure', 'rollout_job_binding_invalid'
    if receipt_conflict:
        return 'inconclusive', 'result_receipt_conflict'
    if code in {'SIGNATURE_INVALID', 'IDENTITY_MISMATCH', 'ENDPOINT_IDENTITY_CHANGED'}:
        return 'permanent_failure', code.lower()
    if code in {'INSUFFICIENT_DISK_SPACE', 'DISK_SPACE_INSUFFICIENT'} and valid_retry_receipt:
        return 'awaiting_condition', 'space_insufficient'
    if code in RETRYABLE_PRE_EXECUTION_CODES and valid_retry_receipt:
        return 'retryable', code.lower()
    if job.status in {'timed_out', 'expired', 'interrupted'} or not job.result_received_at:
        return 'inconclusive', 'execution_state_unknown'
    if code in {'INSUFFICIENT_DISK_SPACE', 'DISK_SPACE_INSUFFICIENT', *RETRYABLE_PRE_EXECUTION_CODES}:
        return 'inconclusive', 'retry_evidence_invalid'
    if job.status in {'failed', 'unsupported', 'invalid_parameters', 'rollback_failed'}:
        return 'permanent_failure', code.lower() or f'job_{job.status}'
    return 'inconclusive', 'insufficient_retry_evidence'
