"""Authenticated, CSRF-protected UI API. No endpoint-supplied commands."""
import json
import uuid
from django.contrib.auth.decorators import login_required
from django.conf import settings
from django.http import JsonResponse
from django.utils import timezone
from django.db.models import Case, CharField, F, OuterRef, Subquery, When
from django.core.exceptions import ObjectDoesNotExist
from django.views.decorators.http import require_http_methods
from agents.automation import (ALLOWED, authorize, save_definition, control_definition,
                               cancel_occurrence, QUARANTINE, ACTIVE, endpoint_identity,
                               known_v2, online, validate_payload)
from agents.models import (AgentMachine, AutomationDefinition, AutomationOccurrence,
                           AutomationSchedulerHealth, AuditEvent, IntelligentExecutionPolicy,
                           IntelligentExecutionPolicyRevision)
from agents.telemetry_persisted_analysis import (
    _health_snapshot, recover_telemetry_analysis_scheduler)


def definition_row(item):
    return {'id':str(item.pk),'revision':item.revision,'state':item.state,'name':item.name,
        'job_type':item.job_type,'payload':item.payload,'endpoint_ids':[t['id'] for t in item.targets],
        'targets':item.targets,'schedule':item.schedule,'timezone':item.timezone_name,
        'starts_at':item.starts_at.isoformat(),'ends_at':item.ends_at.isoformat() if item.ends_at else None,
        'validity_seconds':item.validity_seconds,'offline_policy':item.offline_policy,
        'next_due_at':item.next_due_at.isoformat() if item.next_due_at else None,
        'retry_count':item.retry_count,'last_error':item.last_error,
        'latest_occurrence_at':getattr(item,'latest_occurrence_at',None).isoformat() if getattr(item,'latest_occurrence_at',None) else None,
        'latest_occurrence_status':getattr(item,'latest_occurrence_status',None),
        'latest_occurrence_reason':getattr(item,'latest_occurrence_reason',None),
        'latest_occurrence_endpoint':getattr(item,'latest_occurrence_endpoint',None)}


@login_required
@require_http_methods(['GET','POST'])
def automations(request, definition_id=None):
    try:
        authorize(request.user)
        if definition_id and IntelligentExecutionPolicy.objects.filter(automation_definition_id=definition_id).exists():
            return JsonResponse({'error': 'not_found'}, status=404)
        if request.method=='GET':
            authorize(request.user,'view_agentjob')
            latest=AutomationOccurrence.objects.filter(definition_id=OuterRef('pk')).order_by('-scheduled_for','-created_at')
            definitions=AutomationDefinition.objects.filter(intelligent_policy__isnull=True).annotate(
                latest_occurrence_at=Subquery(latest.values('scheduled_for')[:1]),
                latest_occurrence_status=Subquery(latest.annotate(display_status=Case(
                    When(job__isnull=False,then=F('job__status')),
                    default=F('status'),output_field=CharField())).values('display_status')[:1]),
                latest_occurrence_reason=Subquery(latest.annotate(display_reason=Case(
                    When(job__isnull=True,then=F('reason')),
                    When(job__error_code='',then=F('reason')),
                    default=F('job__error_code'),output_field=CharField())).values('display_reason')[:1]),
                latest_occurrence_endpoint=Subquery(latest.values('endpoint__hostname')[:1]),
            ).order_by('-created_at')[:200]
            occurrences=AutomationOccurrence.objects.filter(
                definition__intelligent_policy__isnull=True).select_related('job','endpoint').order_by('-scheduled_for')
            if definition_id:
                occurrences=occurrences.filter(definition_id=definition_id)
            items=[]
            for occurrence in occurrences[:200]:
                job=occurrence.job
                items.append({'id':str(occurrence.pk),'definition_id':str(occurrence.definition_id),
                    'revision':occurrence.revision,'scheduled_for':occurrence.scheduled_for.isoformat(),
                    'expires_at':occurrence.expires_at.isoformat(),'hostname':occurrence.endpoint.hostname,
                    'status':job.status if job else occurrence.status,'reason':job.error_code if job else occurrence.reason,
                    'job_id':str(job.pk) if job else None,'snapshot':occurrence.snapshot})
            health=AutomationSchedulerHealth.objects.filter(key='jobs').first()
            response=JsonResponse({'definitions':[definition_row(x) for x in definitions], 'occurrences':items,
                'health':{'last_success_at':health.last_success_at.isoformat() if health and health.last_success_at else None,
                          'stale':not health or not health.last_success_at or (timezone.now()-health.last_success_at).total_seconds()>120,
                          'failed':health.failed if health else 0},
                'job_types':list(ALLOWED),'limit':200,
                'enabled':getattr(settings,'NIGHTOWL_JOB_AUTOMATIONS_ENABLED',False)})
            response['Cache-Control']='no-store'
            return response
        if len(request.body)>32768:
            return JsonResponse({'error':'request_too_large'},status=400)
        data=json.loads(request.body)
        if not isinstance(data,dict):
            raise ValueError('invalid_request')
        if definition_id and 'action' in data:
            if set(data)-{'action','revision','request_id'}:
                raise ValueError('invalid_request')
            item=control_definition(request.user,definition_id,data.get('action'),data.get('revision'),request_id=data.get('request_id'))
        else:
            revision=data.pop('revision',None)
            item=save_definition(request.user,data,definition_id,revision)
        return JsonResponse({'definition':definition_row(item)},status=200 if definition_id else 201)
    except PermissionError:
        return JsonResponse({'error':'forbidden'},status=403)
    except (AutomationDefinition.DoesNotExist,AutomationOccurrence.DoesNotExist):
        return JsonResponse({'error':'not_found'},status=404)
    except (ValueError,TypeError) as error:
        code=str(error) if type(error) is ValueError and str(error).replace('_','').isalnum() else 'invalid_request'
        return JsonResponse({'error':code},status=409 if code=='revision_conflict' else 400)


