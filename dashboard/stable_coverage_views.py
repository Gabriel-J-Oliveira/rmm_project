"""Read-only APIs for the persisted Stable coverage projection."""
from collections import Counter
from uuid import UUID

from django.core.paginator import Paginator
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from agents.models import AgentRolloutCoverageRound, AgentRolloutTarget
from dashboard.fleet_views import authorized
from dashboard.stable_coverage import (
    CATEGORIES, attempt_history, coverage_projection, release_catalog, release_options,
    release_campaigns, summarize,
)


PERMISSION = 'agents.view_agentrolloutcampaign'
PAGE_SIZE_DEFAULT = 25
PAGE_SIZE_MAX = 100


def _date(value):
    return value.isoformat() if value else None


def _selected_release(request):
    current_id, options = release_options()
    selected = request.GET.get('release') or (str(current_id) if current_id else '')
    try:
        selected_id = UUID(selected) if selected else None
    except (TypeError, ValueError, AttributeError):
        return None, options, JsonResponse({'error': 'invalid_release'}, status=400)
    if selected_id and not any(option['id'] == selected_id for option in options):
        return None, options, JsonResponse({'error': 'release_not_found'}, status=404)
    return selected_id, options, None


def _page(request):
    try:
        number = int(request.GET.get('page', '1'))
        size = int(request.GET.get('page_size', str(PAGE_SIZE_DEFAULT)))
    except (TypeError, ValueError):
        return None, None, JsonResponse({'error': 'invalid_pagination'}, status=400)
    if number < 1 or not 1 <= size <= PAGE_SIZE_MAX:
        return None, None, JsonResponse({'error': 'invalid_pagination'}, status=400)
    return number, size, None


@never_cache
@require_GET
def stable_coverage_data(request):
    if not authorized(request, PERMISSION):
        return JsonResponse({'error': 'forbidden'}, status=403)
    release_id, options, error = _selected_release(request)
    if error:
        return error
    page_number, page_size, error = _page(request)
    if error:
        return error
    if release_id is None:
        return JsonResponse({
            'release': None, 'releases': _option_payload(options), 'summary': summarize([]),
            'scope': 'observed_only', 'last_evaluated_at': None, 'campaign': None,
            'items': [], 'pagination': {'page': 1, 'page_size': page_size, 'total': 0, 'pages': 0},
            'filters': {'states': list(CATEGORIES), 'reasons': [], 'versions': []},
        })

    rows, original, active, last_evaluated = coverage_projection(release_id, timezone.now())
    summary = summarize(rows)
    reason_counts = Counter(row['reason'] for row in rows if row['reason'])
    versions = sorted({value for row in rows for value in (row['observed_version'], row['current_version']) if value})
    filtered = rows
    state = request.GET.get('state', '')
    reason = request.GET.get('reason', '')
    version = request.GET.get('version', '').strip().casefold()
    heartbeat = request.GET.get('heartbeat', '')
    if state:
        if state not in CATEGORIES:
            return JsonResponse({'error': 'invalid_state'}, status=400)
        filtered = [row for row in filtered if row['category'] == state]
    if reason:
        filtered = [row for row in filtered if row['reason'] == reason]
    if version:
        filtered = [row for row in filtered if version in (row['current_version'] or '').casefold()
                    or version in (row['observed_version'] or '').casefold()]
    if heartbeat:
        if heartbeat not in {'online', 'offline', 'stale', 'unknown'}:
            return JsonResponse({'error': 'invalid_heartbeat'}, status=400)
        filtered = [row for row in filtered if row['heartbeat'] == heartbeat]
    query = request.GET.get('q', '').strip().casefold()
    if query:
        filtered = [row for row in filtered if query in row['hostname'].casefold()
                    or query in str(row['id']).casefold()]
    paginator = Paginator(filtered, page_size)
    page = paginator.get_page(page_number)
    release = next(option for option in options if option['id'] == release_id)
    campaign = original or active
    return JsonResponse({
        'release': _option_payload([release])[0], 'releases': _option_payload(options),
        'summary': summary, 'scope': 'observed_only', 'last_evaluated_at': _date(last_evaluated),
        'campaign': _campaign_payload(campaign), 'active_campaign': _campaign_payload(active),
        'items': [_row_payload(row) for row in page.object_list],
        'pagination': {'page': page.number, 'page_size': page_size, 'total': paginator.count,
                       'pages': paginator.num_pages if paginator.count else 0},
        'filters': {'states': list(CATEGORIES), 'reasons': [
            {'code': key, 'count': count} for key, count in sorted(reason_counts.items())
        ], 'versions': versions, 'selected': {'state': state, 'reason': reason,
                                               'version': request.GET.get('version', ''),
                                               'heartbeat': heartbeat, 'q': request.GET.get('q', '')}},
    })


