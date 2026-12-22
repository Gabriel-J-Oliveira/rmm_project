from dataclasses import dataclass, field
from datetime import timedelta

from django.utils import timezone
from django.conf import settings
from django.db.models import Count, OuterRef, Subquery

from agents.audit import create_audit_event
from agents.software_catalog import (
    ADMIN_NETWORK_SOFTWARE,
    REMOTE_ACCESS_SOFTWARE,
    normalize_key,
)
from agents.versioning import compare_versions

from .models import AgentMachine, AlertEvent, AlertPolicy, EndpointAlert, InventorySnapshot

_SNAPSHOT_UNSET = object()


ANTIVIRUS_SOFTWARE = [
    'bitdefender',
    'kaspersky',
    'eset',
    'sophos',
    'trend micro',
    'crowdstrike',
    'sentinelone',
    'malwarebytes',
    'avast',
    'avg',
    'mcafee',
    'symantec',
    'webroot',
]


@dataclass
class AlertEvaluationResult:
    endpoints_evaluated: int = 0
    created: int = 0
    updated: int = 0
    resolved: int = 0
    dry_run_actions: list[str] = field(default_factory=list)


def software_text(software):
    return ' '.join([
        str((software or {}).get('name') or ''),
        str((software or {}).get('publisher') or ''),
    ]).lower()


def detect_software(installed_software, terms):
    matches = []
    for software in installed_software or []:
        text = software_text(software)
        if any(term in text for term in terms):
            matches.append(software)
    return matches


def alternative_antivirus(snapshot):
    collections = (snapshot.raw_payload or {}).get('collections') or {}
    security = collections.get('security') or {}
    for product in security.get('antivirus_products') or security.get('detected_antivirus_products') or []:
        if not isinstance(product, dict):
            continue
        name = str(product.get('name') or '').strip()
        normalized = name.casefold()
        if name and not normalized.startswith(('microsoft defender', 'windows defender', 'microsoft security essentials')):
            return name
    installed = detect_software(snapshot.installed_software, ANTIVIRUS_SOFTWARE)
    return (installed[0].get('name') or 'antivírus alternativo') if installed else None


def gb(value):
    try:
        return round(int(value) / (1024 ** 3), 1)
    except (TypeError, ValueError):
        return None


def desired_alert(alert_type, dedupe_key, severity, title, description, metadata):
    payload = dict(metadata or {})
    payload['dedupe_key'] = dedupe_key
    return {
        'alert_type': alert_type,
        'dedupe_key': dedupe_key,
        'severity': severity,
        'title': title,
        'description': description,
        'metadata': payload,
    }


def create_event(alert, event_type, message, metadata=None):
    AlertEvent.objects.create(
        alert=alert,
        event_type=event_type,
        message=message,
        metadata=metadata or {},
    )


def audit_alert(alert, event_type, title, description, severity=None, actor_type='system', metadata=None):
    create_audit_event(
        event_type=event_type,
        severity=severity or alert.severity,
        actor_type=actor_type,
        actor_name='Night Owl',
        endpoint=alert.endpoint,
        alert=alert,
        title=title,
        description=description,
        metadata={
            'alert_type': alert.alert_type,
            'alert_id': str(alert.id),
            'severity': alert.severity,
            'status': alert.status,
            **(metadata or {}),
        },
    )


_VOLATILE_ALERT_AUDIT_METADATA = frozenset({'age_seconds', 'offline_for_seconds'})


def _alert_metadata_for_audit(metadata):
    """Exclude clock-only counters from the audit change fingerprint.

    The latest EndpointAlert row still stores the current metadata. These two
    values advance on every maintenance pass without changing alert state;
    persisting an AlertEvent and AuditEvent for each tick adds noise only.
    Thresholds, readings, provenance timestamps, versions, and all other
    metadata remain part of the fingerprint.
    """
    if not isinstance(metadata, dict):
        return metadata
    return {key: value for key, value in metadata.items()
            if key not in _VOLATILE_ALERT_AUDIT_METADATA}


def _alert_update_is_audit_relevant(alert, item):
    return (
        alert.alert_type != item['alert_type']
        or alert.severity != item['severity']
        or alert.title != item['title']
        or alert.description != item['description']
        or _alert_metadata_for_audit(alert.metadata) != _alert_metadata_for_audit(item['metadata'])
    )


