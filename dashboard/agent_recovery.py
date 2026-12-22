"""WinRM diagnosis and explicit recovery admission for offline NightOwl agents."""

import re
import time
from datetime import timedelta

from django.db import IntegrityError
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.debug import sensitive_variables

from agents.models import AgentMachine, InventorySnapshot
from dashboard.models import RemoteInstallJob
from dashboard.remote_install import InstallFailure, _matching_endpoint, _remote_script_candidates, _update, start_remote_install
from dashboard.remote_install_admission import install_admission
from dashboard.remote_install_preflight import (
    _ad_target, _transport_selection, run_remote_install_preflight,
)


def recovery_heartbeat_confirmed(machine, job):
    diagnostics = job.diagnostics if isinstance(job.diagnostics, dict) else {}
    value = diagnostics.get('heartbeat_checkpoint_at') or diagnostics.get('dispatch_started_at')
    if not isinstance(value, str):
        return False
    checkpoint = parse_datetime(value)
    if checkpoint is None:
        return False
    if timezone.is_naive(checkpoint):
        checkpoint = timezone.make_aware(checkpoint, timezone.get_current_timezone())
    return InventorySnapshot.objects.filter(
        machine=machine, received_at__gt=checkpoint,
        raw_payload__snapshot_source='heartbeat',
        raw_payload__machine_id=machine.machine_id,
    ).exists()


def recovery_requires_reconciliation(machine):
    """Keep an ambiguous recovery from being dispatched again until a matching heartbeat arrives."""
    job = RemoteInstallJob.objects.filter(
        endpoint=machine, diagnostics__operation='offline_recovery'
    ).order_by('-created_at', '-pk').first()
    if not job:
        return False
    diagnostics = job.diagnostics if isinstance(job.diagnostics, dict) else {}
    command = diagnostics.get('command_executed')
    action_unresolved = (diagnostics.get('service_state') != 'STOPPED' and
                         diagnostics.get('heartbeat_confirmed') is not True)
    uncertain = (job.status == 'OUTCOME_UNKNOWN' or command == 'UNKNOWN' or
                 ((command is True or (diagnostics.get('dispatch_started_at') and command is not False))
                  and action_unresolved))
    if not uncertain:
        return False
    return not recovery_heartbeat_confirmed(machine, job)


def _assert_identity(machine, *, require_offline):
    if (not machine.is_active or machine.has_terminal_lifecycle or not machine.machine_id or
            not machine.agent_token_hash or not machine.agent_version):
        raise InstallFailure('RECOVERY_ENDPOINT_NOT_OFFLINE')
    if require_offline and (machine.status != AgentMachine.STATUS_OFFLINE or not machine.last_seen_at or
            machine.last_seen_at >= timezone.now() - timedelta(minutes=5)):
        raise InstallFailure('RECOVERY_ENDPOINT_NOT_OFFLINE')
    if (AgentMachine.objects.filter(machine_id__iexact=machine.machine_id).count() != 1 or
            not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,254}', machine.machine_id)):
        raise InstallFailure('RECOVERY_IDENTITY_CONFLICT')
    fqdn = (machine.fqdn or '').strip().rstrip('.')
    computer = _ad_target(fqdn, expected_machine=machine)
    if not computer.get('sid') or _matching_endpoint(computer) != machine:
        raise InstallFailure('RECOVERY_IDENTITY_CONFLICT')
    return fqdn, computer


def _create_operation(machine, actor, operation, *, require_offline=True, extra=None):
    fqdn, computer = _assert_identity(machine, require_offline=require_offline)
    try:
        with install_admission():
            if RemoteInstallJob.objects.filter(active_slot='global').exists():
                raise InstallFailure('INSTALL_ALREADY_RUNNING')
            if operation == 'offline_recovery' and recovery_requires_reconciliation(machine):
                raise InstallFailure('RECOVERY_RECONCILIATION_REQUIRED')
            return RemoteInstallJob.objects.create(
                target_hostname=computer['hostname'], target_fqdn=fqdn,
                target_ad_dn=computer['distinguished_name'], requested_by=actor, endpoint=machine,
                active_slot='global', status='RUNNING', stage='QUEUED', started_at=timezone.now(),
                runner_heartbeat_at=timezone.now(), diagnostics={
                    'operation': operation, 'target_ad_sid': computer.get('sid') or '',
                    'safe_to_retry': 'YES',
                    **(extra or {}),
                })
    except IntegrityError:
        raise InstallFailure('INSTALL_ALREADY_RUNNING') from None