def _option_payload(options):
    return [{**item, 'id': str(item['id'])} for item in options]


def _campaign_payload(campaign):
    if not campaign:
        return None
    return {'id': str(campaign['id']), 'state': campaign['state'],
            'updated_at': _date(campaign['updated_at']), 'total': campaign['total_candidates'],
            'eligible': campaign['eligible_count']}


def _row_payload(row):
    return {'id': str(row['id']), 'target_id': str(row['target_id']) if row['target_id'] else None,
            'campaign_id': str(row['campaign_id']) if row['campaign_id'] else None,
            'hostname': row['hostname'], 'observed_version': row['observed_version'] or '',
            'current_version': row['current_version'], 'state': row['category'],
            'reason': row['reason'], 'heartbeat': row['heartbeat'],
            'last_seen_at': _date(row['last_seen_at']), 'attempt_number': row['attempt_number'],
            'retry_after': _date(row['retry_after'])}


@never_cache
@require_GET
def stable_coverage_rounds(request, release_id):
    if not authorized(request, PERMISSION):
        return JsonResponse({'error': 'forbidden'}, status=403)
    if not release_catalog().filter(pk=release_id).exists():
        return JsonResponse({'error': 'release_not_found'}, status=404)
    page_number, page_size, error = _page(request)
    if error:
        return error
    rounds = AgentRolloutCoverageRound.objects.filter(campaign__in=release_campaigns(release_id)).select_related(
        'campaign', 'execution_campaign',
    ).order_by('-sequence', '-evaluated_at', 'pk')
    paginator = Paginator(rounds, page_size)
    page = paginator.get_page(page_number)
    items = [{
        'id': str(row.pk), 'sequence': row.sequence, 'purpose': row.purpose, 'state': row.state,
        'evaluated_at': _date(row.evaluated_at), 'cohort_hash': row.cohort_hash,
        'total': row.total_candidates, 'eligible': row.eligible_count,
        'excluded': row.excluded_count, 'already_current': row.already_current_count,
        'reasons': {str(key): value for key, value in row.reason_summary.items()
                    if isinstance(key, str) and type(value) is int},
        'original_campaign_id': str(row.campaign_id),
        'execution_campaign': ({'id': str(row.execution_campaign_id),
                                'state': row.execution_campaign.state}
                               if row.execution_campaign_id else None),
    } for row in page.object_list]
    return JsonResponse({'items': items, 'pagination': {'page': page.number, 'page_size': page_size,
                                                        'total': paginator.count, 'pages': paginator.num_pages}})


@never_cache
@require_GET
def stable_coverage_attempts(request, release_id, target_id):
    if not authorized(request, PERMISSION):
        return JsonResponse({'error': 'forbidden'}, status=403)
    if not release_catalog().filter(pk=release_id).exists():
        return JsonResponse({'error': 'release_not_found'}, status=404)
    target = AgentRolloutTarget.objects.filter(
        pk=target_id, campaign__in=release_campaigns(release_id), eligibility_at_selection=True,
    ).first()
    if target is None:
        return JsonResponse({'error': 'target_not_found'}, status=404)
    return JsonResponse({'target_id': str(target.pk), 'endpoint_id': str(target.endpoint_id),
                         'items': attempt_history(target)})