def _endpoint_policy_reason(user, definition, endpoint, target):
    """Return safe action eligibility for one assigned identity snapshot."""
    try:
        authorize(user, 'execute_automation')
        authorize(user, 'add_agentjob')
    except PermissionError:
        return 'permission_required'
    try:
        endpoint_identity(endpoint, target)
    except ValueError as error:
        return str(error)
    if definition.state != 'active':
        return 'policy_not_active'
    if not known_v2(endpoint):
        return 'jobs_v2_capability_unconfirmed'
    try:
        validate_payload(definition.job_type, definition.payload)
    except ValueError as error:
        return str(error)
    now = timezone.now()
    if not online(endpoint, now) and definition.offline_policy != 'wait':
        return 'endpoint_offline'
    if endpoint.jobs.filter(status__in=ACTIVE).exists():
        return 'overlap_blocked'
    return ''


def _endpoint_occurrence_row(occurrence):
    job = occurrence.job
    return {
        'id': str(occurrence.pk),
        'scheduled_for': occurrence.scheduled_for.isoformat(),
        'created_at': occurrence.created_at.isoformat(),
        'expires_at': occurrence.expires_at.isoformat(),
        'status': job.status if job else occurrence.status,
        'reason': (job.error_code or occurrence.reason) if job else occurrence.reason,
        'started_at': job.started_at.isoformat() if job and job.started_at else None,
        'finished_at': job.finished_at.isoformat() if job and job.finished_at else None,
        'job_id': str(job.pk) if job else None,
    }


@login_required
@require_http_methods(['GET'])
def endpoint_policies(request, endpoint_id):
    """Expose only policies whose stored target UUID is this endpoint UUID."""
    try:
        authorize(request.user)
        authorize(request.user, 'view_agentmachine')
        authorize(request.user, 'view_agentjob')
    except PermissionError:
        return JsonResponse({'error': 'forbidden'}, status=403)
    try:
        endpoint = AgentMachine.objects.get(pk=endpoint_id)
    except AgentMachine.DoesNotExist:
        return JsonResponse({'error': 'not_found'}, status=404)

    definitions = []
    # Match the persisted assignment snapshot by UUID, never by hostname.
    for definition in AutomationDefinition.objects.filter(
            intelligent_policy__isnull=True).order_by('-updated_at').iterator(chunk_size=200):
        snapshots = definition.targets if isinstance(definition.targets, list) else []
        matches = [target for target in snapshots if isinstance(target, dict) and target.get('id') == str(endpoint.pk)]
        if len(matches) != 1:
            continue
        target = matches[0]
        reason = _endpoint_policy_reason(request.user, definition, endpoint, target)
        rows = AutomationOccurrence.objects.filter(definition=definition, endpoint=endpoint).select_related('job').order_by('-scheduled_for', '-created_at')[:10]
        definitions.append({
            'id': str(definition.pk),
            'revision': definition.revision,
            'name': definition.name,
            'job_type': definition.job_type,
            'state': definition.state,
            'schedule': definition.schedule,
            'timezone': definition.timezone_name,
            'next_due_at': definition.next_due_at.isoformat() if definition.next_due_at else None,
            'last_error': definition.last_error or '',
            'can_run_now': not reason,
            'run_block_reason': reason,
            'history': [_endpoint_occurrence_row(row) for row in rows],
        })
    response = JsonResponse({
        'endpoint': {'id': str(endpoint.pk), 'machine_id': endpoint.machine_id, 'hostname': endpoint.hostname},
        'policies': definitions,
        'scheduler_enabled': bool(getattr(settings, 'NIGHTOWL_JOB_AUTOMATIONS_ENABLED', False)),
    })
    response['Cache-Control'] = 'no-store'
    return response


