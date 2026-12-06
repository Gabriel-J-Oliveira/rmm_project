"""Read-only, secret-safe RC49 runtime diagnostics for an authorized host run."""
import json
import os
import shutil
import subprocess
import sys
import getpass
from collections import Counter
from datetime import timedelta

from django.apps import apps
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection
from django.db.migrations.executor import MigrationExecutor
from django.db.models import Count, OuterRef, Subquery
from django.utils import timezone

from agents.models import (ADComputerScopeSnapshot, ADComputerScopeState, AgentJob, AgentMachine,
                           AutomationOccurrence, AutomationSchedulerHealth, InventorySnapshot)


SAFE_BOOLEAN_SETTINGS = (
    'NIGHTOWL_JOB_AUTOMATIONS_ENABLED',
    'NIGHTOWL_AUTOMATIC_ASSETS_ENABLED',
    'NIGHTOWL_PERSISTED_TELEMETRY_ANALYSIS_MANUAL_APPLY_ENABLED',
    'NIGHTOWL_PERSISTED_TELEMETRY_ANALYSIS_SCHEDULER_ENABLED',
    'NIGHTOWL_PERSISTED_TELEMETRY_ANALYSIS_SCHEDULER_DRY_RUN',
    'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED',
    'NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED',
    'NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED',
    'NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED',
    'NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN',
    'NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED',
    'NIGHTOWL_PRINTER_INVENTORY_ENABLED',
    'NIGHTOWL_PRINTER_OPERATIONS_ENABLED',
    'NIGHTOWL_PRINTER_CAMPAIGNS_ENABLED',
    'NIGHTOWL_PRINTER_CAMPAIGNS_DISPATCH_ENABLED',
    'NIGHTOWL_PRINTER_CAMPAIGNS_DRY_RUN',
    'NIGHTOWL_PRINTER_POLICY_CAMPAIGNS_ENABLED',
    'NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED',
    'NIGHTOWL_DISK_CLEANUP_ENABLED',
    'NIGHTOWL_WINDOWS_RESTART_ENABLED',
    'NIGHTOWL_SERVICE_COLLECTION_ENABLED',
    'NIGHTOWL_APPROVED_SCRIPTS_ENABLED',
    'NIGHTOWL_ROLLOUT_ORCHESTRATOR_ENABLED',
    'NIGHTOWL_ROLLOUT_GOVERNANCE_ENABLED',
    'NIGHTOWL_AUTOMATIC_ROLLOUT_ENABLED',
    'NIGHTOWL_STABLE_DESKTOP_ROLLOUT_ENABLED',
    'NIGHTOWL_TERMINAL_ENABLED',
    'NIGHTOWL_TERMINAL_CONPTY_ENABLED',
    'NIGHTOWL_TERMINAL_BROWSER_ENABLED',
    'NIGHTOWL_TERMINAL_ADMIN_AUTH_ENABLED',
    'NIGHTOWL_TERMINAL_ADMIN_PILOT_ONLY',
    'NIGHTOWL_ADMIN_ACTIONS_ENABLED',
    'NIGHTOWL_SERVICE_CONTROL_ENABLED',
    'AD_COMPUTER_DISCOVERY_ENABLED',
)
SAFE_ALLOWLIST_SETTINGS = (
    'NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS',
    'NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS',
    'NIGHTOWL_DISK_CLEANUP_ALLOWED_ENDPOINT_IDS',
    'NIGHTOWL_WINDOWS_RESTART_ALLOWED_ENDPOINT_IDS',
    'NIGHTOWL_SERVICE_COLLECTION_ALLOWED_ENDPOINT_IDS',
)
SCHEDULER_UNITS = (
    'nightowl.service', 'nightowl-terminal.service',
    'nightowl-maintenance.service', 'nightowl-maintenance.timer',
    'nightowl-job-automation.service', 'nightowl-job-automation.timer',
)
TABLE_NAMES = (
    'AgentJob', 'AgentJobResultReceipt', 'AgentJobResultReceiptProgression',
    'AuditEvent', 'AutomationDefinition', 'AutomationOccurrence',
    'MaintenanceRun', 'MaintenanceTaskResult',
    'SoftwarePackageRecord', 'SoftwarePackageOperation',
    'SoftwareDeploymentCampaign', 'SoftwareDeploymentTarget', 'SoftwareDeploymentAttempt',
    'SoftwarePublisherRecord', 'SoftwarePublisherPolicyRevision',
    'PrinterProfile', 'PrinterProfileRevision', 'PrinterOperationCampaign',
    'PrinterOperationCampaignTarget', 'PrinterOperationCampaignAttempt',
    'AgentRolloutCampaign', 'AgentRolloutTarget', 'AgentRolloutAttempt',
    'EndpointPerformanceSample', 'InventorySnapshot',
)


