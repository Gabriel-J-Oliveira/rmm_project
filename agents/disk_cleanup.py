"""Closed, endpoint-scoped Windows disk-cleanup contract and preview binding."""
import hashlib
import json
import re
from datetime import datetime, timedelta
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .internal_jobs import internal_capability
from .models import AgentJob, AgentMachine, AuditEvent
from .services import create_audit_event

CATEGORIES = frozenset({'windows_temp', 'user_temp', 'wer_reports', 'crash_dumps'})
MAX_ITEMS = 200
MAX_BYTES = 10 * 1024 ** 3
PREVIEW_AGE = timedelta(minutes=30)
TERMINAL = {AgentJob.STATUS_COMPLETED, AgentJob.STATUS_FAILED, AgentJob.STATUS_TIMED_OUT,
            AgentJob.STATUS_INTERRUPTED, AgentJob.STATUS_EXPIRED, AgentJob.STATUS_CANCELLED,
            AgentJob.STATUS_UNSUPPORTED, AgentJob.STATUS_INVALID_PARAMETERS}
ITEM_STATES = {'removed', 'skipped'}
SKIP_REASONS = {'changed', 'in_use', 'access_denied', 'reparse_point', 'outside_scope',
                'not_old_enough', 'volume_changed', 'limit_reached', 'not_found', 'condition_not_met',
                'hard_link', 'root_inaccessible', 'cancelled'}
DISCOVERY_REASONS = SKIP_REASONS - {'condition_not_met', 'cancelled'} | {'scan_limit_reached'}
CATEGORY_STATES = {'eligible', 'empty', 'unavailable', 'root_inaccessible', 'incomplete', 'limit_reached', 'not_evaluated'}


def _safe_error_code(value):
    code = str(value or '').upper()
    return code if re.fullmatch(r'[A-Z0-9_]{1,64}', code, re.ASCII) else ''


def normalize_parameters(value, *, mode=None):
    if not isinstance(value, dict):
        raise ValueError('disk_cleanup_invalid_parameters')
    selected_mode = mode or value.get('mode')
    if selected_mode not in {'preview', 'execute', 'policy'}:
        raise ValueError('disk_cleanup_invalid_mode')
    required = {'mode', 'categories', 'min_age_days', 'max_bytes', 'volume'}
    extra = set(value) - required
    if selected_mode == 'execute':
        expected = required | {'preview_job_id', 'preview_sha256', 'items', 'confirm_cleanup'}
        if set(value) != expected:
            raise ValueError('disk_cleanup_invalid_parameters')
    elif set(value) != required:
        raise ValueError('disk_cleanup_invalid_parameters')
    categories = value.get('categories')
    if (not isinstance(categories, list) or not 1 <= len(categories) <= len(CATEGORIES)
            or len(categories) != len(set(categories)) or any(item not in CATEGORIES for item in categories)):
        raise ValueError('disk_cleanup_invalid_categories')
    age, maximum = value.get('min_age_days'), value.get('max_bytes')
    if type(age) is not int or not 1 <= age <= 3650:
        raise ValueError('disk_cleanup_invalid_age')
    if type(maximum) is not int or not 1 <= maximum <= MAX_BYTES:
        raise ValueError('disk_cleanup_invalid_limit')
    volume = value.get('volume')
    if not isinstance(volume, str) or not re.fullmatch(r'[A-Za-z]:', volume, re.ASCII):
        raise ValueError('disk_cleanup_invalid_volume')
    result = {'mode': selected_mode, 'categories': sorted(categories), 'min_age_days': age,
              'max_bytes': maximum, 'volume': volume.upper()}
    if selected_mode == 'execute':
        try:
            preview_id = str(UUID(value['preview_job_id']))
        except (ValueError, TypeError, AttributeError, KeyError):
            raise ValueError('disk_cleanup_invalid_preview') from None
        digest, rows = value['preview_sha256'], value['items']
        if (not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest, re.ASCII)
                or not isinstance(rows, list) or not 1 <= len(rows) <= MAX_ITEMS
                or any(not isinstance(item, dict) or set(item) != {'item_id', 'category', 'size_bytes', 'last_write_utc'}
                       or not isinstance(item.get('item_id'), str)
                       or not re.fullmatch(r'[0-9a-f]{64}', item['item_id'], re.ASCII)
                       or item.get('category') not in categories or type(item.get('size_bytes')) is not int
                       or item['size_bytes'] < 0 or not isinstance(item.get('last_write_utc'), str)
                       for item in rows)
                or len({item['item_id'] for item in rows}) != len(rows)
                or sum(item['size_bytes'] for item in rows) > maximum
                or value.get('confirm_cleanup') is not True):
            raise ValueError('disk_cleanup_invalid_confirmation')
        result.update({'preview_job_id': preview_id, 'preview_sha256': digest,
                       'items': sorted(rows, key=lambda item: item['item_id']), 'confirm_cleanup': True})
    return result