def evaluate_endpoint(endpoint, options, *, unknown_keys=None, snapshot=_SNAPSHOT_UNSET, evaluated_at=None):
    now = evaluated_at or timezone.now()
    if snapshot is _SNAPSHOT_UNSET:
        snapshot = endpoint.inventory_snapshots.order_by('-received_at').first()
    alerts = []
    if unknown_keys is None:
        unknown_keys = set()
    if not endpoint.last_seen_at or endpoint.status not in (AgentMachine.STATUS_ONLINE, AgentMachine.STATUS_OFFLINE):
        unknown_keys.add('endpoint_offline')

    if endpoint.status == AgentMachine.STATUS_OFFLINE and endpoint.last_seen_at:
        offline_for = now - endpoint.last_seen_at
        offline_seconds = int(offline_for.total_seconds())
        warning = timedelta(hours=options['offline_warning_hours'])
        critical = timedelta(hours=options['offline_critical_hours'])
        if offline_for >= critical:
            severity = EndpointAlert.SEVERITY_CRITICAL
            threshold = 'critical'
        elif offline_for >= warning:
            severity = EndpointAlert.SEVERITY_WARNING
            threshold = 'warning'
        else:
            severity = None
        if severity:
            hours = max(round(offline_seconds / 3600, 1), 0)
            alerts.append(desired_alert(
                'endpoint_offline',
                'endpoint_offline',
                severity,
                'Endpoint offline',
                f'Endpoint sem comunicação há {hours} horas.',
                {
                    'last_seen_at': endpoint.last_seen_at.isoformat(),
                    'offline_for_seconds': offline_seconds,
                    'threshold': threshold,
                },
            ))

    recommended_agent_version = getattr(settings, 'NIGHTOWL_RECOMMENDED_AGENT_VERSION', '')
    if endpoint.agent_version and recommended_agent_version:
        comparison = compare_versions(endpoint.agent_version, recommended_agent_version)
        if comparison is None or comparison < 0:
            alerts.append(desired_alert(
                'agent_outdated',
                'agent_outdated',
                EndpointAlert.SEVERITY_WARNING,
                'Agente desatualizado',
                f'Este endpoint usa a versao {endpoint.agent_version} do agente. A versao recomendada e {recommended_agent_version}.',
                {
                    'current_version': endpoint.agent_version,
                    'recommended_version': recommended_agent_version,
                },
            ))

    if not snapshot:
        unknown_keys.update(('disk_low', 'security_antivirus', 'high_uptime'))
        alerts.append(desired_alert(
            'stale_inventory',
            'stale_inventory',
            EndpointAlert.SEVERITY_WARNING,
            'Inventário desatualizado',
            'Endpoint ainda não possui snapshot de inventário.',
            {'last_snapshot_at': None, 'age_seconds': None},
        ))
        return alerts

    if not snapshot.disks:
        unknown_keys.add('disk_low')
    for disk in snapshot.disks or []:
        if not isinstance(disk, dict):
            unknown_keys.add('disk_low')
            continue
        size, free = disk.get('size_bytes'), disk.get('free_bytes')
        if type(size) is not int or type(free) is not int or not 0 <= free <= size or size == 0:
            name = disk.get('name')
            unknown_keys.add(f'disk_low:{name}' if name else 'disk_low')
            continue
        free_percent = round((free / size) * 100, 1)
        used_percent = round(100 - free_percent, 1)
        name = disk.get('name') or 'Disco'
        if free_percent <= options['disk_critical_free_percent']:
            severity = EndpointAlert.SEVERITY_CRITICAL
            title = f'Disco {name} crítico'
        elif free_percent <= options['disk_warning_free_percent']:
            severity = EndpointAlert.SEVERITY_WARNING
            title = f'Disco {name} com pouco espaço'
        else:
            continue
        alerts.append(desired_alert(
            'disk_low',
            f'disk_low:{name}',
            severity,
            title,
            f'Disco {name} possui apenas {free_percent}% livre. Livre: {gb(free)} GB de {gb(size)} GB.',
            {
                'disk_name': name,
                'free_bytes': free,
                'size_bytes': size,
                'used_percent': used_percent,
                'free_percent': free_percent,
            },
        ))

    defender = snapshot.defender_status or {}
    installed = snapshot.installed_software or []
    defender_ok = defender.get('enabled') is True and defender.get('real_time_protection_enabled') is True
    detected_av = alternative_antivirus(snapshot)
    if not defender_ok:
        if detected_av:
            av_name = detected_av
            alerts.append(desired_alert(
                'security_alternative_av',
                'security_alternative_av',
                EndpointAlert.SEVERITY_INFO,
                'Defender ausente, antivírus alternativo detectado',
                f'Defender não identificado, mas {av_name} foi detectado nos softwares instalados.',
                {'defender_status': defender, 'detected_av': av_name, 'security_state': 'alternative_av'},
            ))
        elif isinstance(defender.get('raw'), dict) and defender['raw'].get('state') == 'not_present':
            alerts.append(desired_alert(
                'security_antivirus',
                'security_antivirus',
                EndpointAlert.SEVERITY_CRITICAL,
                'Proteção antivírus ausente',
                'O Defender foi informado como ausente e nenhum antivírus alternativo foi identificado.',
                {'defender_status': defender, 'detected_av': None, 'security_state': 'missing'},
            ))
        elif defender:
            alerts.append(desired_alert(
                'security_antivirus',
                'security_antivirus',
                EndpointAlert.SEVERITY_WARNING,
                'Proteção de endpoint parcial',
                'Defender ausente, desativado ou com proteção em tempo real parcial.',
                {'defender_status': defender, 'detected_av': None, 'security_state': 'partial'},
            ))
        else:
            unknown_keys.add('security_antivirus')

    uptime = snapshot.uptime_seconds
    if uptime is None:
        unknown_keys.add('high_uptime')
    else:
        days = round(int(uptime) / 86400, 1)
        if days >= options['uptime_critical_days']:
            severity = EndpointAlert.SEVERITY_CRITICAL
            title = 'Uptime elevado'
        elif days >= options['uptime_warning_days']:
            severity = EndpointAlert.SEVERITY_WARNING
            title = 'Reinicialização recomendada'
        else:
            severity = None
        if severity:
            alerts.append(desired_alert(
                'high_uptime',
                'high_uptime',
                severity,
                title,
                f'Endpoint ligado há {days} dias. Reinicialização recomendada.',
                {'uptime_seconds': int(uptime), 'uptime_days': days},
            ))

    for software in detect_software(installed, REMOTE_ACCESS_SOFTWARE):
        name = software.get('name') or 'software remoto'
        alerts.append(desired_alert(
            'remote_access_software',
            f'remote_access_software:{normalize_key(name)}',
            EndpointAlert.SEVERITY_SECURITY,
            'Software de acesso remoto detectado',
            f'Ferramenta de acesso remoto detectada: {name}.',
            {'software_name': name, 'version': software.get('version'), 'publisher': software.get('publisher'), 'category': 'remote_access'},
        ))

    for software in detect_software(installed, ADMIN_NETWORK_SOFTWARE):
        name = software.get('name') or 'ferramenta administrativa'
        alerts.append(desired_alert(
            'admin_network_tool',
            f'admin_network_tool:{normalize_key(name)}',
            EndpointAlert.SEVERITY_SECURITY,
            'Ferramenta administrativa detectada',
            f'Ferramenta administrativa/rede detectada: {name}.',
            {'software_name': name, 'version': software.get('version'), 'publisher': software.get('publisher'), 'category': 'admin_network'},
        ))

    age = now - snapshot.received_at
    if age >= timedelta(hours=options['stale_inventory_hours']):
        alerts.append(desired_alert(
            'stale_inventory',
            'stale_inventory',
            EndpointAlert.SEVERITY_WARNING,
            'Inventário desatualizado',
            'Último inventário recebido há mais de 24 horas.',
            {'last_snapshot_at': snapshot.received_at.isoformat(), 'age_seconds': int(age.total_seconds())},
        ))

    memory = snapshot.memory_total_bytes
    if memory and int(memory) < 8 * 1024 ** 3:
        memory_gb = gb(memory)
        alerts.append(desired_alert(
            'low_memory',
            'low_memory',
            EndpointAlert.SEVERITY_WARNING,
            'Memória baixa',
            f'Endpoint possui apenas {memory_gb} GB de RAM.',
            {'memory_total_bytes': int(memory), 'memory_total_gb': memory_gb},
        ))

    return alerts


