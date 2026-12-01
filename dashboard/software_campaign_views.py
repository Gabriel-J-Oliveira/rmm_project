"""Operator APIs for bounded software deployment campaigns."""
import json
import hashlib
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from agents.models import AgentMachine, SoftwareDeploymentAttempt, SoftwareDeploymentCampaign
from agents.software_campaign_models import SoftwareDeploymentTarget
from agents.software_deployment_campaigns import (
    SoftwareCampaignError, SoftwareCampaignRequest, _preflight_snapshot_sha256, change_software_campaign,
    create_authorized_software_campaign, preview_software_deployment,
)
from config.authz import is_nightowl_technical_user


MAX_BODY = 1024 * 1024
PREFLIGHT_SALT = 'nightowl.software-campaign-preflight.v1'


def _allowed(request, permission='agents.execute_softwarepackageoperation'):
    user = request.user
    return bool(user.is_authenticated and user.is_active and is_nightowl_technical_user(user)
                and (user.is_superuser or user.has_perm(permission)))


def _json(request):
    if len(request.body) > MAX_BODY:
        raise SoftwareCampaignError('request_too_large', 413)
    try:
        value = json.loads(request.body or b'{}')
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise SoftwareCampaignError('invalid_json') from None
    if not isinstance(value, dict):
        raise SoftwareCampaignError('invalid_request')
    return value


def _error(exc):
    return JsonResponse({'error': getattr(exc, 'code', 'campaign_request_failed')},
                        status=getattr(exc, 'status', 400))


def _campaign_data(campaign, *, counts=None, target_count=None):
    counts = counts if counts is not None else _state_counts(campaign.targets.all())
    return {
        'id': str(campaign.pk), 'state': campaign.state, 'operation': campaign.operation,
        'package': campaign.package_snapshot, 'target_count': target_count if target_count is not None else campaign.targets.count(),
        'created_at': campaign.created_at.isoformat(), 'scheduled_at': campaign.scheduled_at.isoformat(),
        'finished_at': campaign.finished_at.isoformat() if campaign.finished_at else None,
        'concurrency_limit': campaign.concurrency_limit, 'summary': counts,
    }


def _state_counts(queryset):
    from django.db.models import Count
    return {row['state']: row['count'] for row in queryset.values('state').annotate(count=Count('pk'))}