def validate_policy_parameters(value):
    normalized = normalize_parameters(value, mode='policy')
    if (not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False)
            or not getattr(settings, 'NIGHTOWL_DISK_CLEANUP_ENABLED', False)):
        raise ValueError('disk_cleanup_disabled')
    return normalized


def preview_digest(endpoint, job_id, parameters, items):
    canonical = {'machine_id': endpoint.machine_id, 'job_id': str(job_id), 'parameters': parameters,
                 'item_ids': sorted(item['item_id'] for item in items)}
    encoded = json.dumps(canonical, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    return hashlib.sha256(encoded.encode('ascii')).hexdigest()


def _preview_output(job):
    if (not job or job.job_type != AgentJob.TYPE_OPERATIONAL_ACTION
            or not isinstance(job.payload, dict) or job.payload.get('action_id') != 'disk_cleanup'
            or not isinstance(job.payload.get('parameters'), dict)
            or job.payload['parameters'].get('mode') != 'preview'
            or job.status != AgentJob.STATUS_COMPLETED or job.output_truncated
            or not job.result_received_at or job.result_received_at < timezone.now() - PREVIEW_AGE
            or not isinstance(job.result, dict)):
        raise ValueError('disk_cleanup_preview_stale_or_unconfirmed')
    output = job.result.get('output')
    if not isinstance(output, dict):
        raise ValueError('disk_cleanup_preview_invalid')
    validate_result(job, output)
    params = normalize_parameters(job.payload['parameters'], mode='preview')
    if output['mode'] != 'preview' or output['preview_sha256'] != preview_digest(
            job.endpoint, job.pk, params, output['items']):
        raise ValueError('disk_cleanup_preview_invalid')
    return params, output


def validate_preview_binding(job):
    params = normalize_parameters(job.payload.get('parameters'), mode='execute')
    from .models import AgentJob as Job
    preview = Job.objects.filter(pk=params['preview_job_id'], endpoint=job.endpoint,
                                 created_by=job.created_by).first()
    original, output = _preview_output(preview)
    requested = {key: params[key] for key in ('categories', 'min_age_days', 'max_bytes', 'volume')}
    if (requested != {key: original[key] for key in requested}
            or params['preview_sha256'] != output['preview_sha256']
            or params['items'] != sorted(output['items'], key=lambda item: item['item_id'])):
        raise ValueError('disk_cleanup_preview_changed')
    return preview, output


def validate_dispatch(job, *, creating=False):
    params = normalize_parameters(job.payload.get('parameters') if isinstance(job.payload, dict) else None)
    if not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False):
        raise ValueError('operational_actions_disabled')
    if not getattr(settings, 'NIGHTOWL_DISK_CLEANUP_ENABLED', False):
        raise ValueError('disk_cleanup_disabled')
    allowed = {str(value) for value in getattr(settings, 'NIGHTOWL_DISK_CLEANUP_ALLOWED_ENDPOINT_IDS', ())}
    if str(job.endpoint_id) not in allowed:
        raise ValueError('disk_cleanup_endpoint_not_allowed')
    if not internal_capability(job.endpoint, 'disk_cleanup:1'):
        raise ValueError('action_capability_unconfirmed')
    context = job.payload.get('policy_context') if isinstance(job.payload, dict) else None
    if params['mode'] == 'policy':
        if not isinstance(context, dict):
            raise ValueError('disk_cleanup_policy_context_missing')
    elif context is not None:
        raise ValueError('disk_cleanup_invalid_policy_context')
    if params['mode'] in {'execute', 'policy'}:
        if params['mode'] == 'execute':
            if not job.created_by:
                raise ValueError('disk_cleanup_actor_missing')
            validate_preview_binding(job)
        if unresolved_job(job.endpoint, exclude_job_id=job.pk):
            raise ValueError('disk_cleanup_reconciliation_required')


