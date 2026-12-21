from bisect import bisect_right
from datetime import datetime, timedelta
import json
from math import isfinite
from types import SimpleNamespace
from typing import NamedTuple

from django.db import transaction
from django.db.models import Subquery
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import AgentJob, AgentMachine, AlertEvent, AlertPolicy, EndpointAlert, InventorySnapshot

SOURCE = 'alert_policy'
TYPES = {'cpu': 'cpu_pressure', 'ram': 'memory_pressure', 'disk': 'disk_low',
         'offline': 'endpoint_offline', 'uptime': 'high_uptime',
         'antivirus': 'security_antivirus', 'job_failures': 'job_failures'}
UNITS = {'cpu': '%', 'ram': '%', 'disk': '%', 'offline': 'h', 'uptime': 'dias', 'job_failures': 'falhas'}
TELEMETRY = {'cpu': 'cpu.usage_percent', 'ram': 'memory.used_percent'}
SEVERITY = {'critical': 0, 'warning': 1, 'info': 2}
HISTORY_LIMIT = 1441
HISTORY_FETCH_CHUNK = 32
# The correlated PK-first plan avoids repeatedly extracting large JSONB/TOAST
# values when an endpoint has a long history. Short histories are cheaper to
# materialize as full rows than to pay for PK-first probes and JSON projection.
# This is a query-plan choice only; every path returns the same ordered evidence.
CANDIDATE_FIRST_MIN_SNAPSHOTS = 64
INVENTORY_METRICS = {'disk': ('disks', 'disk'), 'uptime': ('uptime_seconds', 'system'),
                     'antivirus': ('defender_status', 'security')}
_SNAPSHOT_UNSET = object()


