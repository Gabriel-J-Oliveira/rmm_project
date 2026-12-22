"""Explicit staff-only recovery contract; no credentials are persisted."""
import re
import uuid
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_POST, require_GET
from django.utils import timezone

from agents.models import AgentMachine, AgentJob
from dashboard.agent_recovery import (
    diagnose_agent, recover_offline_agent, recovery_heartbeat_confirmed,
    recovery_requires_reconciliation,
)
from dashboard.remote_install import InstallFailure
from dashboard.remote_install_preflight import ProbeFailure, _sanitize_remote_stderr
from dashboard.remote_install_batch_views import _body


@login_required
@csrf_protect
@require_POST
@sensitive_post_parameters('password')
@sensitive_variables('data', 'password')
def recover(request, pk):
    def response(value, status):
        result = JsonResponse(value, status=status)
        result['Cache-Control'] = 'no-store'
        return result
    if not request.is_secure() or not request.user.is_active or not (request.user.is_staff or request.user.is_superuser):
        return response({'error_code':'ACCESS_DENIED'}, 403)
    data = None
    password = None
    try:
        data = _body(request, {'username','password','restart_running'})
        username, password = data['username'], data['password']
        if (not isinstance(username, str) or not username.strip() or len(username) > 256 or not username.isprintable() or
            not isinstance(password, str) or not password or len(password) > 512 or not password.isprintable() or
            type(data['restart_running']) is not bool):
            raise InstallFailure('INVALID_REQUEST')
        machine = AgentMachine.objects.filter(pk=pk).first()
        if not machine: return response({'error_code':'ENDPOINT_NOT_FOUND'}, 404)
        result = recover_offline_agent(machine, request.user, username.strip(), password, data['restart_running'])
        return response(result, 202)
    except (InstallFailure, ProbeFailure) as exc:
        code = exc.code if isinstance(exc.code, str) and re.fullmatch(r'[A-Z0-9_]{1,64}', exc.code) else 'RECOVERY_FAILED'
        return response({'error_code':code}, 403 if code == 'HTTPS_REQUIRED' else 409)
    except Exception:
        return response({'error_code':'RECOVERY_UNAVAILABLE'}, 503)
    finally:
        if data: data.clear()
        password = None


@login_required
@csrf_protect
@require_POST
@sensitive_post_parameters('password')
@sensitive_variables('data', 'password')
def diagnose(request, pk):
    def response(value, status):
        result = JsonResponse(value, status=status)
        result['Cache-Control'] = 'no-store'
        return result
    if (not request.is_secure() or not request.user.is_active or
            not (request.user.is_staff or request.user.is_superuser)):
        return response({'error_code': 'ACCESS_DENIED'}, 403)
    data = None
    password = None
    try:
        data = _body(request, {'username', 'password'})
        username, password = data['username'], data['password']
        if (not isinstance(username, str) or not username.strip() or len(username) > 256 or not username.isprintable() or
                not isinstance(password, str) or not password or len(password) > 512 or not password.isprintable()):
            raise InstallFailure('INVALID_REQUEST')
        machine = AgentMachine.objects.filter(pk=pk).first()
        if not machine:
            return response({'error_code': 'ENDPOINT_NOT_FOUND'}, 404)
        result = diagnose_agent(machine, request.user, username.strip(), password)
        return response(result, 202)
    except (InstallFailure, ProbeFailure) as exc:
        code = exc.code if isinstance(exc.code, str) and re.fullmatch(r'[A-Z0-9_]{1,64}', exc.code) else 'AGENT_DIAGNOSTIC_FAILED'
        return response({'error_code': code}, 403 if code == 'HTTPS_REQUIRED' else 409)
    except Exception:
        return response({'error_code': 'AGENT_DIAGNOSTIC_UNAVAILABLE'}, 503)
    finally:
        if data:
            data.clear()
        password = None