def _valid_mutation_result(job, result):
    if not isinstance(result, dict):
        return False
    output = result.get('output') if isinstance(result.get('output'), dict) else result
    try:
        validate_result(job, output)
    except (ValueError, TypeError, KeyError, AttributeError):
        return False
    return output.get('mode') in {'execute', 'policy'} and output.get('status') in {'completed', 'partial', 'failed'}


def unresolved_job(endpoint, *, exclude_job_id=None):
    jobs = AgentJob.objects.filter(endpoint=endpoint, job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
        payload__action_id='disk_cleanup').exclude(payload__parameters__mode='preview').order_by('created_at', 'pk')
    if exclude_job_id:
        jobs = jobs.exclude(pk=exclude_job_id)
    active = {AgentJob.STATUS_QUEUED, AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING}
    uncertain = {AgentJob.STATUS_TIMED_OUT, AgentJob.STATUS_INTERRUPTED, AgentJob.STATUS_EXPIRED,
                 AgentJob.STATUS_FAILED, AgentJob.STATUS_CANCELLED}
    from .models import AgentJobResultReceipt
    for job in jobs:
        if job.status in active:
            return job
        receipts = AgentJobResultReceipt.objects.filter(job=job).order_by('received_at')
        if receipts.filter(conflict_count__gt=0).exists() or receipts.filter(last_conflict_at__isnull=False).exists():
            return job
        if job.status == AgentJob.STATUS_COMPLETED:
            if _valid_mutation_result(job, job.result):
                continue
            return job
        if job.status in uncertain and (job.dispatched_at or job.started_at):
            if _valid_mutation_result(job, job.result):
                continue
            resolved = False
            for receipt in receipts:
                payloads = [receipt.first_payload, *receipt.progressions.values_list('payload', flat=True)]
                if receipt.conflict_count or receipt.last_conflict_at:
                    return job
                if any(isinstance(item, dict) and item.get('status') == 'completed'
                       and _valid_mutation_result(job, item.get('result')) for item in payloads):
                    resolved = True
                    break
            if not resolved:
                return job
    return None


def assert_no_unresolved_cleanup(endpoint, *, exclude_job_id=None):
    if unresolved_job(endpoint, exclude_job_id=exclude_job_id):
        raise ValueError('disk_cleanup_reconciliation_required')