def apply_alerts_for_endpoint(endpoint, desired_alerts, dry_run=False, *, unknown_keys=()):
    result = AlertEvaluationResult()
    now = timezone.now()
    desired_keys = {item['dedupe_key'] for item in desired_alerts}

    active_existing = EndpointAlert.objects.filter(
        endpoint=endpoint,
        status__in=[EndpointAlert.STATUS_OPEN, EndpointAlert.STATUS_ACKNOWLEDGED],
        is_temporary=False,
    ).exclude(source__in=('continuous_telemetry', 'alert_policy'))

    existing_by_key = {
        alert.metadata.get('dedupe_key'): alert
        for alert in active_existing
        if alert.metadata.get('dedupe_key')
    }
    resolved_by_key = {}
    if desired_alerts:
        for alert in EndpointAlert.objects.filter(
            endpoint=endpoint, status=EndpointAlert.STATUS_RESOLVED,
        ).exclude(source='alert_policy').order_by('-resolved_at', '-updated_at'):
            dedupe_key = alert.metadata.get('dedupe_key')
            if dedupe_key and dedupe_key not in resolved_by_key:
                resolved_by_key[dedupe_key] = alert

    for item in desired_alerts:
        alert = existing_by_key.get(item['dedupe_key'])
        if alert:
            result.updated += 1
            if dry_run:
                result.dry_run_actions.append(f'update {endpoint.hostname}: {item["dedupe_key"]}')
            else:
                changed = _alert_update_is_audit_relevant(alert, item)
                alert.alert_type = item['alert_type']
                alert.severity = item['severity']
                alert.title = item['title']
                alert.description = item['description']
                alert.last_seen_at = now
                alert.metadata = item['metadata']
                alert.save(update_fields=['alert_type', 'severity', 'title', 'description', 'last_seen_at', 'metadata', 'updated_at'])
                if changed:
                    create_event(alert, AlertEvent.TYPE_UPDATED, 'Alerta atualizado pela avaliacao automatica.', {'dedupe_key': item['dedupe_key']})
                    audit_alert(
                        alert,
                        'alert.updated',
                        'Alerta atualizado',
                        f'{alert.title}: {alert.description}',
                        metadata={'dedupe_key': item['dedupe_key']},
                    )
        elif item['dedupe_key'] in resolved_by_key:
            alert = resolved_by_key[item['dedupe_key']]
            result.updated += 1
            if dry_run:
                result.dry_run_actions.append(f'reopen {endpoint.hostname}: {item["dedupe_key"]}')
            else:
                alert.alert_type = item['alert_type']
                alert.severity = item['severity']
                alert.title = item['title']
                alert.description = item['description']
                alert.status = EndpointAlert.STATUS_OPEN
                alert.last_seen_at = now
                alert.resolved_at = None
                alert.resolution_type = ''
                alert.metadata = item['metadata']
                alert.save(update_fields=['alert_type', 'severity', 'title', 'description', 'status', 'last_seen_at', 'resolved_at', 'resolution_type', 'metadata', 'updated_at'])
                existing_by_key[item['dedupe_key']] = alert
                create_event(alert, AlertEvent.TYPE_REOPENED, 'Alerta reaberto porque a condicao voltou a existir.', {'dedupe_key': item['dedupe_key']})
                audit_alert(
                    alert,
                    'alert.reopened',
                    'Alerta reaberto',
                    'A condicao do alerta voltou a ser detectada.',
                    metadata={'dedupe_key': item['dedupe_key']},
                )
        else:
            result.created += 1
            if dry_run:
                result.dry_run_actions.append(f'create {endpoint.hostname}: {item["dedupe_key"]}')
            else:
                alert = EndpointAlert.objects.create(
                    endpoint=endpoint,
                    alert_type=item['alert_type'],
                    severity=item['severity'],
                    title=item['title'],
                    description=item['description'],
                    status=EndpointAlert.STATUS_OPEN,
                    first_seen_at=now,
                    last_seen_at=now,
                    metadata=item['metadata'],
                )
                create_event(alert, AlertEvent.TYPE_CREATED, 'Alerta criado pela avaliacao automatica.', {'dedupe_key': item['dedupe_key']})
                audit_alert(
                    alert,
                    'alert.created',
                    'Alerta criado',
                    f'{alert.title}: {alert.description}',
                    metadata={'dedupe_key': item['dedupe_key']},
                )

    for alert in active_existing:
        dedupe_key = alert.metadata.get('dedupe_key')
        if (dedupe_key and dedupe_key not in desired_keys and dedupe_key not in unknown_keys
                and alert.alert_type not in unknown_keys):
            result.resolved += 1
            if dry_run:
                result.dry_run_actions.append(f'resolve {endpoint.hostname}: {dedupe_key}')
            else:
                alert.status = EndpointAlert.STATUS_RESOLVED
                alert.resolved_at = now
                alert.resolution_type = EndpointAlert.RESOLUTION_AUTOMATIC
                alert.save(update_fields=['status', 'resolved_at', 'resolution_type', 'updated_at'])
                create_event(alert, AlertEvent.TYPE_RESOLVED_AUTOMATIC, 'Alerta resolvido automaticamente porque a condicao deixou de existir.', {'dedupe_key': dedupe_key})
                audit_alert(
                    alert,
                    'alert.resolved_auto',
                    'Alerta resolvido automaticamente',
                    'A condicao do alerta nao foi mais detectada.',
                    severity='success',
                    metadata={'dedupe_key': dedupe_key},
                )

    return result


