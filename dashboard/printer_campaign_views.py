"""Session-authenticated APIs for printer operation campaigns."""
import hashlib
import json
import uuid

from django.conf import settings
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db.models import Count
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from agents.models import AgentJob, AgentMachine, PrinterOperationCampaign, PrinterOperationCampaignAttempt
from agents.printer_campaign_models import PrinterOperationCampaignTarget
from agents.printer_campaigns import (PrinterCampaignError, _actor_can_campaign,
    control_printer_campaign, create_printer_campaign, preview_printer_campaign,
    queue_campaign_verification, printer_campaign_limits, printer_campaigns_enabled,
    printer_campaign_dispatch_enabled, preflight_snapshot_sha256)

PREFLIGHT_SALT = 'nightowl.printer-campaign-preflight.v1'
MAX_BODY = 1024 * 1024


def _private(response):
    response['Cache-Control'] = 'no-store, private'
    return response


def _body(request):
    if len(request.body) > MAX_BODY:
        raise PrinterCampaignError('request_too_large', 413)
    try:
        data = json.loads(request.body or b'{}')
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PrinterCampaignError('invalid_json') from None
    if not isinstance(data, dict):
        raise PrinterCampaignError('invalid_request')
    return data


def _denied():
    return _private(JsonResponse({'error': 'printer_campaign_forbidden'}, status=403))


def _error(exc):
    return _private(JsonResponse({'error': getattr(exc, 'code', 'printer_campaign_request_failed')},
        status=getattr(exc, 'status', 400)))


def _create_digest(data, actor_id):
    value = {'actor': str(actor_id), 'profile_id': str(data.get('profile_id') or ''),
        'revision': data.get('revision'), 'operation': str(data.get('operation') or ''),
        'endpoint_ids': sorted(str(item) for item in (data.get('endpoint_ids') or [])),
        'scheduled_at': str(data.get('scheduled_at') or 'immediate'),
        'timezone': str(data.get('timezone') or ''), 'concurrency_limit': data.get('concurrency_limit')}
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _counts(campaign):
    return {row['state']: row['count'] for row in campaign.targets.values('state').annotate(count=Count('pk'))}


def _campaign_summary(campaign):
    source_revision = getattr(campaign, 'source_policy_revision', None)
    origin = {'kind': 'execution_policy' if source_revision else 'manual'}
    if source_revision:
        origin.update({'policy_id': str(source_revision.policy_id),
            'policy_name': source_revision.name_snapshot,
            'policy_revision': source_revision.revision,
            'window_start': campaign.source_window_start.isoformat() if campaign.source_window_start else None})
    return {'id': str(campaign.pk), 'state': campaign.state, 'operation': campaign.operation,
        'profile': campaign.profile_snapshot, 'target_count': campaign.targets.count(),
        'origin': origin,
        'created_at': campaign.created_at.isoformat(), 'scheduled_at': campaign.scheduled_at.isoformat(),
        'offline_deadline_at': campaign.offline_deadline_at.isoformat(),
        'finished_at': campaign.finished_at.isoformat() if campaign.finished_at else None,
        'concurrency_limit': campaign.concurrency_limit, 'timezone': campaign.timezone_name,
        'summary': _counts(campaign)}


@require_GET
@never_cache
def printer_campaign_endpoints(request):
    if not _actor_can_campaign(request.user):
        return _denied()
    query = str(request.GET.get('q', '')).strip()[:120]
    try:
        page = max(1, min(int(request.GET.get('page', '1') or 1), 100000))
    except ValueError:
        return _private(JsonResponse({'error': 'page_invalid'}, status=400))
    rows = AgentMachine.objects.filter(is_active=True)
    if query:
        from django.db.models import Q
        rows = rows.filter(Q(hostname__icontains=query) | Q(machine_id__icontains=query))
    total = rows.count()
    items = list(rows.order_by('hostname', 'pk').values('id', 'hostname', 'machine_id', 'status')[(page-1)*50:page*50])
    return _private(JsonResponse({'items': [{'id': str(row['id']), 'hostname': row['hostname'],
        'machine_id': row['machine_id'], 'status': row['status']} for row in items],
        'page': page, 'page_size': 50, 'total': total, 'max_selection': 1000}))


@require_POST
@never_cache
def printer_campaign_preview_view(request):
    if not _actor_can_campaign(request.user):
        return _denied()
    try:
        data = _body(request)
        preview = preview_printer_campaign(request.user, profile_id=data.get('profile_id'),
            revision=data.get('revision'), operation=data.get('operation'), endpoint_ids=data.get('endpoint_ids'),
            scheduled_at=data.get('scheduled_at'), timezone_name=data.get('timezone'),
            concurrency_limit=data.get('concurrency_limit'))
        digest = preflight_snapshot_sha256(preview)
        token = signing.dumps({'actor_id': str(request.user.pk), 'request_digest': _create_digest(data, request.user.pk),
            'snapshot_sha256': digest}, salt=PREFLIGHT_SALT)
        return _private(JsonResponse({**preview, 'preflight_snapshot_sha256': digest, 'preflight_token': token}))
    except PermissionDenied:
        return _denied()
    except (PrinterCampaignError, ValueError) as exc:
        return _error(exc)