@login_required
@require_http_methods(['POST'])
def endpoint_policy_run(request, endpoint_id, definition_id):
    """Explicitly materialize a single assigned endpoint, never the fleet."""
    if len(request.body) > 4096:
        return JsonResponse({'error': 'request_too_large'}, status=400)
    try:
        authorize(request.user)
        authorize(request.user, 'view_agentmachine')
        authorize(request.user, 'view_agentjob')
        data = json.loads(request.body)
        if not isinstance(data, dict) or set(data) != {'revision', 'request_id'}:
            raise ValueError('invalid_request')
        endpoint = AgentMachine.objects.get(pk=endpoint_id)
        definition = control_definition(
            request.user, definition_id, 'run_now_endpoint', data.get('revision'),
            request_id=data.get('request_id'), endpoint_id=endpoint.pk)
        invocation_key = str(uuid.UUID(data['request_id']))
        occurrence_id = uuid.uuid5(definition.pk, invocation_key + str(endpoint.pk))
        occurrence = AutomationOccurrence.objects.select_related('job').get(
            pk=occurrence_id, definition=definition, endpoint=endpoint)
        response = JsonResponse({
            'endpoint': {'id': str(endpoint.pk), 'machine_id': endpoint.machine_id, 'hostname': endpoint.hostname},
            'policy': {'id': str(definition.pk), 'revision': definition.revision, 'name': definition.name,
                       'job_type': definition.job_type},
            'occurrence': _endpoint_occurrence_row(occurrence),
            'scheduler_enabled': bool(getattr(settings, 'NIGHTOWL_JOB_AUTOMATIONS_ENABLED', False)),
        }, status=200 if not occurrence.job_id else 202)
        response['Cache-Control'] = 'no-store'
        return response
    except PermissionError:
        return JsonResponse({'error': 'forbidden'}, status=403)
    except (AgentMachine.DoesNotExist, AutomationDefinition.DoesNotExist, AutomationOccurrence.DoesNotExist):
        return JsonResponse({'error': 'not_found'}, status=404)
    except (ValueError, TypeError, json.JSONDecodeError) as error:
        code = str(error) if type(error) is ValueError and str(error).replace('_', '').isalnum() else 'invalid_request'
        return JsonResponse({'error': code}, status=409 if code in (
            'revision_conflict', 'definition_not_active', 'endpoint_not_assigned',
            'endpoint_identity_unavailable', 'endpoint_identity_changed') else 400)


@login_required
@require_http_methods(['POST'])
def occurrence_cancel(request, occurrence_id):
    try:
        if not cancel_occurrence(request.user,occurrence_id):
            return JsonResponse({'error':'already_dispatched_or_final'},status=409)
        return JsonResponse({'status':'cancelled'})
    except PermissionError:
        return JsonResponse({'error':'forbidden'},status=403)
    except AutomationOccurrence.DoesNotExist:
        return JsonResponse({'error':'not_found'},status=404)


@login_required
@require_http_methods(['GET'])
def targets(request):
    try:
        authorize(request.user)
    except PermissionError:
        return JsonResponse({'error':'forbidden'},status=403)
    query=AgentMachine.objects.exclude(machine_id='').order_by('hostname')
    if request.GET.get('q'):
        query=query.filter(hostname__icontains=request.GET['q'][:100])
    rows=[{'id':str(e.pk),'hostname':e.hostname,'domain':e.domain,'machine_id':e.machine_id} for e in query[:500]
          if not e.has_terminal_lifecycle and e.hostname.upper().split('.')[0] not in QUARANTINE]
    response=JsonResponse({'endpoints':rows,'limit':500})
    response['Cache-Control']='no-store'
    return response