def validate_result(job, output):
    common = {'schema_version', 'action_id', 'action_version', 'mode', 'machine_id', 'volume',
              'preview_sha256', 'preview_job_id', 'items'}
    if (not isinstance(output, dict) or output.get('schema_version') != 1
            or output.get('action_id') != 'disk_cleanup' or output.get('action_version') != 1
            or output.get('machine_id') != job.endpoint.machine_id
            or output.get('volume') != job.payload.get('parameters', {}).get('volume')):
        raise ValueError('disk_cleanup_result_invalid')
    mode = job.payload['parameters']['mode']
    if output.get('mode') != mode or not isinstance(output.get('items'), list) or len(output['items']) > MAX_ITEMS:
        raise ValueError('disk_cleanup_result_invalid')
    expected_preview_id = '' if mode == 'preview' else (
        str(job.pk) if mode == 'policy' else job.payload['parameters'].get('preview_job_id'))
    if output.get('preview_job_id') != expected_preview_id:
        raise ValueError('disk_cleanup_result_invalid')
    ids = set()
    for item in output['items']:
        expected_item = ({'item_id', 'category', 'size_bytes', 'last_write_utc'} if mode == 'preview' else
                         {'item_id', 'category', 'size_bytes', 'last_write_utc', 'status', 'reason'})
        if (not isinstance(item, dict) or set(item) != expected_item
                or not isinstance(item['item_id'], str) or not re.fullmatch(r'[0-9a-f]{64}', item['item_id'])
                or item['item_id'] in ids or item['category'] not in CATEGORIES
                or type(item['size_bytes']) is not int or item['size_bytes'] < 0
                or (mode != 'preview' and (item['status'] not in ITEM_STATES
                    or item['reason'] not in SKIP_REASONS | {''}))):
            raise ValueError('disk_cleanup_result_invalid')
        ids.add(item['item_id'])
    if mode == 'preview':
        if set(output) != common | {'criteria', 'estimated_bytes_by_category', 'eligible_count_by_category',
                                    'skipped_by_category_reason', 'scan_limited', 'discovery_status',
                                    'category_status', 'free_space_before_bytes'}:
            raise ValueError('disk_cleanup_result_invalid')
        params = normalize_parameters(job.payload['parameters'], mode='preview')
        eligible_counts = {category: sum(item['category'] == category for item in output['items'])
                           for category in params['categories']}
        estimated = {category: sum(item['size_bytes'] for item in output['items'] if item['category'] == category)
                     for category in params['categories']}
        if (output['criteria'] != params or type(output['free_space_before_bytes']) is not int
                or output['free_space_before_bytes'] < 0
                or not _valid_int_map(output.get('estimated_bytes_by_category'), params['categories'])
                or output['estimated_bytes_by_category'] != estimated
                or not _valid_int_map(output.get('eligible_count_by_category'), params['categories'])
                or output['eligible_count_by_category'] != eligible_counts
                or not _valid_category_status(output.get('category_status'), params['categories'])
                or any(state == 'not_evaluated' for state in output['category_status'].values())
                or any((output['category_status'][category] == 'eligible') != (eligible_counts[category] > 0)
                       for category in params['categories'])
                or output.get('discovery_status') not in {'complete', 'incomplete'}
                or not isinstance(output['skipped_by_category_reason'], dict)
                or any(not isinstance(key, str) or key.count(':') != 1
                       or key.split(':', 1)[0] not in params['categories']
                       or key.split(':', 1)[1] not in DISCOVERY_REASONS
                       or type(value) is not int or value < 0
                       for key, value in output['skipped_by_category_reason'].items())
                or type(output['scan_limited']) is not bool
                or (output['scan_limited'] and output['discovery_status'] != 'incomplete')
                or len(output['items']) > MAX_ITEMS
                or sum(item['size_bytes'] for item in output['items']) > params['max_bytes']
                or any(item['category'] not in params['categories'] for item in output['items'])
                or any(_invalid_timestamp(item['last_write_utc']) for item in output['items'])
                or output['preview_sha256'] != preview_digest(job.endpoint, job.pk, params, output['items'])):
            raise ValueError('disk_cleanup_result_invalid')
        return
    required = common | {'status', 'execution_state', 'confirm_cleanup', 'counts_by_category', 'removed_bytes_by_category',
                         'eligible_count_by_category', 'skipped_by_reason',
                         'discovery_skipped_by_category_reason', 'scan_limited', 'discovery_status', 'category_status',
                         'free_space_before_bytes', 'free_space_after_bytes',
                         'bytes_removed', 'free_space_delta_bytes', 'policy_condition'}
    if set(output) != required or output['status'] not in {'completed', 'partial', 'failed', 'result_unknown'}:
        raise ValueError('disk_cleanup_result_invalid')
    if (type(output['confirm_cleanup']) is not bool
            or (mode == 'execute' and output['confirm_cleanup'] is not True)
            or any(type(output[key]) is not int or output[key] < 0 for key in (
                'free_space_before_bytes', 'free_space_after_bytes', 'bytes_removed'))
            or type(output['free_space_delta_bytes']) is not int):
        raise ValueError('disk_cleanup_result_invalid')
    if mode == 'policy' and output['confirm_cleanup'] is not False:
        raise ValueError('disk_cleanup_result_invalid')
    selected = job.payload['parameters']['categories']
    expected_counts = {category: sum(item['category'] == category for item in output['items'])
                       for category in selected}
    expected_removed = {category: sum(item['size_bytes'] for item in output['items']
                                      if item['category'] == category and item['status'] == 'removed')
                        for category in selected}
    expected_skips = {}
    for item in output['items']:
        if item['status'] == 'skipped':
            expected_skips[item['reason']] = expected_skips.get(item['reason'], 0) + 1
    if (not _valid_int_map(output.get('counts_by_category'), selected)
            or not _valid_int_map(output.get('eligible_count_by_category'), selected)
            or not _valid_int_map(output.get('removed_bytes_by_category'), selected)
            or output['counts_by_category'] != expected_counts
            or output['eligible_count_by_category'] != expected_counts
            or output['removed_bytes_by_category'] != expected_removed
            or output['skipped_by_reason'] != expected_skips
            or type(output['scan_limited']) is not bool
            or output.get('discovery_status') not in {'complete', 'incomplete', 'not_run_condition'}
            or not _valid_category_status(output.get('category_status'), selected)
            or not isinstance(output['discovery_skipped_by_category_reason'], dict)
            or any(not isinstance(key, str) or key.count(':') != 1
                   or key.split(':', 1)[0] not in job.payload['parameters']['categories']
                   or key.split(':', 1)[1] not in DISCOVERY_REASONS
                   or type(value) is not int or value < 0
                   for key, value in output['discovery_skipped_by_category_reason'].items())):
        raise ValueError('disk_cleanup_result_invalid')
    if any(item['category'] not in selected or _invalid_timestamp(item['last_write_utc']) for item in output['items']):
        raise ValueError('disk_cleanup_result_invalid')
    if sum(item['size_bytes'] for item in output['items']) > job.payload['parameters']['max_bytes']:
        raise ValueError('disk_cleanup_result_invalid')
    if mode == 'execute':
        params = normalize_parameters(job.payload['parameters'], mode='execute')
        expected_items = {row['item_id']: row for row in params['items']}
        if (output['preview_sha256'] != params['preview_sha256']
                or {row['item_id'] for row in output['items']} != set(expected_items)):
            raise ValueError('disk_cleanup_result_mismatch')
        for row in output['items']:
            expected = expected_items[row['item_id']]
            if any(row[key] != expected[key] for key in ('category', 'size_bytes', 'last_write_utc')):
                raise ValueError('disk_cleanup_result_mismatch')
        preview_parameters = {key: params[key] for key in ('categories', 'min_age_days', 'max_bytes', 'volume')}
        preview_parameters['mode'] = 'preview'
        recomputed_digest = preview_digest(job.endpoint, params['preview_job_id'], preview_parameters, params['items'])
        if params['preview_sha256'] != recomputed_digest or output['preview_sha256'] != recomputed_digest:
            raise ValueError('disk_cleanup_result_mismatch')
    if mode == 'policy':
        evaluation = output['policy_condition']
        if (not isinstance(evaluation, dict) or evaluation.get('state') not in {'met', 'not_met', 'indeterminate'}
                or evaluation.get('operator') not in {'all', 'any'} or not isinstance(evaluation.get('rules'), list)):
            raise ValueError('disk_cleanup_result_invalid')
        if output['discovery_status'] == 'not_run_condition':
            if (evaluation['state'] == 'met' or output['status'] != 'completed'
                    or output['execution_state'] != 'completed' or output['items']
                    or output['bytes_removed'] != 0
                    or output['free_space_after_bytes'] != output['free_space_before_bytes']
                    or any(value != 'not_evaluated' for value in output['category_status'].values())):
                raise ValueError('disk_cleanup_result_invalid')
        elif output['discovery_status'] not in {'complete', 'incomplete'}:
            raise ValueError('disk_cleanup_result_invalid')
        else:
            if any(state == 'not_evaluated' for state in output['category_status'].values()):
                raise ValueError('disk_cleanup_result_invalid')
            params = normalize_parameters(job.payload['parameters'], mode='policy')
            preview_parameters = {key: params[key] for key in ('categories', 'min_age_days', 'max_bytes', 'volume')}
            preview_parameters['mode'] = 'policy'
            if output['preview_sha256'] != preview_digest(job.endpoint, job.pk, preview_parameters, output['items']):
                raise ValueError('disk_cleanup_result_mismatch')
    elif output['policy_condition'] is not None:
        raise ValueError('disk_cleanup_result_invalid')
    removed_sum = sum(row['size_bytes'] for row in output['items'] if row['status'] == 'removed')
    if removed_sum != output['bytes_removed']:
        raise ValueError('disk_cleanup_result_invalid')
    delta = output['free_space_after_bytes'] - output['free_space_before_bytes']
    if output['free_space_delta_bytes'] != delta:
        raise ValueError('disk_cleanup_result_invalid')
    if mode != 'policy' and output['discovery_status'] not in {'complete', 'incomplete'}:
        raise ValueError('disk_cleanup_result_invalid')
    removed_any = removed_sum > 0
    skipped_any = bool(expected_skips)
    if (output['execution_state'] not in {'completed', 'partial', 'failed', 'result_unknown', 'cancelled_after_partial'}
            or (output['execution_state'] == 'cancelled_after_partial'
                and (output['status'] != 'partial' or not removed_any or expected_skips.get('cancelled', 0) == 0))
            or (expected_skips.get('cancelled', 0) > 0 and output['execution_state'] != 'cancelled_after_partial')
            or (output['status'] != 'result_unknown' and output['execution_state'] not in {
                output['status'], 'cancelled_after_partial'})):
        raise ValueError('disk_cleanup_result_invalid')
    if (output['status'] == 'completed' and skipped_any
            or output['status'] == 'failed' and (removed_any or not skipped_any)
            or output['status'] == 'partial' and (not removed_any or not skipped_any)):
        raise ValueError('disk_cleanup_result_invalid')