@login_required
@require_GET
def recovery_status(request, pk):
    if not request.is_secure() or not request.user.is_active or not (request.user.is_staff or request.user.is_superuser):
        return JsonResponse({'error_code':'ACCESS_DENIED'}, status=403)
    machine = AgentMachine.objects.filter(pk=pk).first()
    if not machine: return JsonResponse({'error_code':'ENDPOINT_NOT_FOUND'}, status=404)
    operation_id = request.GET.get('operation_id')
    followed_operation = None
    if operation_id is not None:
        try:
            operation_id = str(uuid.UUID(operation_id))
        except (ValueError, AttributeError):
            return JsonResponse({'error_code': 'INVALID_OPERATION_ID'}, status=400)
        from dashboard.models import RemoteInstallJob
        followed_job = RemoteInstallJob.objects.filter(
            pk=operation_id, endpoint=machine,
            diagnostics__operation__in=('offline_recovery', 'agent_diagnostic', 'winrm_connectivity'),
        ).first()
        if not followed_job:
            return JsonResponse({'error_code': 'OPERATION_NOT_FOUND'}, status=404)
        followed_data = followed_job.diagnostics if isinstance(followed_job.diagnostics, dict) else {}
        followed_name = followed_data.get('operation')
        followed_operation = {
            'id': str(followed_job.pk), 'operation': followed_name,
            'status': followed_job.status if re.fullmatch(r'[A-Z_]{1,32}', followed_job.status or '') else 'UNKNOWN',
            'stage': followed_job.stage if re.fullmatch(r'[A-Z_]{1,32}', followed_job.stage or '') else 'UNKNOWN',
            'error_code': followed_job.error_code if re.fullmatch(r'[A-Z0-9_]{0,64}', followed_job.error_code or '') else '',
            'started_at': followed_job.started_at.isoformat() if followed_job.started_at else None,
            'finished_at': followed_job.finished_at.isoformat() if followed_job.finished_at else None,
            'created_at': followed_job.created_at.isoformat(),
        }
        if followed_name == 'offline_recovery':
            followed_operation.update({
                'command_executed': followed_data.get('command_executed')
                    if followed_data.get('command_executed') in (True, False, 'UNKNOWN') else None,
                'service_state': followed_data.get('service_state')
                    if followed_data.get('service_state') in ('RUNNING', 'STOPPED', 'START_PENDING', 'UNKNOWN') else None,
                'heartbeat_confirmed': (followed_data.get('heartbeat_confirmed') is True or
                    recovery_heartbeat_confirmed(machine, followed_job)),
            })
        elif followed_name == 'agent_diagnostic':
            followed_operation['diagnostic'] = (
                followed_data.get('diagnostic') if isinstance(followed_data.get('diagnostic'), dict) else None)
            raw_failure = followed_data.get('failure') if isinstance(followed_data.get('failure'), dict) else {}
            failure = {}
            for key in ('code', 'stage', 'category'):
                value = raw_failure.get(key)
                if isinstance(value, str) and re.fullmatch(r'[A-Z0-9_]{1,64}', value):
                    failure[key] = value
            exception_type = raw_failure.get('exception_type')
            if isinstance(exception_type, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_.]{0,79}', exception_type):
                failure['exception_type'] = exception_type
            exit_code = raw_failure.get('remote_exit_code')
            if type(exit_code) is int and 0 <= exit_code <= 2**31 - 1:
                failure['remote_exit_code'] = exit_code
            stderr = raw_failure.get('stderr')
            if isinstance(stderr, str):
                failure['stderr'] = _sanitize_remote_stderr(stderr)[:640]
            followed_operation['failure'] = failure or None
    job = AgentJob.objects.filter(endpoint=machine, job_type=AgentJob.TYPE_UPDATE_AGENT).order_by('-created_at').first()
    result = job.result if job and isinstance(job.result, dict) else {}
    details = result.get('details') if isinstance(result.get('details'), dict) else {}
    needs_repair = bool(job and (result.get('reason') == 'repair_required' or details.get('reason') == 'repair_required'))
    recommendation = ('AGENT_REPAIR' if machine.status == AgentMachine.STATUS_ONLINE else 'RECOVER_COMMUNICATION_OR_INTERVENTION') if needs_repair else 'NONE'
    from dashboard.models import RemoteInstallJob
    operation_query = RemoteInstallJob.objects.filter(
        endpoint=machine,
        diagnostics__operation__in=('offline_recovery', 'winrm_connectivity', 'agent_diagnostic'),
    ).select_related('requested_by').order_by('-created_at', '-pk')
    history_rows = list(operation_query[:10])
    history = []
    for row in history_rows:
        diagnostics = row.diagnostics if isinstance(row.diagnostics, dict) else {}
        operation_name = diagnostics.get('operation')
        result_data = diagnostics.get('result') if isinstance(diagnostics.get('result'), dict) else {}
        safe_code = row.error_code or result_data.get('error') or ''
        if not isinstance(safe_code, str):
            safe_code = ''
        history.append({
            'id': str(row.pk),
            'operation': operation_name,
            'status': row.status if re.fullmatch(r'[A-Z_]{1,32}', row.status or '') else 'UNKNOWN',
            'stage': row.stage if re.fullmatch(r'[A-Z_]{1,32}', row.stage or '') else 'UNKNOWN',
            'error_code': safe_code if re.fullmatch(r'[A-Z0-9_]{0,64}', safe_code) else '',
            'tcp': result_data.get('tcp') if result_data.get('tcp') in ('reachable', 'unavailable', 'not_checked') else None,
            'wsman': result_data.get('wsman') if result_data.get('wsman') in ('reachable', 'unavailable', 'not_verified', 'not_checked') else None,
            'authentication': result_data.get('authentication') if result_data.get('authentication') in ('validated', 'not_verified', 'not_checked') else None,
            'started_at': row.started_at.isoformat() if row.started_at else None,
            'finished_at': row.finished_at.isoformat() if row.finished_at else None,
            'created_at': row.created_at.isoformat(),
            'requested_by': str(row.requested_by.get_username())[:150],
            'diagnostic': diagnostics.get('diagnostic') if operation_name == 'agent_diagnostic' and isinstance(diagnostics.get('diagnostic'), dict) else None,
            'command_executed': diagnostics.get('command_executed') if operation_name == 'offline_recovery' and diagnostics.get('command_executed') in (True, False, 'UNKNOWN') else None,
            'service_state': diagnostics.get('service_state') if operation_name == 'offline_recovery' and diagnostics.get('service_state') in ('RUNNING','STOPPED','START_PENDING','UNKNOWN') else None,
            'heartbeat_confirmed': diagnostics.get('heartbeat_confirmed') if operation_name == 'offline_recovery' and type(diagnostics.get('heartbeat_confirmed')) is bool else None,
        })
    latest = RemoteInstallJob.objects.filter(
        endpoint=machine, diagnostics__operation='offline_recovery'
    ).order_by('-created_at').first()
    latest_diagnostic = RemoteInstallJob.objects.filter(
        endpoint=machine, diagnostics__operation='agent_diagnostic'
    ).order_by('-created_at').first()
    reconciliation_required = recovery_requires_reconciliation(machine)
    can_recover = bool(request.is_secure() and machine.is_active and not machine.has_terminal_lifecycle and
        machine.status == AgentMachine.STATUS_OFFLINE and machine.machine_id and machine.agent_token_hash and
        machine.agent_version and machine.fqdn and machine.last_seen_at and
        machine.last_seen_at < timezone.now() - timedelta(minutes=5) and
        re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,254}', machine.machine_id) and
        AgentMachine.objects.filter(machine_id__iexact=machine.machine_id).count() == 1 and
        not RemoteInstallJob.objects.filter(active_slot='global').exists() and not reconciliation_required)
    operation = None
    if latest:
        latest_diagnostics = latest.diagnostics if isinstance(latest.diagnostics, dict) else {}
        heartbeat_confirmed = (latest_diagnostics.get('heartbeat_confirmed') is True or
                               recovery_heartbeat_confirmed(machine, latest))
        code = latest.error_code if re.fullmatch(r'[A-Z0-9_]{0,64}', latest.error_code or '') else 'RECOVERY_FAILED'
        operation = {'id': str(latest.pk), 'status': latest.status, 'stage': latest.stage,
            'error_code': code, 'started_at': latest.started_at.isoformat() if latest.started_at else None,
            'finished_at': latest.finished_at.isoformat() if latest.finished_at else None,
            'command_executed': latest_diagnostics.get('command_executed') if latest_diagnostics.get('command_executed') in (True, False, 'UNKNOWN') else None,
            'service_state': latest_diagnostics.get('service_state') if latest_diagnostics.get('service_state') in ('RUNNING','STOPPED','START_PENDING','UNKNOWN') else None,
            'heartbeat_confirmed': heartbeat_confirmed if (type(latest_diagnostics.get('heartbeat_confirmed')) is bool or heartbeat_confirmed) else None,
            'created_at': latest.created_at.isoformat()}
    can_diagnose = bool(request.is_secure() and machine.is_active and not machine.has_terminal_lifecycle and
        machine.machine_id and machine.agent_token_hash and machine.fqdn and
        re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,254}', machine.machine_id) and
        AgentMachine.objects.filter(machine_id__iexact=machine.machine_id).count() == 1 and
        not RemoteInstallJob.objects.filter(active_slot='global').exists())
    diagnostic_operation = None
    if latest_diagnostic:
        diagnostics = latest_diagnostic.diagnostics if isinstance(latest_diagnostic.diagnostics, dict) else {}
        raw_failure = diagnostics.get('failure') if isinstance(diagnostics.get('failure'), dict) else {}
        failure = {}
        for key in ('code', 'stage', 'category'):
            value = raw_failure.get(key)
            if isinstance(value, str) and re.fullmatch(r'[A-Z0-9_]{1,64}', value):
                failure[key] = value
        exception_type = raw_failure.get('exception_type')
        if isinstance(exception_type, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_.]{0,79}', exception_type):
            failure['exception_type'] = exception_type
        exit_code = raw_failure.get('remote_exit_code')
        if type(exit_code) is int and 0 <= exit_code <= 2**31 - 1:
            failure['remote_exit_code'] = exit_code
        stderr = raw_failure.get('stderr')
        if isinstance(stderr, str):
            failure['stderr'] = _sanitize_remote_stderr(stderr)[:640]
        diagnostic_operation = {
            'id': str(latest_diagnostic.pk), 'status': latest_diagnostic.status,
            'stage': latest_diagnostic.stage,
            'error_code': latest_diagnostic.error_code if re.fullmatch(r'[A-Z0-9_]{0,64}', latest_diagnostic.error_code or '') else '',
            'failure': failure or None,
            'diagnostic': diagnostics.get('diagnostic') if isinstance(diagnostics.get('diagnostic'), dict) else None,
            'created_at': latest_diagnostic.created_at.isoformat(),
            'started_at': latest_diagnostic.started_at.isoformat() if latest_diagnostic.started_at else None,
            'finished_at': latest_diagnostic.finished_at.isoformat() if latest_diagnostic.finished_at else None,
        }
    response = JsonResponse({'status':'REPAIR_REQUIRED' if needs_repair else 'NO_REPAIR_REPORTED',
        'recommendation':recommendation, 'latest_recovery': operation, 'history': history, 'can_recover': can_recover,
        'recovery_requires_reconciliation': reconciliation_required,
        'latest_diagnostic': diagnostic_operation, 'followed_operation': followed_operation,
        'can_diagnose': can_diagnose,
        'agent_status': machine.status})
    response['Cache-Control'] = 'no-store'
    return response


@login_required
@csrf_protect
@require_POST
def connectivity(request, pk):
    from dashboard.winrm_observability import check_connectivity
    if not request.is_secure() or not request.user.is_active or not (request.user.is_staff or request.user.is_superuser):
        return JsonResponse({'error_code': 'ACCESS_DENIED'}, status=403)
    machine = AgentMachine.objects.filter(pk=pk).first()
    if not machine:
        return JsonResponse({'error_code': 'ENDPOINT_NOT_FOUND'}, status=404)
    try:
        result = check_connectivity(machine, request.user)
    except ProbeFailure as exc:
        return JsonResponse({'error_code': exc.code}, status=429 if exc.code == 'CHECK_RATE_LIMITED' else 409)
    response = JsonResponse(result)
    response['Cache-Control'] = 'no-store'
    return response