def _policy_occurrence_row(occurrence):
    job = occurrence.job
    snapshot = occurrence.snapshot if isinstance(occurrence.snapshot, dict) else {}
    policy_snapshot = snapshot.get('policy_snapshot') if isinstance(snapshot.get('policy_snapshot'), dict) else {}
    printer_campaign = None
    try:
        target = occurrence.printer_campaign_target
    except ObjectDoesNotExist:
        target = None
    if target:
        printer_campaign = {'campaign_id': str(target.campaign_id), 'target_id': str(target.pk),
            'state': target.state, 'reason': target.reason_code,
            'attempts': target.attempts.count()}
    return {
        'id': str(occurrence.pk), 'revision': occurrence.revision,
        'policy_name': policy_snapshot.get('name') or occurrence.definition.name,
        'timezone': policy_snapshot.get('timezone') or occurrence.snapshot.get('timezone', 'UTC'),
        'scheduled_for': occurrence.scheduled_for.isoformat(),
        'expires_at': occurrence.expires_at.isoformat(),
        'created_at': occurrence.created_at.isoformat(),
        'endpoint_id': str(occurrence.endpoint_id), 'hostname': occurrence.endpoint.hostname,
        'status': job.status if job else occurrence.status,
        'reason': (job.error_code or occurrence.reason) if job else occurrence.reason,
        'job_id': str(job.pk) if job else None,
        'evaluation': snapshot.get('policy_evaluation', {}),
        'evaluation_history': snapshot.get('policy_evaluation_history', []),
        'printer_campaign': printer_campaign,
    }


def _policy_row(policy, revision=None):
    definition = policy.automation_definition
    revision = revision or policy.revisions.order_by('-revision').first()
    if not revision:
        return None
    return {
        'id': str(policy.pk), 'definition_id': str(definition.pk), 'name': revision.name_snapshot,
        'description': revision.description_snapshot, 'state': definition.state,
        'revision': revision.revision, 'trigger': revision.trigger,
        'action_id': revision.action_id, 'action_version': revision.action_version,
        'parameters': revision.parameters, 'targets': revision.scope_snapshot,
        'endpoint_ids': [target['id'] for target in revision.scope_snapshot],
        'scope_spec': revision.scope_spec or None,
        'schedule': revision.schedule_snapshot, 'timezone': revision.timezone_name,
        'starts_at': revision.starts_at.isoformat(),
        'ends_at': revision.ends_at.isoformat() if revision.ends_at else None,
        'window_seconds': revision.window_seconds, 'conditions': revision.conditions,
        'concurrency_limit': revision.concurrency_limit,
        'offline_policy': revision.offline_policy,
        'condition_handling': revision.condition_handling,
        'next_due_at': definition.next_due_at.isoformat() if definition.next_due_at else None,
        'snapshot_sha256': revision.snapshot_sha256,
    }


@login_required
@require_http_methods(['GET'])
def intelligent_policy_signals(request):
    from agents.execution_policies import serialize_signals
    try:
        authorize(request.user, 'view_intelligentexecutionpolicy')
    except PermissionError:
        return JsonResponse({'error': 'forbidden'}, status=403)
    response = JsonResponse({'signals': serialize_signals(), 'catalog_version': 1,
                             'read_only': True})
    response['Cache-Control'] = 'no-store'
    return response


@login_required
@require_http_methods(['GET'])
def intelligent_policy_scope_catalog(request):
    try:
        authorize(request.user, 'view_intelligentexecutionpolicy')
        from agents.ad_policy_scopes import serialize_scope_catalog
        data = serialize_scope_catalog()
        data['can_manage_bindings'] = request.user.has_perm('agents.manage_adcomputerscopebinding')
    except PermissionError:
        return JsonResponse({'error': 'forbidden'}, status=403)
    except ValueError as error:
        code = str(error) if str(error).startswith('ad_scope_') else 'ad_scope_unavailable'
        return JsonResponse({'error': code}, status=409)
    response = JsonResponse(data)
    response['Cache-Control'] = 'no-store'
    return response