def _safe_flags():
    values = {}
    for name in SAFE_BOOLEAN_SETTINGS:
        value = getattr(settings, name, None)
        if type(value) is bool:
            values[name] = value
    for name in SAFE_ALLOWLIST_SETTINGS:
        value = getattr(settings, name, None)
        if value is not None:
            try:
                values[name] = {'configured_endpoint_count': len(value)}
            except TypeError:
                values[name] = {'configured_endpoint_count': None}
    ad = getattr(settings, 'AD_AUTH_CONFIG', {}) or {}
    values['AD_AUTH_CONFIG'] = {
        'enabled': bool(ad.get('ENABLED')),
        'computer_discovery_enabled': bool(ad.get('COMPUTER_DISCOVERY_ENABLED')),
        'computer_scope_sync_interval_minutes': ad.get('COMPUTER_SCOPE_SYNC_INTERVAL_MINUTES'),
        'computer_scope_max_age_minutes': ad.get('COMPUTER_SCOPE_MAX_AGE_MINUTES'),
    }
    return values


def _migration_status():
    executor = MigrationExecutor(connection)
    loader = executor.loader
    applied = loader.applied_migrations
    targets = loader.graph.leaf_nodes()
    plan = executor.migration_plan(targets)
    return {
        'applied_count': len(applied),
        'pending': [{'app': migration.app_label, 'name': migration.name}
                    for migration, backwards in plan if not backwards],
        'conflicts': {app: names for app, names in loader.detect_conflicts().items()},
    }