def _preflight_digest(data):
    body = {
        'actor': str(data.get('actor_id') or ''),
        'package_id': str(data.get('package_id') or ''), 'operation': str(data.get('operation') or ''),
        'endpoint_ids': sorted(str(value) for value in (data.get('endpoint_ids') or [])),
        'scheduled_at': str(data.get('scheduled_at') or 'immediate'),
        'timezone': str(data.get('timezone') or ''), 'concurrency_limit': data.get('concurrency_limit'),
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


@require_GET
@never_cache
def software_campaign_endpoints(request):
    if not _allowed(request, 'agents.execute_softwarepackageoperation'):
        return JsonResponse({'error': 'forbidden'}, status=403)
    query = str(request.GET.get('q', '')).strip()[:120]
    try:
        page = max(1, min(int(request.GET.get('page', '1') or 1), 100000))
    except ValueError:
        return JsonResponse({'error': 'page_invalid'}, status=400)
    rows = AgentMachine.objects.filter(is_active=True)
    if query:
        from django.db.models import Q
        rows = rows.filter(Q(hostname__icontains=query) | Q(machine_id__icontains=query))
    total = rows.count()
    items = list(rows.order_by('hostname', 'pk').values('id', 'hostname', 'machine_id', 'status')[(page - 1) * 50:page * 50])
    return JsonResponse({'items': [{'id': str(item['id']), 'hostname': item['hostname'],
        'machine_id': item['machine_id'], 'status': item['status']} for item in items],
        'page': page, 'page_size': 50, 'total': total})


@require_POST
@never_cache
def software_campaign_preview(request):
    if not _allowed(request, 'agents.execute_softwarepackageoperation'):
        return JsonResponse({'error': 'forbidden'}, status=403)
    try:
        data = _json(request)
        result = preview_software_deployment(request.user, package_id=data.get('package_id'),
            operation=data.get('operation'), endpoint_ids=data.get('endpoint_ids'),
            scheduled_at=data.get('scheduled_at'), timezone_name=data.get('timezone'),
            concurrency_limit=data.get('concurrency_limit'))
        result['preflight_snapshot_sha256'] = _preflight_snapshot_sha256(result)
        result['preflight_token'] = signing.dumps({'actor_id': str(request.user.pk),
            'digest': _preflight_digest({**data, 'actor_id': request.user.pk}),
            'snapshot_sha256': result['preflight_snapshot_sha256']}, salt=PREFLIGHT_SALT)
        return JsonResponse(result)
    except (SoftwareCampaignError, PermissionDenied) as exc:
        return _error(exc) if isinstance(exc, SoftwareCampaignError) else JsonResponse({'error': 'forbidden'}, status=403)


@require_POST
@never_cache
def software_campaign_create(request):
    if not _allowed(request, 'agents.execute_softwarepackageoperation'):
        return JsonResponse({'error': 'forbidden'}, status=403)
    try:
        data = _json(request)
        token = data.get('preflight_token')
        try:
            signed = signing.loads(str(token or ''), salt=PREFLIGHT_SALT, max_age=900)
        except signing.BadSignature:
            raise SoftwareCampaignError('campaign_preflight_required', 409) from None
        if (signed.get('actor_id') != str(request.user.pk)
                or signed.get('digest') != _preflight_digest({**data, 'actor_id': request.user.pk})
                or signed.get('snapshot_sha256') != data.get('preflight_snapshot_sha256')):
            raise SoftwareCampaignError('campaign_preflight_mismatch', 409)
        campaign, created = create_authorized_software_campaign(request.user, SoftwareCampaignRequest(
            request_id=data.get('request_id'), package_id=data.get('package_id'),
            operation=data.get('operation'), endpoint_ids=tuple(data.get('endpoint_ids') or ()),
            scheduled_at=data.get('scheduled_at'), timezone_name=data.get('timezone'),
            concurrency_limit=data.get('concurrency_limit'), confirmation=data.get('confirmation') is True,
            reason=data.get('reason') or '', preflight_snapshot_sha256=signed['snapshot_sha256'],
        ))
        return JsonResponse({'created': created, 'campaign': _campaign_data(campaign)}, status=201 if created else 200)
    except (SoftwareCampaignError, PermissionDenied) as exc:
        return _error(exc) if isinstance(exc, SoftwareCampaignError) else JsonResponse({'error': 'forbidden'}, status=403)


@require_GET
@never_cache
def software_campaign_list(request):
    if not _allowed(request):
        return JsonResponse({'error': 'forbidden'}, status=403)
    try:
        page = max(1, min(int(request.GET.get('page', '1') or 1), 100000))
    except ValueError:
        return JsonResponse({'error': 'page_invalid'}, status=400)
    from django.db.models import Count
    qs = SoftwareDeploymentCampaign.objects.annotate(_target_count=Count('targets')).order_by('-created_at')
    total = qs.count()
    rows = list(qs[(page - 1) * 25:page * 25])
    row_ids = [row.pk for row in rows]
    state_rows = SoftwareDeploymentTarget.objects.filter(campaign_id__in=row_ids).values(
        'campaign_id', 'state').annotate(count=Count('pk'))
    counts_by_campaign = {}
    for item in state_rows:
        counts_by_campaign.setdefault(item['campaign_id'], {})[item['state']] = item['count']
    return JsonResponse({'items': [_campaign_data(row, counts=counts_by_campaign.get(row.pk, {}),
        target_count=row._target_count) for row in rows], 'page': page, 'page_size': 25, 'total': total})


@require_GET
@never_cache
def software_campaign_detail(request, campaign_id):
    if not _allowed(request):
        return JsonResponse({'error': 'forbidden'}, status=403)
    campaign = SoftwareDeploymentCampaign.objects.filter(pk=campaign_id).first()
    if not campaign:
        return JsonResponse({'error': 'campaign_not_found'}, status=404)
    try:
        page = max(1, min(int(request.GET.get('page', '1') or 1), 100000))
    except ValueError:
        page = 1
    from django.db.models import Prefetch
    targets_qs = campaign.targets.select_related('endpoint', 'current_job').prefetch_related(
        Prefetch('attempts', queryset=SoftwareDeploymentAttempt.objects.order_by('ordinal'))
    ).order_by('created_at', 'pk')
    total = targets_qs.count()
    items = []
    for target in targets_qs[(page - 1) * 50:page * 50]:
        attempts = [{
            'ordinal': attempt.ordinal, 'request_id': str(attempt.request_id),
            'job_id': str(attempt.job_uuid_snapshot) if attempt.job_uuid_snapshot else None,
            'outcome': attempt.outcome, 'reason_code': attempt.reason_code,
            'created_at': attempt.created_at.isoformat(), 'dispatched_at': attempt.dispatched_at.isoformat() if attempt.dispatched_at else None,
            'reconciled_at': attempt.reconciled_at.isoformat() if attempt.reconciled_at else None,
            'result': attempt.result_snapshot,
        } for attempt in target.attempts.all()]
        items.append({'id': str(target.pk), 'endpoint_uuid': str(target.endpoint_uuid_snapshot),
            'machine_id': target.machine_id_snapshot, 'hostname': target.hostname_snapshot,
            'state': target.state, 'reason_code': target.reason_code, 'reason': target.reason_message,
            'attempt_count': target.attempt_count, 'retry_count': target.retry_count,
            'next_retry_at': target.next_retry_at.isoformat() if target.next_retry_at else None,
            'updated_at': target.updated_at.isoformat(), 'attempts': attempts})
    return JsonResponse({'campaign': _campaign_data(campaign), 'counts': _state_counts(targets_qs),
                         'targets': items, 'page': page, 'page_size': 50, 'total': total})


@require_POST
@never_cache
def software_campaign_action(request, campaign_id, action):
    if not _allowed(request, 'agents.execute_softwarepackageoperation'):
        return JsonResponse({'error': 'forbidden'}, status=403)
    try:
        data = _json(request)
        campaign = change_software_campaign(request.user, campaign_id, action, data.get('reason'))
        return JsonResponse({'campaign': _campaign_data(campaign)})
    except (SoftwareCampaignError, PermissionDenied) as exc:
        return _error(exc) if isinstance(exc, SoftwareCampaignError) else JsonResponse({'error': 'forbidden'}, status=403)