def evaluate_all_alerts(options, dry_run=False):
    from .alert_policy_engine import evaluate_policies

    result = AlertEvaluationResult()
    # Use one time boundary for snapshot selection and every subsequent
    # policy/history query. This prevents a snapshot arriving mid-run from
    # being combined with a preloaded scope snapshot from an earlier point.
    evaluated_at = timezone.now()
    policies = list(AlertPolicy.objects.prefetch_related('endpoints'))
    needs_collected_snapshot = any(rule.scope in (
        AlertPolicy.Scope.SERVERS, AlertPolicy.Scope.DESKTOPS,
    ) for rule in policies)

    # Resolve only candidate primary keys in correlated, ordered index lookups.
    # A sliced Prefetch becomes a ROW_NUMBER window over full snapshot rows;
    # PostgreSQL scans and carries wide rows through the window before
    # retaining one row per machine. The two scalar subqueries below keep that scan to
    # one index probe per active endpoint. Hydrate the selected models in one
    # bounded second query so the existing evaluators still receive real rows.
    latest_received_id = InventorySnapshot.objects.filter(
        machine_id=OuterRef('pk'), received_at__lte=evaluated_at,
    ).order_by('-received_at').values('pk')[:1]
    endpoints_query = AgentMachine.objects.filter(is_active=True).annotate(
        _alert_latest_received_id=Subquery(latest_received_id),
    )
    if needs_collected_snapshot:
        latest_collected_id = InventorySnapshot.objects.filter(
            machine_id=OuterRef('pk'), collected_at__lte=evaluated_at,
        ).order_by('-collected_at', '-received_at').values('pk')[:1]
        endpoints_query = endpoints_query.annotate(
            _alert_latest_collected_id=Subquery(latest_collected_id),
        )

    endpoints = list(endpoints_query)
    if endpoints and any(rule.metric in ('disk', 'uptime', 'antivirus') for rule in policies):
        snapshot_counts = dict(InventorySnapshot.objects.filter(
            machine_id__in=[endpoint.pk for endpoint in endpoints],
            collected_at__lte=evaluated_at,
        ).values('machine_id').annotate(total=Count('pk')).values_list('machine_id', 'total'))
        for endpoint in endpoints:
            endpoint._alert_snapshot_count = snapshot_counts.get(endpoint.pk, 0)
    selected_ids = {
        snapshot_id
        for endpoint in endpoints
        for snapshot_id in (
            endpoint._alert_latest_received_id,
            getattr(endpoint, '_alert_latest_collected_id', None),
        )
        if snapshot_id is not None
    }
    snapshots_by_id = {
        row.pk: row for row in InventorySnapshot.objects.filter(pk__in=selected_ids)
    } if selected_ids else {}

    for endpoint in endpoints:
        result.endpoints_evaluated += 1
        unknown_keys = set()
        latest_received_row = snapshots_by_id.get(endpoint._alert_latest_received_id)
        latest_collected_row = snapshots_by_id.get(
            getattr(endpoint, '_alert_latest_collected_id', None)
        )
        desired = evaluate_endpoint(
            endpoint, options, unknown_keys=unknown_keys,
            snapshot=latest_received_row,
            evaluated_at=evaluated_at,
        )
        managed, counts, actions = evaluate_policies(
            endpoint, policies, dry_run=dry_run,
            latest_snapshot=latest_collected_row,
            evaluated_at=evaluated_at,
        )
        desired = [item for item in desired if item['dedupe_key'] not in managed]
        endpoint_result = apply_alerts_for_endpoint(
            endpoint, desired, dry_run=dry_run, unknown_keys=unknown_keys,
        )
        result.created += counts['created']
        result.updated += counts['updated']
        result.resolved += counts['resolved']
        result.dry_run_actions.extend(actions)
        result.created += endpoint_result.created
        result.updated += endpoint_result.updated
        result.resolved += endpoint_result.resolved
        result.dry_run_actions.extend(endpoint_result.dry_run_actions)
    return result