def _systemd_status():
    if not shutil.which('systemctl'):
        return {'available': False, 'reason': 'systemctl_unavailable', 'units': [],
                'nightowl_timer_unit_files': []}
    timer_files = []
    try:
        listed = subprocess.run(
            ['systemctl', 'list-unit-files', '--type=timer', '--no-pager', '--no-legend'],
            check=False, capture_output=True, text=True, timeout=5,
        )
        for line in listed.stdout.splitlines():
            fields = line.split()
            if fields and fields[0].startswith('nightowl') and fields[0].endswith('.timer'):
                timer_files.append({'unit': fields[0], 'unit_file_state': fields[1] if len(fields) > 1 else ''})
    except (OSError, subprocess.TimeoutExpired):
        timer_files = []
    units = []
    for unit in SCHEDULER_UNITS:
        try:
            completed = subprocess.run(
                ['systemctl', 'show', unit, '--no-pager',
                 '--property=LoadState', '--property=ActiveState', '--property=SubState',
                 '--property=UnitFileState', '--property=Result', '--property=ExecMainStatus',
                 '--property=LastTriggerUSec', '--property=NextElapseUSecRealtime'],
                check=False, capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            units.append({'unit': unit, 'status': 'query_failed'})
            continue
        properties = {}
        for line in completed.stdout.splitlines():
            key, separator, value = line.partition('=')
            if separator:
                properties[key] = value
        units.append({'unit': unit, 'exit_code': completed.returncode, **properties})
    return {'available': True, 'units': units, 'nightowl_timer_unit_files': timer_files}


def _external_invokers():
    """Count known invokers without returning crontab or process arguments."""
    result = {
        'current_user': getpass.getuser(),
        'current_user_crontab_matches': None,
        'active_process_pids': [],
        'query_scope': 'current-user-crontab-and-active-process-list',
    }
    if shutil.which('crontab'):
        try:
            crontab = subprocess.run(
                ['crontab', '-l'], check=False, capture_output=True, text=True, timeout=5,
            )
            if crontab.returncode == 0:
                result['current_user_crontab_matches'] = sum(
                    1 for line in crontab.stdout.splitlines()
                    if not line.lstrip().startswith('#')
                    and ('process_job_automations' in line or 'run_maintenance_tasks' in line)
                )
        except (OSError, subprocess.TimeoutExpired):
            pass
    if shutil.which('ps'):
        try:
            processes = subprocess.run(
                ['ps', '-eo', 'pid=,args='], check=False, capture_output=True, text=True, timeout=5,
            )
            for line in processes.stdout.splitlines():
                pid, _, arguments = line.strip().partition(' ')
                if pid.isdigit() and ('process_job_automations' in arguments
                                      or 'run_maintenance_tasks' in arguments):
                    result['active_process_pids'].append(int(pid))
        except (OSError, subprocess.TimeoutExpired):
            pass
    return result


def _scheduler_health():
    fields = ('key', 'last_started_at', 'last_success_at', 'last_duration_ms',
              'last_attempt_status', 'processed', 'failed', 'consecutive_systemic_failures',
              'last_failure_class', 'last_failure_code', 'suspended_at', 'suspension_reason')
    rows = AutomationSchedulerHealth.objects.filter(key__in=('jobs', 'telemetry_analysis')).values(*fields)
    return [{**row, 'age_since_success_seconds': (
        max(0, int((timezone.now() - row['last_success_at']).total_seconds()))
        if row['last_success_at'] else None)} for row in rows]


def _ad_scope_health(now):
    state = ADComputerScopeState.objects.select_related('current_snapshot').filter(
        pk=ADComputerScopeState.SCOPE_COMPUTERS).first()
    latest = ADComputerScopeSnapshot.objects.order_by('-started_at', '-pk').first()
    if state is None and latest is None:
        return {'state_present': False, 'last_attempt_status': 'never_run'}

    duration_ms = None
    if latest and latest.completed_at:
        duration_ms = max(0, int((latest.completed_at - latest.started_at).total_seconds() * 1000))
    active = state.current_snapshot if state else None
    return {
        'state_present': state is not None,
        'last_attempt_at': state.last_attempt_at if state else (latest.started_at if latest else None),
        'seconds_since_attempt': (
            max(0, int((now - state.last_attempt_at).total_seconds()))
            if state and state.last_attempt_at else None),
        'last_attempt_status': state.last_status if state else latest.status,
        'last_error_code': state.last_error_code if state else '',
        'latest_snapshot_status': latest.status if latest else None,
        'latest_snapshot_error_code': latest.error_code if latest else '',
        'latest_snapshot_started_at': latest.started_at if latest else None,
        'latest_snapshot_completed_at': latest.completed_at if latest else None,
        'latest_snapshot_duration_ms': duration_ms,
        'lease_active': bool(state and state.lease_expires_at and state.lease_expires_at > now),
        'active_snapshot_completed_at': active.completed_at if active else None,
        'active_snapshot_expires_at': active.expires_at if active else None,
        'active_snapshot_is_expired': bool(active and active.expires_at and active.expires_at <= now),
    }


def _fleet_agent_summary(now):
    latest = InventorySnapshot.objects.filter(
        machine_id=OuterRef('pk'), raw_payload__snapshot_source='heartbeat'
    ).order_by('-received_at', '-pk')
    endpoints = AgentMachine.objects.annotate(
        latest_heartbeat_payload=Subquery(latest.values('raw_payload')[:1]),
        latest_heartbeat_received_at=Subquery(latest.values('received_at')[:1]),
    ).values_list('machine_id', 'agent_version', 'latest_heartbeat_payload',
                  'latest_heartbeat_received_at').iterator(chunk_size=500)
    versions = Counter()
    capabilities = Counter()
    heartbeat_missing = 0
    heartbeat_stale = 0
    identity_mismatch = 0
    total = 0
    for machine_id, version, payload, received_at in endpoints:
        total += 1
        payload = payload if isinstance(payload, dict) else {}
        agent = payload.get('agent') if isinstance(payload.get('agent'), dict) else {}
        matching_identity = payload.get('machine_id') == machine_id and payload.get('agent_version') == version
        if not received_at or not payload:
            heartbeat_missing += 1
            continue
        if received_at < now - timedelta(minutes=15):
            heartbeat_stale += 1
        if not matching_identity:
            identity_mismatch += 1
            continue
        versions[str(version or 'unknown')] += 1
        reported = agent.get('capabilities')
        if isinstance(reported, list):
            capabilities.update({str(item) for item in reported if isinstance(item, str) and item.strip()})
    return {
        'endpoint_count': total,
        'latest_matching_heartbeat_versions': dict(sorted(versions.items())),
        'latest_matching_heartbeat_capabilities': dict(sorted(capabilities.items())),
        'heartbeat_missing_count': heartbeat_missing,
        'heartbeat_older_than_15_minutes_count': heartbeat_stale,
        'identity_mismatch_count': identity_mismatch,
    }


def _database_table_stats():
    result = {'vendor': connection.vendor, 'database_total_bytes': None, 'tables': []}
    model_by_name = {model.__name__: model for model in apps.get_models()
                     if model._meta.app_label == 'agents'}
    models = [model_by_name[name] for name in TABLE_NAMES if name in model_by_name]
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute('SELECT current_database(), pg_database_size(current_database())')
            database_row = cursor.fetchone()
            result['database_name'] = database_row[0]
            result['database_total_bytes'] = int(database_row[1])
            for model in models:
                cursor.execute(
                    'SELECT greatest(c.reltuples, 0)::bigint, pg_total_relation_size(c.oid) '
                    'FROM pg_class c WHERE c.oid = to_regclass(%s)', [model._meta.db_table])
                row = cursor.fetchone()
                result['tables'].append({
                    'table': model._meta.db_table,
                    'estimated_rows': int(row[0]) if row else None,
                    'total_bytes': int(row[1]) if row else None,
                })
    elif connection.vendor == 'sqlite':
        with connection.cursor() as cursor:
            cursor.execute('PRAGMA page_count')
            page_count = int(cursor.fetchone()[0])
            cursor.execute('PRAGMA page_size')
            result['database_total_bytes'] = page_count * int(cursor.fetchone()[0])
        result['table_sizes_available'] = False
    else:
        result['table_sizes_available'] = False
    return result


def _job_backlog(now):
    counts = {row['status']: row['count'] for row in AgentJob.objects.values('status').annotate(
        count=Count('pk'))}
    campaign_states = {}
    models_by_name = {model.__name__: model for model in apps.get_models()}
    for name in ('SoftwarePackageOperation', 'SoftwareDeploymentCampaign', 'SoftwareDeploymentTarget',
                 'SoftwareDeploymentAttempt', 'PrinterOperationCampaign', 'PrinterOperationCampaignTarget',
                 'PrinterOperationCampaignAttempt', 'AgentRolloutCampaign', 'AgentRolloutTarget',
                 'AgentRolloutAttempt'):
        model = models_by_name.get(name)
        if not model:
            continue
        field_name = 'status' if any(field.name == 'status' for field in model._meta.fields) else None
        if not field_name and any(field.name == 'state' for field in model._meta.fields):
            field_name = 'state'
        if field_name:
            campaign_states[name] = {
                str(row[field_name] or 'unknown'): row['count']
                for row in model.objects.values(field_name).annotate(count=Count('pk'))
            }
    return {
        'status_counts': counts,
        'campaign_and_operation_state_counts': campaign_states,
        'queued_older_than_15_minutes': AgentJob.objects.filter(
            status=AgentJob.STATUS_QUEUED, created_at__lt=now - timedelta(minutes=15)).count(),
        'sent_older_than_15_minutes': AgentJob.objects.filter(
            status=AgentJob.STATUS_SENT, dispatched_at__lt=now - timedelta(minutes=15)).count(),
        'running_older_than_60_minutes': AgentJob.objects.filter(
            status=AgentJob.STATUS_RUNNING, started_at__lt=now - timedelta(minutes=60)).count(),
        'timed_out_jobs_for_reconciliation_review': AgentJob.objects.filter(
            status=AgentJob.STATUS_TIMED_OUT).count(),
        'waiting_policy_occurrences': AutomationOccurrence.objects.filter(
            status__in=('waiting_condition', 'waiting_online')).count(),
        'blocked_policy_occurrences_with_reconciliation_reason': AutomationOccurrence.objects.filter(
            status='blocked', reason__icontains='reconciliation').count(),
    }


class Command(BaseCommand):
    help = 'Emit secret-safe, read-only RC49 deployment diagnostics as JSON.'

    def handle(self, *args, **options):
        now = timezone.now()
        try:
            report = {
                'generated_at': now.isoformat(),
                'process': {
                    'scope': 'current_management_process_only',
                    'pid': os.getpid(),
                    'executable': sys.executable,
                    'settings_module': os.environ.get('DJANGO_SETTINGS_MODULE', ''),
                },
                'flags': _safe_flags(),
                'migrations': _migration_status(),
                'systemd': _systemd_status(),
                'external_invokers': _external_invokers(),
                'scheduler_health': _scheduler_health(),
                'ad_scope_sync_health': _ad_scope_health(now),
                'fleet': _fleet_agent_summary(now),
                'database': _database_table_stats(),
                'jobs': _job_backlog(now),
                'read_only': True,
            }
        except DatabaseError:
            raise CommandError('runtime_diagnostic_database_read_failed') from None
        self.stdout.write(json.dumps(report, sort_keys=True, default=str))