def _invalid_timestamp(value):
    if not isinstance(value, str):
        return True


def _valid_category_status(value, selected):
    return (isinstance(value, dict) and set(value) == set(selected)
            and all(isinstance(state, str) and state in CATEGORY_STATES for state in value.values()))


def _valid_int_map(value, selected):
    return (isinstance(value, dict) and set(value) == set(selected)
            and all(type(amount) is int and amount >= 0 for amount in value.values()))
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.tzinfo is None
    except ValueError:
        return True


class DiskCleanupView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def _endpoint(self, request, endpoint_id):
        from config.authz import is_nightowl_technical_user
        if (not request.user.is_active or not is_nightowl_technical_user(request.user)
                or not request.user.has_perm('agents.view_agentmachine')
                or not request.user.has_perm('agents.add_agentjob')):
            return None, Response({'error': 'disk_cleanup_forbidden'}, status=403)
        endpoint = AgentMachine.objects.filter(pk=endpoint_id).first()
        if endpoint is None:
            return None, Response({'error': 'endpoint_not_found'}, status=404)
        return endpoint, None

    def get(self, request, endpoint_id, job_id=None):
        endpoint, denied = self._endpoint(request, endpoint_id)
        if denied:
            return denied
        if not job_id:
            allowed = {str(value) for value in getattr(settings, 'NIGHTOWL_DISK_CLEANUP_ALLOWED_ENDPOINT_IDS', ())}
            reason = ''
            if not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False):
                reason = 'operational_actions_disabled'
            elif not getattr(settings, 'NIGHTOWL_DISK_CLEANUP_ENABLED', False):
                reason = 'disk_cleanup_disabled'
            elif str(endpoint.pk) not in allowed:
                reason = 'endpoint_not_allowed'
            elif not internal_capability(endpoint, 'disk_cleanup:1'):
                reason = 'action_capability_unconfirmed'
            enabled = not reason
            can_preview = enabled and request.user.has_perm('agents.add_agentjob')
            history = []
            recent = AgentJob.objects.filter(endpoint=endpoint, created_by=request.user.get_username(),
                job_type=AgentJob.TYPE_OPERATIONAL_ACTION, payload__action_id='disk_cleanup').order_by(
                    '-created_at', '-pk')[:20]
            for previous in recent:
                parameters = previous.payload.get('parameters') if isinstance(previous.payload, dict) else {}
                row = {'job_id': str(previous.pk), 'status': previous.status,
                       'mode': parameters.get('mode') if isinstance(parameters, dict) else '',
                       'created_at': previous.created_at.isoformat(),
                       'finished_at': previous.finished_at.isoformat() if previous.finished_at else None,
                       'error_code': _safe_error_code(previous.error_code), 'summary': None}
                if previous.status == AgentJob.STATUS_COMPLETED:
                    try:
                        validate_result(previous, previous.result.get('output')
                            if isinstance(previous.result, dict) else None)
                        output = previous.result['output']
                        row['summary'] = ({'estimated_bytes_by_category': output['estimated_bytes_by_category'],
                            'eligible_count_by_category': output['eligible_count_by_category']}
                            if output['mode'] == 'preview' else
                            {'status': output['status'], 'bytes_removed': output['bytes_removed'],
                             'free_space_delta_bytes': output['free_space_delta_bytes'],
                             'removed_bytes_by_category': output['removed_bytes_by_category']})
                    except (ValueError, TypeError, KeyError, AttributeError):
                        row.update({'status': AgentJob.STATUS_FAILED, 'error_code': 'DISK_CLEANUP_RESULT_UNCONFIRMED'})
                history.append(row)
            return Response({'endpoint_id': str(endpoint.pk), 'machine_id': endpoint.machine_id,
                             'enabled': enabled, 'reason': reason,
                             'capability': internal_capability(endpoint, 'disk_cleanup:1'),
                             'can_preview': can_preview,
                             'can_execute': can_preview and request.user.has_perm('agents.change_agentmachine'),
                             'history': history})
        job = AgentJob.objects.filter(pk=job_id, endpoint=endpoint, created_by=request.user.get_username(),
            job_type=AgentJob.TYPE_OPERATIONAL_ACTION, payload__action_id='disk_cleanup').first()
        if not job:
            return Response({'error': 'disk_cleanup_job_not_found'}, status=404)
        body = {'job_id': str(job.pk), 'status': job.status, 'error_code': _safe_error_code(job.error_code),
                'created_at': job.created_at.isoformat(), 'finished_at': job.finished_at.isoformat() if job.finished_at else None}
        if job.status == AgentJob.STATUS_COMPLETED:
            try:
                validate_result(job, job.result.get('output') if isinstance(job.result, dict) else None)
                body['result'] = job.result['output']
            except (ValueError, TypeError, KeyError, AttributeError):
                body.update({'status': AgentJob.STATUS_FAILED, 'error_code': 'DISK_CLEANUP_RESULT_UNCONFIRMED'})
        return Response(body)

    @transaction.atomic
    def post(self, request, endpoint_id):
        endpoint, denied = self._endpoint(request, endpoint_id)
        if denied:
            return denied
        endpoint = AgentMachine.objects.select_for_update().get(pk=endpoint.pk)
        body = request.data
        if not isinstance(body, dict) or body.get('action') not in {'preview', 'execute'}:
            return Response({'error': 'disk_cleanup_invalid_request'}, status=400)
        try:
            request_id = str(UUID(body.get('request_id', '')))
            if request_id != body.get('request_id'):
                raise ValueError('disk_cleanup_invalid_request_id')
            if body['action'] == 'execute' and set(body) == {
                    'action', 'request_id', 'preview_job_id', 'preview_sha256', 'confirm_cleanup'}:
                existing = AgentJob.objects.filter(endpoint=endpoint, job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
                    created_by=request.user.get_username(), correlation_id=request_id).first()
                if existing:
                    params = (existing.payload.get('parameters') if isinstance(existing.payload, dict) else None)
                    if (not isinstance(params, dict) or existing.payload.get('action_id') != 'disk_cleanup'
                            or params.get('mode') != 'execute'
                            or params.get('preview_job_id') != body.get('preview_job_id')
                            or params.get('preview_sha256') != body.get('preview_sha256')
                            or body.get('confirm_cleanup') is not True):
                        raise ValueError('request_id_conflict')
                    return Response({'job_id': str(existing.pk), 'status': existing.status}, status=200)
            from .automation import endpoint_identity, known_v2
            endpoint_identity(endpoint)
            if not known_v2(endpoint):
                return Response({'error': 'jobs_v2_capability_unconfirmed'}, status=409)
            if (not getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False)
                    or not getattr(settings, 'NIGHTOWL_DISK_CLEANUP_ENABLED', False)):
                return Response({'error': 'disk_cleanup_disabled'}, status=409)
            allowed = {str(value) for value in getattr(settings, 'NIGHTOWL_DISK_CLEANUP_ALLOWED_ENDPOINT_IDS', ())}
            if str(endpoint.pk) not in allowed or not internal_capability(endpoint, 'disk_cleanup:1'):
                return Response({'error': 'disk_cleanup_endpoint_not_allowed'}, status=409)
            if body['action'] == 'preview':
                if set(body) != {'action', 'request_id', 'parameters'}:
                    raise ValueError('disk_cleanup_invalid_request')
                params = normalize_parameters({**body['parameters'], 'mode': 'preview'}, mode='preview')
                payload = {'action_id': 'disk_cleanup', 'action_version': 1, 'parameters': params}
                existing = AgentJob.objects.filter(endpoint=endpoint, job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
                    created_by=request.user.get_username(), correlation_id=request_id).first()
                if existing:
                    if existing.payload != payload:
                        raise ValueError('request_id_conflict')
                    return Response({'job_id': str(existing.pk), 'status': existing.status}, status=200)
                if endpoint.jobs.filter(status__in=('queued', 'sent', 'running')).exists():
                    return Response({'error': 'job_conflict'}, status=409)
                from .operational_actions import create_action_job
                job = create_action_job(request.user, endpoint.pk, payload, request_id=request_id)
                create_audit_event(event_type='disk_cleanup.preview_requested', title='Prévia de limpeza solicitada',
                    description='Descoberta limitada às categorias Windows do catálogo.', endpoint=endpoint,
                    actor_type=AuditEvent.ACTOR_USER, actor_name=request.user.get_username(),
                    metadata={'job_id': str(job.pk), 'request_id': request_id,
                              'categories': params['categories'], 'min_age_days': params['min_age_days'],
                              'max_bytes': params['max_bytes'], 'volume': params['volume']})
                return Response({'job_id': str(job.pk), 'status': job.status}, status=202)
            if set(body) != {'action', 'request_id', 'preview_job_id', 'preview_sha256', 'confirm_cleanup'}:
                raise ValueError('disk_cleanup_invalid_request')
            if body.get('confirm_cleanup') is not True or not request.user.has_perm('agents.change_agentmachine'):
                return Response({'error': 'disk_cleanup_confirmation_required'}, status=403)
            preview = AgentJob.objects.select_for_update().filter(pk=body['preview_job_id'], endpoint=endpoint,
                created_by=request.user.get_username()).first()
            base, output = _preview_output(preview)
            if body.get('preview_sha256') != output['preview_sha256']:
                raise ValueError('disk_cleanup_preview_changed')
            params = {**base, 'mode': 'execute', 'preview_job_id': str(preview.pk),
                      'preview_sha256': output['preview_sha256'],
                      'items': output['items'], 'confirm_cleanup': True}
            from .operational_actions import create_action_job
            job = create_action_job(request.user, endpoint.pk,
                {'action_id': 'disk_cleanup', 'action_version': 1, 'parameters': params}, request_id=request_id)
            create_audit_event(event_type='disk_cleanup.execution_confirmed', title='Limpeza confirmada',
                description='A execução ficou vinculada à prévia imutável do endpoint.', endpoint=endpoint,
                actor_type=AuditEvent.ACTOR_USER, actor_name=request.user.get_username(),
                metadata={'job_id': str(job.pk), 'preview_job_id': str(preview.pk),
                          'preview_sha256': output['preview_sha256'], 'categories': base['categories']})
            return Response({'job_id': str(job.pk), 'status': job.status}, status=202)
        except PermissionError:
            return Response({'error': 'disk_cleanup_forbidden'}, status=403)
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            code = str(error)
            allowed_errors = {'disk_cleanup_invalid_request', 'disk_cleanup_invalid_request_id',
                'disk_cleanup_invalid_parameters', 'disk_cleanup_invalid_mode', 'disk_cleanup_invalid_categories',
                'disk_cleanup_invalid_age', 'disk_cleanup_invalid_limit', 'disk_cleanup_invalid_volume',
                'disk_cleanup_invalid_preview', 'disk_cleanup_invalid_confirmation',
                'disk_cleanup_preview_stale_or_unconfirmed', 'disk_cleanup_preview_invalid',
                'disk_cleanup_preview_changed', 'request_id_conflict', 'job_conflict'}
            if code not in allowed_errors:
                code = 'disk_cleanup_invalid_request'
            return Response({'error': code}, status=409 if code not in {
                'disk_cleanup_invalid_request', 'disk_cleanup_invalid_request_id'} else 400)