@login_required
@require_http_methods(['POST'])
def intelligent_policy_scope_binding(request):
    if len(request.body) > 8192:
        return JsonResponse({'error': 'request_too_large'}, status=400)
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError('invalid_request')
        action = data.get('action', 'bind')
        if action == 'bind' and set(data) == {
                'action', 'endpoint_id', 'machine_id', 'object_guid', 'object_sid', 'reason',
                'confirmed', 'replace_binding_ids'}:
            from agents.ad_policy_scopes import bind_ad_computer
            binding = bind_ad_computer(request.user, endpoint_id=data['endpoint_id'],
                machine_id=data['machine_id'], object_guid=data['object_guid'],
                object_sid=data['object_sid'], reason=data['reason'],
                confirmed=data['confirmed'], replace_binding_ids=data['replace_binding_ids'])
            return JsonResponse({'binding_id': str(binding.pk), 'active': binding.active}, status=201)
        if action == 'unbind' and set(data) == {'action', 'binding_id', 'reason'}:
            from agents.ad_policy_scopes import unbind_ad_computer
            binding = unbind_ad_computer(request.user, binding_id=data['binding_id'], reason=data['reason'])
            return JsonResponse({'binding_id': str(binding.pk), 'active': binding.active})
        raise ValueError('invalid_request')
    except PermissionError:
        return JsonResponse({'error': 'forbidden'}, status=403)
    except (ValueError, TypeError, json.JSONDecodeError) as error:
        code = str(error) if type(error) is ValueError and str(error).replace('_', '').isalnum() else 'invalid_request'
        return JsonResponse({'error': code}, status=409 if code.startswith('ad_scope_') else 400)


@login_required
@require_http_methods(['GET', 'POST'])
def intelligent_policies(request, policy_id=None):
    from agents.execution_policies import (
        control_execution_policy, preview_execution_policy, save_execution_policy)
    try:
        if request.method == 'GET':
            authorize(request.user, 'view_intelligentexecutionpolicy')
            page = max(1, int(request.GET.get('page', '1')))
            page_size = min(50, max(1, int(request.GET.get('page_size', '25'))))
            query = IntelligentExecutionPolicy.objects.select_related('automation_definition')
            if policy_id:
                query = query.filter(pk=policy_id)
            total = query.count()
            page_rows = list(query.order_by('-updated_at')[
                (page - 1) * page_size:page * page_size])
            latest_revisions = {}
            for revision in IntelligentExecutionPolicyRevision.objects.filter(
                    policy_id__in=[row.pk for row in page_rows]).order_by('policy_id', '-revision'):
                latest_revisions.setdefault(revision.policy_id, revision)
            rows = [_policy_row(item, latest_revisions.get(item.pk)) for item in page_rows]
            occurrences = AutomationOccurrence.objects.filter(
                definition__intelligent_policy__isnull=False).select_related(
                    'definition', 'endpoint', 'job', 'printer_campaign_target__campaign').prefetch_related(
                    'printer_campaign_target__attempts').order_by('-scheduled_for', '-created_at')
            if policy_id:
                occurrences = occurrences.filter(definition__intelligent_policy__pk=policy_id)
            history_total = occurrences.count()
            history_page = max(1, int(request.GET.get('history_page', '1')))
            history_page_size = min(100, max(1, int(request.GET.get('history_page_size', '25'))))
            history = [_policy_occurrence_row(row) for row in occurrences[
                (history_page - 1) * history_page_size:history_page * history_page_size]]
            revisions = []
            if policy_id:
                from agents.execution_policies import serialize_policy_revision
                revisions = [serialize_policy_revision(row) for row in
                             IntelligentExecutionPolicyRevision.objects.filter(policy_id=policy_id)
                             .order_by('-revision')[:50]]
            response = JsonResponse({'policies': [row for row in rows if row],
                'pagination': {'page': page, 'page_size': page_size, 'total': total,
                               'has_next': page * page_size < total, 'has_previous': page > 1},
                'history': history,
                'history_pagination': {'page': history_page, 'page_size': history_page_size,
                                       'total': history_total,
                                       'has_next': history_page * history_page_size < history_total,
                                       'has_previous': history_page > 1},
                'revisions': revisions,
                'scheduler_enabled': bool(getattr(settings, 'NIGHTOWL_JOB_AUTOMATIONS_ENABLED', False))})
            response['Cache-Control'] = 'no-store'
            return response
        if len(request.body) > 32768:
            return JsonResponse({'error': 'request_too_large'}, status=400)
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError('invalid_request')
        if data.get('action') == 'preview':
            if set(data) != {'action', 'policy'} or not isinstance(data.get('policy'), dict):
                raise ValueError('invalid_request')
            preview = preview_execution_policy(request.user, data['policy'])
            response = JsonResponse(preview)
            response['Cache-Control'] = 'no-store'
            return response
        if data.get('action') in ('pause', 'resume', 'cancel'):
            if not policy_id or set(data) != {'action', 'revision'}:
                raise ValueError('invalid_request')
            definition = control_execution_policy(request.user, policy_id, data['action'], data['revision'])
            return JsonResponse({'state': definition.state, 'revision': definition.revision})
        expected_revision = data.pop('revision', None)
        policy, definition, revision = save_execution_policy(
            request.user, data, policy_id=policy_id, expected_revision=expected_revision)
        return JsonResponse({'policy': _policy_row(policy, revision)}, status=200 if policy_id else 201)
    except PermissionError:
        return JsonResponse({'error': 'forbidden'}, status=403)
    except (IntelligentExecutionPolicy.DoesNotExist, AutomationDefinition.DoesNotExist,
            IntelligentExecutionPolicyRevision.DoesNotExist):
        return JsonResponse({'error': 'not_found'}, status=404)
    except (ValueError, TypeError, json.JSONDecodeError) as error:
        code = str(error) if type(error) is ValueError and str(error).replace('_', '').isalnum() else 'invalid_request'
        return JsonResponse({'error': code}, status=409 if code in ('revision_conflict', 'policy_not_active') else 400)