@sensitive_variables('password')
def recover_offline_agent(machine, actor, username, password, restart_running):
    """Queue exactly one recovery command; subsequent status reads never dispatch it again."""
    if type(restart_running) is not bool:
        raise InstallFailure('INVALID_REQUEST')
    job = _create_operation(machine, actor, 'offline_recovery', extra={'restart_running': restart_running})
    try:
        start_remote_install(job, username, password)
    except InstallFailure:
        raise
    return {'status': 'QUEUED', 'job_id': str(job.pk)}


@sensitive_variables('password')
def diagnose_agent(machine, actor, username, password):
    """Queue a bounded, read-only collection over the existing authenticated WinRM path."""
    job = _create_operation(machine, actor, 'agent_diagnostic', require_offline=False)
    try:
        start_remote_install(job, username, password)
    except InstallFailure:
        raise
    return {'status': 'QUEUED', 'job_id': str(job.pk)}


def _pulse(job_id, stop):
    from dashboard.remote_install import _heartbeat
    _heartbeat(job_id, stop)


@sensitive_variables('password')
def run_offline_recovery(job_id, username, password):
    """Run one start/restart, then observe service and heartbeat without redispatch."""
    import threading
    from django.conf import settings
    from django.db import close_old_connections

    stop = threading.Event()
    pulse = threading.Thread(target=_pulse, args=(job_id, stop), daemon=True)
    pulse.start()
    try:
        job = RemoteInstallJob.objects.get(pk=job_id, active_slot='global', diagnostics__operation='offline_recovery')
        machine = AgentMachine.objects.get(pk=job.endpoint_id)
        _update(job_id, 'CONNECTING')
        preflight = run_remote_install_preflight(job.target_fqdn, username, password, expected_machine=machine)
        checks = preflight.get('checks') if isinstance(preflight, dict) else {}
        required = ('TARGET', 'DNS', 'REMOTE_TRANSPORT', 'AUTHENTICATION', 'TARGET_IDENTITY', 'ADMIN_PRIVILEGE')
        failed = next((checks.get(key, {}).get('code', 'WINRM_PREFLIGHT_FAILED') for key in required
                       if not isinstance(checks.get(key), dict) or checks[key].get('status') != 'PASS'), None)
        if failed:
            raise InstallFailure(failed)
        target = preflight.get('target') or {}
        absence = preflight.get('nightowl_absence') or {}
        original_machine_id = machine.machine_id
        computer = _ad_target(job.target_fqdn, expected_machine=machine)
        if _matching_endpoint(computer) != machine or absence.get('service_present') is not True:
            raise InstallFailure('RECOVERY_IDENTITY_CONFLICT' if _matching_endpoint(computer) != machine else 'RECOVERY_SERVICE_MISSING')
        transport = _transport_selection(job.target_fqdn, target.get('winrm_transport'), target.get('winrm_port'))
        machine.refresh_from_db()
        if (machine.machine_id != original_machine_id or
                AgentMachine.objects.filter(machine_id__iexact=original_machine_id).count() != 1 or
                machine.status != AgentMachine.STATUS_OFFLINE or not machine.last_seen_at or
                machine.last_seen_at >= timezone.now() - timedelta(minutes=5)):
            raise InstallFailure('RECOVERY_IDENTITY_CONFLICT' if machine.machine_id != original_machine_id else 'RECOVERY_ENDPOINT_NOT_OFFLINE')
        checkpoint = timezone.now()
        expected_id = machine.machine_id
        command = ("$ErrorActionPreference='Stop'; try { $c=Get-Content -Raw -LiteralPath "
            "'C:\\ProgramData\\NightOwl\\Config\\agent.config.json' | ConvertFrom-Json; "
            f"if ([string]$c.machineId -cne '{expected_id}') {{ exit 31 }}; "
            "$s=Get-Service -Name 'NightOwlAgentDotNet' -ErrorAction SilentlyContinue; if (-not $s) { exit 11 }; "
            + ("if ($s.Status -eq 'Running') { Restart-Service -Name 'NightOwlAgentDotNet' -ErrorAction Stop } "
               if job.diagnostics.get('restart_running') is True else
               "if ($s.Status -eq 'Running') { exit 10 } ")
            + "else { Start-Service -Name 'NightOwlAgentDotNet' -ErrorAction Stop }; "
            "$until=(Get-Date).AddSeconds(12); do { $s=Get-Service -Name 'NightOwlAgentDotNet' -ErrorAction SilentlyContinue; "
            "if (-not $s) { exit 11 }; if ($s.Status -eq 'Running') { exit 0 }; "
            "if ($s.Status -eq 'Stopped') { exit 13 }; Start-Sleep -Milliseconds 500 } while ((Get-Date) -lt $until); exit 14 "
            "} catch { exit 12 }")
        # The explicit restart flag is stored as a boolean in this operation's safe metadata.
        # It is never used to store or reconstruct credentials.
        _update(job_id, 'CONNECTING', diagnostic={'dispatch_started_at': timezone.now().isoformat(),
            'heartbeat_confirmed': False, 'service_state': 'UNKNOWN'})
        try:
            code, _address, _attempts = _remote_script_candidates(
                job.target_fqdn, username, password, command, 30,
                endpoint_candidates=[item for item in target.get('endpoint_attempts') or []
                                     if item.get('ip') == target.get('selected_ip')],
                selected_ip=target.get('selected_ip'), expected_computer=computer,
                winrm_transport=transport)
        except InstallFailure as exc:
            if exc.command_attempted is not False:
                _update(job_id, 'WAITING_HEARTBEAT', status='OUTCOME_UNKNOWN', error_code='RECOVERY_OUTCOME_UNKNOWN',
                    diagnostic={'command_executed': 'UNKNOWN', 'heartbeat_confirmed': False, 'safe_to_retry': 'NO'},
                    release_slot=True)
                return
            raise
        errors = {10:'RECOVERY_RESTART_CONFIRMATION_REQUIRED', 11:'RECOVERY_SERVICE_MISSING',
                  31:'RECOVERY_IDENTITY_CONFLICT'}
        if code in errors:
            error_code = errors[code]
            raise InstallFailure(error_code)
        if code == 12:
            _update(job_id, 'WAITING_HEARTBEAT', status='OUTCOME_UNKNOWN', error_code='RECOVERY_OUTCOME_UNKNOWN',
                diagnostic={'command_executed': 'UNKNOWN', 'service_state': 'UNKNOWN',
                            'heartbeat_confirmed': False, 'safe_to_retry': 'NO'}, release_slot=True)
            return
        if code == 13:
            _update(job_id, 'INTERRUPTED', status='FAILED', error_code='RECOVERY_SERVICE_FAILED_AGAIN',
                diagnostic={'command_executed': True, 'service_state': 'STOPPED',
                            'heartbeat_confirmed': False, 'safe_to_retry': 'NO'})
            return
        if code not in (0, 14):
            raise InstallFailure('RECOVERY_REMOTE_FAILED')
        deadline = time.monotonic() + max(15, min(int(settings.NIGHTOWL_OFFLINE_RECOVERY_TIMEOUT_SECONDS), 600))
        last_service_state = 'START_PENDING' if code == 14 else 'RUNNING'
        last_service_observed_at = timezone.now().isoformat()
        _update(job_id, 'WAITING_HEARTBEAT', diagnostic={
            'command_executed': True, 'service_state': last_service_state,
            'service_state_observed_at': last_service_observed_at, 'heartbeat_confirmed': False,
            'heartbeat_checkpoint_at': checkpoint.isoformat(), 'safe_to_retry': 'NO',
        })
        next_service_check = time.monotonic() + 15
        service_script = ("$ErrorActionPreference='Stop'; try { $c=Get-Content -Raw -LiteralPath "
            "'C:\\ProgramData\\NightOwl\\Config\\agent.config.json' | ConvertFrom-Json; "
            f"if ([string]$c.machineId -cne '{expected_id}') {{ exit 31 }}; "
            "$s=Get-CimInstance Win32_Service -Filter \"Name='NightOwlAgentDotNet'\"; "
            "if (-not $s) { exit 11 }; if ($s.State -eq 'Running') { exit 0 }; if ($s.State -eq 'Stopped') { exit 13 }; exit 14 "
            "} catch { exit 12 }")
        while time.monotonic() < deadline:
            if InventorySnapshot.objects.filter(machine=machine, received_at__gt=checkpoint,
                raw_payload__snapshot_source='heartbeat', raw_payload__machine_id=expected_id).exists():
                _update(job_id, 'COMPLETED', status='COMPLETED', diagnostic={
                    'heartbeat_confirmed': True, 'heartbeat_confirmed_at': timezone.now().isoformat(),
                    'service_state': 'RUNNING', 'safe_to_retry': 'NO',
                })
                return
            if time.monotonic() >= next_service_check:
                try:
                    state_code, _address, _attempts = _remote_script_candidates(
                        job.target_fqdn, username, password, service_script, 20,
                        endpoint_candidates=[item for item in target.get('endpoint_attempts') or []
                                             if item.get('ip') == target.get('selected_ip')],
                        selected_ip=target.get('selected_ip'), expected_computer=computer,
                        winrm_transport=transport)
                    if state_code == 13:
                        error_code = 'RECOVERY_SERVICE_FAILED_AGAIN'
                        _update(job_id, 'INTERRUPTED', status='FAILED', error_code=error_code,
                            diagnostic={'service_state': 'STOPPED', 'heartbeat_confirmed': False})
                        return
                    if state_code == 11 or state_code == 31:
                        raise InstallFailure('RECOVERY_IDENTITY_CONFLICT' if state_code == 31 else 'RECOVERY_SERVICE_MISSING')
                    last_service_state = 'RUNNING' if state_code == 0 else 'START_PENDING' if state_code == 14 else last_service_state
                    last_service_observed_at = timezone.now().isoformat()
                    _update(job_id, 'WAITING_HEARTBEAT', diagnostic={'service_state': last_service_state,
                        'service_state_observed_at': last_service_observed_at, 'service_recheck': 'CONFIRMED'})
                except InstallFailure:
                    _update(job_id, 'WAITING_HEARTBEAT', diagnostic={'service_recheck': 'UNAVAILABLE'})
                next_service_check = time.monotonic() + 15
            time.sleep(2)
        error_code = 'HEARTBEAT_TIMEOUT'
        _update(job_id, 'WAITING_HEARTBEAT', status='FAILED', error_code=error_code, diagnostic={
            'command_executed': True, 'service_state': last_service_state,
            'service_state_observed_at': last_service_observed_at, 'heartbeat_confirmed': False,
            'safe_to_retry': 'NO',
        })
    except InstallFailure as exc:
        error_code = exc.code
        _update(job_id, 'INTERRUPTED', status='FAILED', error_code=error_code,
            diagnostic={'command_executed': False, 'safe_to_retry': 'YES'})
    except Exception:
        error_code = 'RECOVERY_FAILED'
        _update(job_id, 'INTERRUPTED', status='FAILED', error_code=error_code,
            diagnostic={'safe_to_retry': 'NO'})
    finally:
        stop.set()
        pulse.join(timeout=1)
        close_old_connections()