def _projected_json_truthy(value):
    """Match Python truthiness for JSON subtrees across database backends."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            # A JSON string scalar remains truthy unless it is empty.
            pass
    return bool(value)


class Reading(NamedTuple):
    start: datetime
    end: datetime
    low: float
    high: float


def _numeric(value):
    return type(value) in (int, float) and isfinite(value)


def _fresh(at, now, minutes):
    return at is not None and minutes and timedelta(0) <= now - at <= timedelta(minutes=minutes)


def _telemetry(rule, windows, now):
    if not windows or not _fresh(windows[0].window_end_at, now, rule.max_age_minutes):
        return {}
    readings = []
    for row in windows:
        summary = row.metric_summaries
        metric = summary.get('metrics', {}).get(TELEMETRY[rule.metric], {})
        low, high = metric.get('min'), metric.get('max')
        count = metric.get('count')
        if (not rule.min_coverage_percent or type(count) is not int or not 0 < count <= 6
                or count * 100 < 6 * rule.min_coverage_percent
                or not (_numeric(low) and _numeric(high) and 0 <= low <= high <= 100)):
            break
        readings.append(Reading(row.collected_at, row.window_end_at, low, high))
    return {'': readings}


def _inventory_values(rule, snapshot):
    if rule.metric == 'uptime':
        seconds = snapshot.uptime_seconds
        return {'': seconds / 86400} if seconds is not None and seconds >= 0 else {}
    if rule.metric == 'disk':
        values = {}
        for disk in snapshot.disks:
            if not isinstance(disk, dict):
                continue
            name, size, free = disk.get('name'), disk.get('size_bytes'), disk.get('free_bytes')
            if isinstance(name, str) and name and _numeric(size) and _numeric(free) and size > 0 and 0 <= free <= size:
                values[name] = (size - free) * 100 / size
        return values
    status = snapshot.defender_status or {}
    if not isinstance(status, dict):
        return {}
    raw = status.get('raw') or {}
    if not isinstance(raw, dict):
        return {}
    inner = raw.get('raw') or {}
    if raw.get('error') or not isinstance(inner, dict) or inner.get('error'):
        return {}
    enabled, realtime = status.get('enabled'), status.get('real_time_protection_enabled')
    if raw.get('defender_present') is not False and enabled is True and realtime is True:
        return {'': 0}
    from .alerting import alternative_antivirus

    # Inventory proves another product is present. It does not establish that
    # the product is active, so leave an existing alert awaiting fresh evidence.
    if alternative_antivirus(snapshot):
        return {}
    if raw.get('state') == 'not_present' or raw.get('defender_present') is False:
        condition = 'missing'
    elif raw.get('defender_present') is True and (enabled is False or realtime is False):
        condition = 'disabled'
    else:
        return {}
    return {'': 1} if rule.antivirus_condition in (condition, 'either') else {}


def _inventory_timestamp(rule, snapshot):
    field, section = {
        'disk': ('disks', 'disk'), 'uptime': ('uptime_seconds', 'system'),
        'antivirus': ('defender_status', 'security'),
    }[rule.metric]
    raw = snapshot.raw_payload or {}
    observation = (raw.get('inventory_observations') or {}).get(section, {})
    if observation.get('status') in {'failed', 'unknown', 'not_present'}:
        return None
    heartbeat = raw.get('heartbeat_inventory') or {}
    if field in heartbeat.get('unknown_fields', []):
        return None
    if raw.get('snapshot_source') == 'heartbeat' or heartbeat:
        if field in heartbeat.get('observed_fields', []):
            return snapshot.collected_at
        inherited = (heartbeat.get('inherited') or {}).get(field, {})
        return parse_datetime(inherited.get('collected_at') or '')
    if raw.get('snapshot_source') == 'collection':
        collection = (raw.get('collections') or {}).get(section) or {}
        return parse_datetime(collection.get('collected_at') or observation.get('last_success_at') or '')
    return snapshot.collected_at


def _inventory(rule, snapshots, now):
    if not snapshots:
        return {}
    latest = _inventory_timestamp(rule, snapshots[0])
    if not _fresh(latest, now, rule.max_age_minutes):
        return {}
    observations = []
    for snapshot in snapshots:
        at = _inventory_timestamp(rule, snapshot)
        if at is None or at > latest:
            break
        if observations and at >= observations[-1][0]:
            continue
        observations.append((at, _inventory_values(rule, snapshot)))
        if latest - at >= timedelta(minutes=rule.duration_minutes):
            break
    values = {}
    for resource in observations[0][1]:
        series = []
        for at, readings in observations:
            if resource not in readings or (series and not _fresh(at, series[-1].start, rule.max_age_minutes)):
                break
            value = readings[resource]
            series.append(Reading(at, series[-1].start if series else at, value, value))
        values[resource] = series
    return values


def _evidence(rule, endpoint, windows, inventory, jobs, now):
    if rule.metric in TELEMETRY:
        return _telemetry(rule, windows, now)
    if rule.metric == 'offline':
        if not endpoint.last_seen_at or endpoint.last_seen_at > now:
            return {}
        if endpoint.status == AgentMachine.STATUS_ONLINE:
            return {'': [Reading(now, now, 0, 0)]}
        if endpoint.status == AgentMachine.STATUS_OFFLINE:
            age = (now - endpoint.last_seen_at).total_seconds() / 3600
            start = endpoint.last_seen_at + timedelta(hours=rule.threshold) if age >= rule.threshold else now
            return {'': [Reading(start, now, age, age)]}
        return {}
    if rule.metric == 'job_failures':
        if not rule.job_window_minutes or not _fresh(endpoint.last_seen_at, now, rule.max_age_minutes):
            return {}
        window = timedelta(minutes=rule.job_window_minutes)
        lower = _bounded_timestamp(now, rule.duration_minutes)
        changes = {time for time in jobs if lower < time < now}
        changes.update(time + window for time in jobs if now - time > window and time + window > lower)
        changes.update((lower, now))
        readings = []
        for at in sorted(changes, reverse=True):
            count = bisect_right(jobs, at) - bisect_right(jobs, _bounded_timestamp(at, rule.job_window_minutes))
            readings.append(Reading(at, readings[-1].start if readings else at, count, count))
        return {'': readings}
    return _inventory(rule, inventory, now)


def _breach(readings, threshold, minutes):
    end = readings[0].end
    previous = None
    for reading in readings:
        if reading.low < threshold or (previous and previous.start != reading.end):
            break
        if end - reading.start >= timedelta(minutes=minutes):
            return True
        previous = reading
    return False


def _matches(rule, endpoint, snapshot):
    if rule.scope == AlertPolicy.Scope.ALL:
        return True
    if rule.scope == AlertPolicy.Scope.ENDPOINTS:
        return any(target.pk == endpoint.pk for target in rule.endpoints.all())
    from dashboard.views import infer_endpoint_type

    category = infer_endpoint_type(endpoint.hostname, snapshot.os_name if snapshot else '', snapshot)
    return ((rule.scope == AlertPolicy.Scope.SERVERS and category == 'server')
            or (rule.scope == AlertPolicy.Scope.DESKTOPS and category in ('workstation', 'notebook')))


def _priority(rule):
    scopes = {'endpoints': 0, 'servers': 1, 'desktops': 1, 'all': 2}
    return SEVERITY[rule.severity], scopes[rule.scope], -(rule.threshold or 0), rule.key


def _bounded_timestamp(now, minutes):
    elapsed = now - datetime.min.replace(tzinfo=now.tzinfo)
    return now - min(elapsed, timedelta(minutes=minutes))


def _latest_inventory(endpoint, now):
    return endpoint.inventory_snapshots.filter(collected_at__lte=now).order_by(
        '-collected_at', '-received_at')[:1]


def _inventory_history_complete(rule, snapshots, now):
    if not snapshots:
        return True
    latest = _inventory_timestamp(rule, snapshots[0])
    if not _fresh(latest, now, rule.max_age_minutes):
        return True
    for snapshot in snapshots:
        observed_at = _inventory_timestamp(rule, snapshot)
        if observed_at is None or observed_at > latest:
            return True
        if latest - observed_at >= timedelta(minutes=rule.duration_minutes):
            return True
    return len(snapshots) >= HISTORY_LIMIT


def _inventory_projection_expressions(relevant_metrics):
    """Build the evidence-only JSONB projection shared by runtime and benchmarks."""
    # The query streams in small batches and stops as soon as every fresh rule
    # has enough timestamp coverage. This avoids assuming that projected or
    # inherited observation time is identical to the snapshot row timestamp.
    annotations = {
        'alert_snapshot_source': KeyTextTransform('snapshot_source', 'raw_payload'),
        # _inventory_timestamp() branches on the truthiness of this entire
        # object after checking its metric-specific keys. Preserve that fact
        # when it contains only unprojected fields.
        'alert_heartbeat_inventory': KeyTransform('heartbeat_inventory', 'raw_payload'),
        'alert_heartbeat_unknown_fields': KeyTransform(
            'unknown_fields', KeyTransform('heartbeat_inventory', 'raw_payload')),
        'alert_heartbeat_observed_fields': KeyTransform(
            'observed_fields', KeyTransform('heartbeat_inventory', 'raw_payload')),
    }
    for metric in relevant_metrics:
        field, section = INVENTORY_METRICS[metric]
        observation = KeyTransform(section, KeyTransform('inventory_observations', 'raw_payload'))
        inherited = KeyTransform(field, KeyTransform(
            'inherited', KeyTransform('heartbeat_inventory', 'raw_payload')))
        collection = KeyTransform(section, KeyTransform('collections', 'raw_payload'))
        annotations.update({
            f'alert_{metric}_observation_status': KeyTextTransform('status', observation),
            f'alert_{metric}_observation_last_success': KeyTextTransform('last_success_at', observation),
            f'alert_{metric}_inherited_collected_at': KeyTextTransform('collected_at', inherited),
            f'alert_{metric}_collection_collected_at': KeyTextTransform('collected_at', collection),
        })
        if metric == 'antivirus':
            security = KeyTransform('security', KeyTransform('collections', 'raw_payload'))
            annotations.update({
                'alert_antivirus_products': KeyTransform('antivirus_products', security),
                'alert_antivirus_detected_products': KeyTransform('detected_antivirus_products', security),
            })

    fields = ['collected_at', 'received_at', 'uptime_seconds']
    if 'disk' in relevant_metrics:
        fields.append('disks')
    if 'antivirus' in relevant_metrics:
        fields.extend(('defender_status', 'installed_software'))
    return annotations, fields


def _projected_inventory_rows(endpoint, metrics, *, latest, now):
    """Read only alert evidence columns and the provenance paths they consume."""
    if not metrics:
        return []

    relevant_metrics = {rule.metric for rule in metrics}
    fresh_rules = None
    if latest is not None:
        fresh_rules = [(rule, _inventory_timestamp(rule, latest)) for rule in metrics]
        fresh_rules = [(rule, at) for rule, at in fresh_rules if _fresh(at, now, rule.max_age_minutes)]
        if not fresh_rules:
            return []
        if not any(rule.duration_minutes > 0 for rule, _ in fresh_rules):
            return [latest]

    snapshot_count = getattr(endpoint, '_alert_snapshot_count', None)
    if snapshot_count is not None and snapshot_count <= CANDIDATE_FIRST_MIN_SNAPSHOTS:
        short_limit = HISTORY_LIMIT if any(rule.duration_minutes > 0 for rule in metrics) else 1
        rows = list(endpoint.inventory_snapshots.filter(collected_at__lte=now).order_by(
            '-collected_at', '-received_at')[:short_limit])
        if not rows:
            return []
        latest = latest or rows[0]
        fresh_rules = [(rule, _inventory_timestamp(rule, latest)) for rule in metrics]
        fresh_rules = [(rule, at) for rule, at in fresh_rules if _fresh(at, now, rule.max_age_minutes)]
        if not fresh_rules:
            return []
        if not any(rule.duration_minutes > 0 for rule, _ in fresh_rules):
            return [latest]
        return rows

    annotations, fields = _inventory_projection_expressions(relevant_metrics)

    def queryset_for_limit(limit):
        # Keep the candidate sort narrow. PostgreSQL otherwise evaluates every
        # JSONB annotation (and repeatedly detoasts raw_payload) in the bitmap
        # heap scan before applying LIMIT.
        candidate_ids = endpoint.inventory_snapshots.filter(collected_at__lte=now).order_by(
            '-collected_at', '-received_at').values('pk')[:limit]
        return InventorySnapshot.objects.filter(pk__in=Subquery(candidate_ids)).annotate(
            **annotations,
        ).order_by('-collected_at', '-received_at')[:limit].values(*fields, *annotations.keys())

    def project(row):
        raw = {'snapshot_source': row.get('alert_snapshot_source')}
        heartbeat = {}
        heartbeat_inventory_present = _projected_json_truthy(row.get('alert_heartbeat_inventory'))
        unknown_fields = row.get('alert_heartbeat_unknown_fields')
        observed_fields = row.get('alert_heartbeat_observed_fields')
        if unknown_fields is not None:
            heartbeat['unknown_fields'] = unknown_fields
        if observed_fields is not None:
            heartbeat['observed_fields'] = observed_fields
        observations, collections = {}, {}
        for metric in relevant_metrics:
            field, section = INVENTORY_METRICS[metric]
            status = row.get(f'alert_{metric}_observation_status')
            last_success = row.get(f'alert_{metric}_observation_last_success')
            if status is not None or last_success is not None:
                observations[section] = {'status': status, 'last_success_at': last_success}
            collected = row.get(f'alert_{metric}_collection_collected_at')
            if collected is not None:
                collections[section] = {'collected_at': collected}
            if metric == 'antivirus':
                security = collections.setdefault('security', {})
                security.update({
                    key: row.get(annotation)
                    for key, annotation in (
                        ('antivirus_products', 'alert_antivirus_products'),
                        ('detected_antivirus_products', 'alert_antivirus_detected_products'),
                    ) if row.get(annotation) is not None
                })
            inherited_at = row.get(f'alert_{metric}_inherited_collected_at')
            if inherited_at is not None:
                inherited = heartbeat.setdefault('inherited', {})
                inherited[field] = {'collected_at': inherited_at}
        if heartbeat:
            raw['heartbeat_inventory'] = heartbeat
        elif heartbeat_inventory_present:
            # _inventory_timestamp() only needs truthiness here; do not copy
            # unrelated heartbeat fields into the projected Python object.
            raw['heartbeat_inventory'] = {'_projection_present': True}
        if observations:
            raw['inventory_observations'] = observations
        if collections:
            raw['collections'] = collections
        return SimpleNamespace(
            collected_at=row['collected_at'], received_at=row['received_at'],
            uptime_seconds=row.get('uptime_seconds'), disks=row.get('disks') or [],
            defender_status=row.get('defender_status') or {},
            installed_software=row.get('installed_software') or [], raw_payload=raw,
        )

    if fresh_rules is None:
        # A single-row query needs no server-side cursor. Using iterator here
        # made PostgreSQL expose FETCH FORWARD 1 during maintenance; sustained
        # history below still uses a bounded streaming cursor.
        latest_row = queryset_for_limit(1).first()
        if latest_row is None:
            return []
        latest = project(latest_row)
        fresh_rules = [(rule, _inventory_timestamp(rule, latest)) for rule in metrics]
        fresh_rules = [(rule, at) for rule, at in fresh_rules if _fresh(at, now, rule.max_age_minutes)]
        if not fresh_rules:
            return []
        if not any(rule.duration_minutes > 0 for rule, _ in fresh_rules):
            return [latest]

    row_limit = HISTORY_LIMIT if any(rule.duration_minutes > 0 for rule, _ in fresh_rules) else 1
    queryset = queryset_for_limit(row_limit)
    projected = []
    for row in queryset.iterator(chunk_size=min(HISTORY_FETCH_CHUNK, row_limit)):
        projected.append(project(row))
        if len(projected) % HISTORY_FETCH_CHUNK == 0 and all(
            _inventory_history_complete(rule, projected, now) for rule, _ in fresh_rules
        ):
            break
        if len(projected) >= HISTORY_LIMIT:
            break
    return projected


def _decisions(endpoint, policies, now, *, latest_snapshot=_SNAPSHOT_UNSET):
    rules = [rule for rule in policies if rule.metric in TYPES and rule.severity in SEVERITY
             and (rule.antivirus_condition if rule.metric == 'antivirus'
                  else rule.threshold is not None and rule.recovery_threshold is not None)]
    if not rules:
        return {}, {}

    needs_latest_for_scope = any(rule.scope in (AlertPolicy.Scope.SERVERS, AlertPolicy.Scope.DESKTOPS)
                                 for rule in rules)
    if latest_snapshot is _SNAPSHOT_UNSET:
        latest_snapshot = _latest_inventory(endpoint, now).first() if needs_latest_for_scope else None
    rules = [rule for rule in rules if _matches(rule, endpoint, latest_snapshot)]
    if not rules:
        return {}, {}

    inventory_rules = [rule for rule in rules if rule.metric in INVENTORY_METRICS]
    inventory = _projected_inventory_rows(endpoint, inventory_rules, latest=None, now=now)
    windows, jobs = [], []
    if any(rule.metric in TELEMETRY for rule in rules):
        minutes = min(HISTORY_LIMIT, max(rule.duration_minutes + (rule.max_age_minutes or 0) + 1
                                        for rule in rules if rule.metric in TELEMETRY))
        windows = list(endpoint.performance_samples.filter(
            schema_version=2, resolution_seconds=60,
            window_end_at__range=(now - timedelta(minutes=minutes), now),
        ).order_by('-collected_at')[:HISTORY_LIMIT])
    job_rules = [rule for rule in rules if rule.metric == 'job_failures' and rule.job_window_minutes]
    if job_rules:
        lookback = max(rule.duration_minutes + rule.job_window_minutes for rule in job_rules)
        jobs = list(endpoint.jobs.filter(
            status=AgentJob.STATUS_FAILED, result_received_at__range=(_bounded_timestamp(now, lookback), now),
        ).order_by('result_received_at').values_list('result_received_at', flat=True))
    firing, current = {}, {}
    for rule in sorted(rules, key=_priority):
        threshold = 1 if rule.metric == 'antivirus' else rule.threshold
        recovery = 0 if rule.metric == 'antivirus' else rule.recovery_threshold
        for resource, readings in _evidence(rule, endpoint, windows, inventory, jobs, now).items():
            if not readings:
                continue
            key = f'{TYPES[rule.metric]}:{resource}' if resource else TYPES[rule.metric]
            current[key, rule.pk] = readings[0], recovery
            if rule.enabled and _breach(readings, threshold, rule.duration_minutes):
                firing.setdefault(key, (rule, resource, readings[0]))
    return firing, current


@transaction.atomic
def evaluate_policies(endpoint, policies, *, dry_run=False, latest_snapshot=_SNAPSHOT_UNSET, evaluated_at=None):
    from .alerting import audit_alert, create_event

    if not dry_run:
        endpoint = AgentMachine.objects.select_for_update().get(pk=endpoint.pk)
    now = evaluated_at or timezone.now()
    policy_index = {rule.pk: rule for rule in policies}
    active_statuses = (EndpointAlert.STATUS_OPEN, EndpointAlert.STATUS_ACKNOWLEDGED)
    alerts = endpoint.alerts.filter(status__in=active_statuses, alert_type__in=TYPES.values(),
                                    is_temporary=False, source__in=('', SOURCE)).order_by('first_seen_at', 'pk')
    existing = {}
    for alert in alerts:
        existing.setdefault(alert.metadata.get('dedupe_key'), alert)
    owners = {alert.metadata.get('policy') for alert in existing.values() if alert.source == SOURCE}
    firing, current = _decisions(
        endpoint, [rule for rule in policies if rule.enabled or rule.pk in owners], now,
        latest_snapshot=latest_snapshot,
    )
    for key, alert in existing.items():
        if alert.source != SOURCE or key not in firing:
            continue
        next_rule = firing[key][0]
        owner = policy_index.get(alert.metadata.get('policy'))
        if owner and owner.enabled and SEVERITY.get(alert.severity, 3) < SEVERITY[next_rule.severity]:
            observation = current.get((key, alert.metadata.get('policy')))
            if not observation or observation[0].high > observation[1]:
                del firing[key]
    managed = set(firing)
    actions = []
    counts = dict(created=0, updated=0, resolved=0)
    for key, (rule, resource, reading) in firing.items():
        alert = existing.get(key)
        metadata = {'dedupe_key': key, 'policy': rule.key, 'policy_revision': rule.revision,
                    'metric': rule.metric, 'reading_at': reading.end.isoformat(),
                    'threshold': rule.threshold, 'value': reading.low, 'quality': 'current',
                    'notify_visual': rule.notify_visual, 'notify_sound': rule.notify_sound}
        unit = UNITS.get(rule.metric)
        description = (f'{reading.low:.1f} {unit} (limite {rule.threshold} {unit}).'
                       if unit else rule.get_antivirus_condition_display())
        if resource:
            metadata.update(disk_name=resource, used_percent=round(reading.low, 1),
                            free_percent=round(100 - reading.low, 1))
        changed = not alert or alert.source != SOURCE or alert.severity != rule.severity or alert.metadata.get('policy') != rule.key
        if alert and not changed and alert.metadata == metadata and alert.title == rule.name:
            continue
        counts['updated' if alert else 'created'] += 1
        if dry_run:
            actions.append(f'policy {rule.pk}: {endpoint.pk} {key}')
            continue
        creating = alert is None
        if creating:
            alert = EndpointAlert(endpoint=endpoint, alert_type=TYPES[rule.metric], first_seen_at=now)
        alert.title = rule.name
        alert.description = description
        alert.severity = rule.severity
        alert.last_seen_at = now
        alert.source = SOURCE
        alert.metadata = metadata
        if creating:
            alert.save()
        else:
            alert.save(update_fields=['title', 'description', 'severity', 'last_seen_at', 'source',
                                      'metadata', 'updated_at'])
        if changed:
            create_event(alert, AlertEvent.TYPE_CREATED if creating else AlertEvent.TYPE_UPDATED,
                         'Ocorrência avaliada por política.', metadata)
            audit_alert(alert, 'alert.created' if creating else 'alert.updated', alert.title, description)

    for key, alert in existing.items():
        if alert.source != SOURCE or key in firing:
            continue
        managed.add(key)
        rule = policy_index.get(alert.metadata.get('policy'))
        observation = current.get((key, alert.metadata.get('policy')))
        if not dry_run and (not rule or not rule.enabled) and (
            alert.metadata.get('notify_visual') or alert.metadata.get('notify_sound')
        ):
            alert.metadata = {**alert.metadata, 'notify_visual': False, 'notify_sound': False}
            alert.save(update_fields=['metadata', 'updated_at'])
        if not observation or observation[0].high > observation[1]:
            at = parse_datetime(alert.metadata.get('reading_at') or '')
            quality = 'current' if observation else 'unknown'
            if not observation and rule and rule.max_age_minutes and at and not _fresh(at, now, rule.max_age_minutes):
                quality = 'stale'
            if not dry_run and alert.metadata.get('quality') != quality:
                alert.metadata = {**alert.metadata, 'quality': quality}
                alert.save(update_fields=['metadata', 'updated_at'])
            continue
        counts['resolved'] += 1
        if dry_run:
            actions.append(f'policy resolve: {endpoint.pk} {key}')
            continue
        alert.status = EndpointAlert.STATUS_RESOLVED
        alert.resolved_at = now
        alert.resolution_type = EndpointAlert.RESOLUTION_AUTOMATIC
        alert.save(update_fields=['status', 'resolved_at', 'resolution_type', 'updated_at'])
        create_event(alert, AlertEvent.TYPE_RESOLVED_AUTOMATIC, 'Recuperação confirmada por evidência.')
        audit_alert(alert, 'alert.resolved_auto', alert.title, 'Recuperação confirmada por evidência.')
    return managed, counts, actions