@login_required
@require_http_methods(['POST'])
def intelligent_policy_run(request, policy_id):
    from agents.execution_policies import run_execution_policy
    if len(request.body) > 4096:
        return JsonResponse({'error': 'request_too_large'}, status=400)
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict) or set(data) != {'revision', 'request_id'}:
            raise ValueError('invalid_request')
        rows = run_execution_policy(request.user, policy_id, data['revision'], data['request_id'])
        response = JsonResponse({'occurrences': rows}, status=202)
        response['Cache-Control'] = 'no-store'
        return response
    except PermissionError:
        return JsonResponse({'error': 'forbidden'}, status=403)
    except (IntelligentExecutionPolicy.DoesNotExist, AutomationDefinition.DoesNotExist):
        return JsonResponse({'error': 'not_found'}, status=404)
    except (ValueError, TypeError, json.JSONDecodeError) as error:
        code = str(error) if type(error) is ValueError and str(error).replace('_', '').isalnum() else 'invalid_request'
        return JsonResponse({'error': code}, status=409 if code in ('revision_conflict', 'policy_not_active') else 400)


@login_required
@require_http_methods(['GET', 'POST'])
def telemetry_analysis_scheduler_health(request):
    """Read scheduler health or perform an explicitly audited manual recovery."""
    try:
        if request.method == 'GET':
            authorize(request.user, 'view_agentjob')
            health = AutomationSchedulerHealth.objects.filter(key='telemetry_analysis').first()
            data = _health_snapshot(health) if health else {
                'last_attempt_at': None, 'last_success_at': None, 'last_duration_ms': None,
                'last_attempt_status': 'not_run', 'consecutive_systemic_failures': 0,
                'processed_endpoints': 0, 'blocked_endpoints': 0,
                'review_required_endpoints': 0, 'last_failure_class': '',
                'last_failure_code': '', 'suspended': False, 'suspended_at': None,
                'suspension_reason': '', 'recovered_at': None, 'recovered_by': '',
                'recovery_reason': '',
            }
            response = JsonResponse({'health': data})
            response['Cache-Control'] = 'no-store'
            return response

        if len(request.body) > 4096:
            return JsonResponse({'error': 'request_too_large'}, status=400)
        data = json.loads(request.body)
        if not isinstance(data, dict) or set(data) != {'action', 'reason'} or data.get('action') != 'resume':
            return JsonResponse({'error': 'invalid_request'}, status=400)
        health = recover_telemetry_analysis_scheduler(request.user, data.get('reason'))
        response = JsonResponse({'health': _health_snapshot(health)})
        response['Cache-Control'] = 'no-store'
        return response
    except PermissionError:
        return JsonResponse({'error': 'forbidden'}, status=403)
    except ValueError as error:
        code = str(error) if str(error).replace('_', '').isalnum() else 'invalid_request'
        return JsonResponse({'error': code}, status=409 if code == 'scheduler_not_suspended' else 400)