@sensitive_variables('password')
def run_agent_diagnostic(job_id, username, password):
    import threading
    from django.db import close_old_connections
    from dashboard.agent_diagnostics import build_diagnostic_script, diagnostic_script_output_limit, sanitize_diagnostics
    from dashboard.remote_install_preflight import ProbeFailure, _remote_identity_failure, _sanitize_remote_stderr, _winrm_probe

    stop = threading.Event()
    pulse = threading.Thread(target=_pulse, args=(job_id, stop), daemon=True)
    pulse.start()
    try:
        job = RemoteInstallJob.objects.get(pk=job_id, active_slot='global', diagnostics__operation='agent_diagnostic')
        machine = AgentMachine.objects.get(pk=job.endpoint_id)
        _update(job_id, 'CONNECTING')
        preflight = run_remote_install_preflight(job.target_fqdn, username, password, expected_machine=machine)
        checks = preflight.get('checks') if isinstance(preflight, dict) else {}
        required = ('TARGET', 'DNS', 'REMOTE_TRANSPORT', 'AUTHENTICATION', 'TARGET_IDENTITY', 'ADMIN_PRIVILEGE')
        failed = next((checks.get(key, {}).get('code', 'WINRM_PREFLIGHT_FAILED') for key in required
                       if not isinstance(checks.get(key), dict) or checks[key].get('status') != 'PASS'), None)
        if failed:
            raise InstallFailure(failed)
        target = preflight.get('target') or {}
        computer = _ad_target(job.target_fqdn, expected_machine=machine)
        if _matching_endpoint(computer) != machine:
            raise InstallFailure('RECOVERY_IDENTITY_CONFLICT')
        transport = _transport_selection(job.target_fqdn, target.get('winrm_transport'), target.get('winrm_port'))
        _update(job_id, 'AGENT_DIAGNOSTIC', diagnostic={'authentication_validated': True,
            'identity_validated': True, 'transport': transport['label']})
        probe = _winrm_probe(job.target_fqdn, username, password, pinned_address=target.get('selected_ip'),
            expected_computer=computer, transport=transport, probe_script=build_diagnostic_script(machine.machine_id),
            max_output_bytes=diagnostic_script_output_limit())
        if _remote_identity_failure(probe, computer):
            raise InstallFailure('RECOVERY_IDENTITY_CONFLICT')
        result = sanitize_diagnostics(probe, expected_machine_id=machine.machine_id)
        _update(job_id, 'COMPLETED', status='COMPLETED', diagnostic={
            'diagnostic': result, 'diagnostic_completed_at': timezone.now().isoformat(),
            'safe_to_retry': 'NO',
        })
    except InstallFailure as exc:
        _update(job_id, 'INTERRUPTED', status='FAILED', error_code=exc.code,
            diagnostic={'safe_to_retry': 'YES', 'diagnostic_error': exc.code})
    except ProbeFailure as exc:
        code = exc.code if isinstance(exc.code, str) and re.fullmatch(r'[A-Z0-9_]{1,64}', exc.code) else 'WINRM_PROBE_FAILED'
        failure = {'code': code}
        if isinstance(exc.stage, str) and re.fullmatch(r'[A-Z0-9_]{1,64}', exc.stage):
            failure['stage'] = exc.stage
        if isinstance(exc.exception_type, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_.]{0,79}', exc.exception_type):
            failure['exception_type'] = exc.exception_type
        if type(exc.remote_exit_code) is int:
            failure['remote_exit_code'] = exc.remote_exit_code
        if isinstance(exc.remote_error_category, str) and re.fullmatch(r'[A-Z0-9_]{1,64}', exc.remote_error_category):
            failure['category'] = exc.remote_error_category
        if isinstance(exc.remote_stderr, str) and exc.remote_stderr:
            failure['stderr'] = _sanitize_remote_stderr(exc.remote_stderr)
        _update(job_id, 'INTERRUPTED', status='FAILED', error_code=code,
            diagnostic={'safe_to_retry': 'YES', 'diagnostic_error': code, 'failure': failure})
    except Exception:
        _update(job_id, 'INTERRUPTED', status='FAILED', error_code='AGENT_DIAGNOSTIC_FAILED',
            diagnostic={'safe_to_retry': 'NO', 'diagnostic_error': 'AGENT_DIAGNOSTIC_FAILED'})
    finally:
        stop.set()
        pulse.join(timeout=1)
        close_old_connections()