@require_POST
@never_cache
def printer_campaign_create_view(request):
    if not _actor_can_campaign(request.user):
        return _denied()
    try:
        data = _body(request)
        try:
            signed = signing.loads(str(data.get('preflight_token') or ''), salt=PREFLIGHT_SALT, max_age=900)
        except signing.BadSignature:
            raise PrinterCampaignError('printer_campaign_preflight_required', 409) from None
        if (signed.get('actor_id') != str(request.user.pk)
                or signed.get('request_digest') != _create_digest(data, request.user.pk)
                or signed.get('snapshot_sha256') != data.get('preflight_snapshot_sha256')):
            raise PrinterCampaignError('printer_campaign_preflight_mismatch', 409)
        campaign, created = create_printer_campaign(request.user, request_id=data.get('request_id'),
            profile_id=data.get('profile_id'), revision=data.get('revision'), operation=data.get('operation'),
            endpoint_ids=data.get('endpoint_ids'), scheduled_at=data.get('scheduled_at'),
            timezone_name=data.get('timezone'), concurrency_limit=data.get('concurrency_limit'),
            confirmation=data.get('confirmation') is True, reason=data.get('reason'),
            expected_preflight_sha256=signed['snapshot_sha256'])
        return _private(JsonResponse({'created': created, 'campaign': _campaign_summary(campaign)},
            status=201 if created else 200))
    except PermissionDenied:
        return _denied()
    except (PrinterCampaignError, ValueError) as exc:
        return _error(exc)


@require_GET
@never_cache
def printer_campaign_list_view(request):
    if not _actor_can_campaign(request.user, read=True):
        return _denied()
    try:
        page = max(1, min(int(request.GET.get('page', '1') or 1), 100000))
    except ValueError:
        return _private(JsonResponse({'error': 'page_invalid'}, status=400))
    qs = PrinterOperationCampaign.objects.select_related('profile', 'profile_revision', 'operator',
        'source_policy_revision').order_by('-created_at')
    total = qs.count()
    campaigns = list(qs[(page-1)*25:page*25])
    return _private(JsonResponse({'items': [_campaign_summary(item) for item in campaigns], 'page': page,
        'page_size': 25, 'total': total, 'enabled': printer_campaigns_enabled(),
        'dispatch_enabled': printer_campaign_dispatch_enabled(),
        'dry_run': bool(getattr(settings, 'NIGHTOWL_PRINTER_CAMPAIGNS_DRY_RUN', True)),
        'limits': printer_campaign_limits()}))


@require_GET
@never_cache
def printer_campaign_detail_view(request, campaign_id):
    if not _actor_can_campaign(request.user, read=True):
        return _denied()
    campaign = PrinterOperationCampaign.objects.select_related('profile', 'profile_revision', 'operator',
        'source_policy_revision').filter(pk=campaign_id).first()
    if not campaign:
        return _private(JsonResponse({'error': 'printer_campaign_not_found'}, status=404))
    try:
        page = max(1, min(int(request.GET.get('page', '1') or 1), 100000))
    except ValueError:
        return _private(JsonResponse({'error': 'page_invalid'}, status=400))
    targets = list(campaign.targets.select_related('endpoint', 'current_job').order_by('created_at', 'pk')[(page-1)*100:page*100])
    items = []
    for target in targets:
        attempts = target.attempts.select_related('job').order_by('ordinal')
        items.append({'id': str(target.pk), 'endpoint_uuid': str(target.endpoint_uuid_snapshot),
            'machine_id': target.machine_id_snapshot, 'hostname': target.hostname_snapshot, 'state': target.state,
            'reason_code': target.reason_code, 'attempts': target.materialized_count,
            'dispatched_attempts': target.dispatched_count, 'retry_count': target.retry_count,
            'next_retry_at': target.next_retry_at.isoformat() if target.next_retry_at else None,
            'current_job_id': str(target.current_job_id) if target.current_job_id else None,
            'last_result': target.last_result_snapshot,
            'history': [{'id': str(a.pk), 'ordinal': a.ordinal, 'job_id': str(a.job_uuid_snapshot or ''),
                'outcome': a.outcome, 'reason_code': a.reason_code, 'request_id': str(a.request_id),
                'created_at': a.created_at.isoformat(), 'dispatched_at': a.dispatched_at.isoformat() if a.dispatched_at else None,
                'retry_after': a.retry_after.isoformat() if a.retry_after else None, 'result': a.result_snapshot} for a in attempts]})
    return _private(JsonResponse({'campaign': _campaign_summary(campaign), 'items': items,
        'page': page, 'page_size': 100, 'total': campaign.targets.count()}))


@require_POST
@never_cache
def printer_campaign_action_view(request, campaign_id, action):
    if not _actor_can_campaign(request.user):
        return _denied()
    try:
        data = _body(request)
        campaign = control_printer_campaign(request.user, campaign_id, action, data.get('reason'))
        return _private(JsonResponse({'campaign': _campaign_summary(campaign)}))
    except PermissionDenied:
        return _denied()
    except (PrinterCampaignError, ValueError) as exc:
        return _error(exc)


@require_POST
@never_cache
def printer_campaign_target_verify_view(request, campaign_id, target_id):
    if not _actor_can_campaign(request.user, read=True):
        return _denied()
    try:
        data = _body(request)
        job = queue_campaign_verification(request.user, campaign_id, target_id, data.get('request_id'))
        return _private(JsonResponse({'job_id': str(job.pk), 'status': job.status,
            'operation': 'verify', 'read_only': True}, status=202))
    except PermissionDenied:
        return _denied()
    except (PrinterCampaignError, ValueError) as exc:
        return _error(exc)
