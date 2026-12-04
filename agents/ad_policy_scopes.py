"""Fail-closed Active Directory scopes for intelligent execution policies."""
import hashlib
import json
import re
import uuid
from collections import Counter
from datetime import timedelta

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Count, F, OuterRef, Q, Subquery
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Lower, Trim
from django.utils import timezone

from .models import (ADComputerEndpointBinding, ADComputerScopeSnapshot,
                     ADComputerScopeState, AgentMachine, AuditEvent, InventorySnapshot,
                     IntelligentExecutionPolicyRevision)

SELECTOR_KEYS = {'domains', 'ous', 'groups', 'endpoint_ids', 'include_sub_ous', 'include_nested_groups'}
LEGACY_SELECTOR_KEYS = SELECTOR_KEYS - {'include_sub_ous', 'include_nested_groups'}
MAX_SELECTOR_ITEMS = 500
MAX_SCOPE_COMPUTERS = 5000
SID_PATTERN = re.compile(r'^S-1-(?:[0-9]+)(?:-[0-9]+){1,15}$', re.IGNORECASE)


def _directory_config():
    return getattr(settings, 'AD_AUTH_CONFIG', {}) or {}


def _scope_limits():
    config = _directory_config()
    try:
        interval = int(config.get('COMPUTER_SCOPE_SYNC_INTERVAL_MINUTES', 15))
        max_age = int(config.get('COMPUTER_SCOPE_MAX_AGE_MINUTES', 30))
    except (TypeError, ValueError):
        raise ValueError('ad_scope_configuration_invalid') from None
    if not 1 <= interval <= 60 or not 1 <= max_age <= 30 or interval > max_age:
        raise ValueError('ad_scope_configuration_invalid')
    return interval, max_age


def _directory_enabled():
    config = _directory_config()
    return bool(config.get('ENABLED') and config.get('COMPUTER_DISCOVERY_ENABLED'))


def _configuration_digest():
    config = _directory_config()
    keys = ('SERVER_URI', 'DOMAIN', 'REALM', 'COMPUTER_SEARCH_BASE', 'COMPUTER_DISCOVERY_LIMIT',
            'COMPUTER_DISCOVERY_ENABLED', 'REQUIRE_TLS', 'COMPUTER_SCOPE_SYNC_INTERVAL_MINUTES',
            'COMPUTER_SCOPE_MAX_AGE_MINUTES')
    safe = {key: str(config.get(key) or '') for key in keys}
    return hashlib.sha256(json.dumps(safe, sort_keys=True).encode()).hexdigest()


def _normalize_sid(value):
    sid = str(value or '').strip().upper()
    if len(sid) > 184 or not SID_PATTERN.fullmatch(sid):
        raise ValueError('ad_scope_computer_identity_incomplete')
    return sid


def scope_uses_directory(scope_spec):
    if not isinstance(scope_spec, dict):
        return False
    for side in ('include', 'exclude'):
        selector = scope_spec.get(side, {})
        if isinstance(selector, dict) and any(selector.get(key) for key in ('domains', 'ous', 'groups')):
            return True
    return False


def _normalize_selector(value, *, directory):
    if not isinstance(value, dict) or set(value) not in (SELECTOR_KEYS, LEGACY_SELECTOR_KEYS):
        raise ValueError('invalid_ad_scope')
    normalized = {'domains': [], 'ous': [], 'groups': [], 'endpoint_ids': [],
                  'include_sub_ous': False, 'include_nested_groups': False}
    for key in ('include_sub_ous', 'include_nested_groups'):
        if key in value:
            if type(value[key]) is not bool:
                raise ValueError('invalid_ad_scope')
            normalized[key] = value[key]
    for key in ('domains', 'ous'):
        items = value[key]
        if not isinstance(items, list) or len(items) > MAX_SELECTOR_ITEMS:
            raise ValueError('invalid_ad_scope')
        if any(not isinstance(item, str) or not item.strip() or len(item) > 1024 for item in items):
            raise ValueError('invalid_ad_scope')
        normalized_items = {item.strip().casefold() for item in items}
        if key == 'domains':
            if any(not re.fullmatch(r'(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(?:\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?))*', item)
                   for item in normalized_items):
                raise ValueError('invalid_ad_scope')
        else:
            from ldap3.utils.dn import parse_dn
            for item in normalized_items:
                try:
                    parts = parse_dn(item, escape=True)
                except Exception:
                    raise ValueError('invalid_ad_scope') from None
                attributes = [name.casefold() for name, _value, _separator in parts]
                if not attributes or 'ou' not in attributes or any(name not in ('ou', 'dc') for name in attributes):
                    raise ValueError('invalid_ad_scope')
        normalized[key] = sorted(normalized_items)
    groups = value['groups']
    if not isinstance(groups, list) or len(groups) > MAX_SELECTOR_ITEMS:
        raise ValueError('invalid_ad_scope')
    seen_groups = set()
    for item in groups:
        if not isinstance(item, dict) or set(item) != {'object_guid', 'object_sid'}:
            raise ValueError('invalid_ad_scope')
        guid = str(item['object_guid']).strip().lower()
        try:
            guid = str(uuid.UUID(guid))
        except (ValueError, TypeError, AttributeError):
            raise ValueError('invalid_ad_scope') from None
        try:
            sid = _normalize_sid(item['object_sid'])
        except ValueError:
            raise ValueError('invalid_ad_scope') from None
        if (guid, sid) in seen_groups:
            raise ValueError('duplicate_ad_scope_group')
        seen_groups.add((guid, sid))
        normalized['groups'].append({'object_guid': guid, 'object_sid': sid})
    normalized['groups'].sort(key=lambda item: item['object_guid'])
    ids = value['endpoint_ids']
    if not isinstance(ids, list) or len(ids) > MAX_SELECTOR_ITEMS:
        raise ValueError('invalid_ad_scope')
    try:
        normalized['endpoint_ids'] = sorted({str(uuid.UUID(str(item))) for item in ids})
    except (ValueError, TypeError, AttributeError):
        raise ValueError('invalid_ad_scope') from None
    if len(normalized['endpoint_ids']) != len(ids):
        raise ValueError('duplicate_targets')
    return normalized


def normalize_scope_spec(value, *, allow_static=True):
    if value is None and allow_static:
        return None
    if not isinstance(value, dict) or set(value) != {'include', 'exclude'}:
        raise ValueError('invalid_ad_scope')
    include = _normalize_selector(value['include'], directory=True)
    exclude = _normalize_selector(value['exclude'], directory=True)
    if not any(include[key] for key in ('domains', 'ous', 'groups', 'endpoint_ids')):
        raise ValueError('empty_ad_scope')
    return {'include': include, 'exclude': exclude}


def current_scope_snapshot(now=None, *, required=True):
    now = now or timezone.now()
    if not _directory_enabled():
        if required:
            raise ValueError('ad_scope_discovery_disabled')
        return None
    state = ADComputerScopeState.objects.filter(pk=ADComputerScopeState.SCOPE_COMPUTERS).select_related(
        'current_snapshot').first()
    if not state or state.last_status != ADComputerScopeSnapshot.STATUS_COMPLETE:
        if required:
            raise ValueError('ad_scope_sync_incomplete')
        return None
    snapshot = state.current_snapshot
    if (not snapshot or not snapshot.active or snapshot.status != ADComputerScopeSnapshot.STATUS_COMPLETE
            or not snapshot.expires_at or snapshot.expires_at <= now
            or snapshot.configuration_sha256 != _configuration_digest()):
        if required:
            raise ValueError('ad_scope_snapshot_stale')
        return None
    return snapshot


def _domain_from_dn(dn):
    from ldap3.utils.dn import parse_dn
    try:
        parts = parse_dn(dn, escape=True)
    except Exception:
        return ''
    labels = [value for name, value, _separator in parts if name.casefold() == 'dc']
    return '.'.join(labels).casefold()


def _matches_ad(record, selector):
    if selector['domains'] and str(record.get('domain_dns', '')).casefold() in selector['domains']:
        return True
    record_ou_dn = str(record.get('ou_dn') or '').casefold()
    for selected_ou_dn in selector['ous']:
        if record_ou_dn == selected_ou_dn or (selector['include_sub_ous']
                and record_ou_dn.endswith(',' + selected_ou_dn)):
            return True
    if selector['groups']:
        source = record.get('group_identities', []) if selector['include_nested_groups'] else record.get(
            'direct_group_identities', [])
        memberships = {str(row.get('object_guid', '')).lower(): str(row.get('object_sid', '')).upper()
                       for row in source if isinstance(row, dict)}
        if any(memberships.get(group['object_guid']) == group['object_sid'] for group in selector['groups']):
            return True
    return False


def _protected_scope_reason(endpoint, record=None, groups_by_endpoint=None, inventory_by_endpoint=None, now=None):
    from .automation import QUARANTINE
    from .stable_rollout import EXCLUDED_GROUPS
    now = now or timezone.now()
    if (not endpoint.is_active or endpoint.has_terminal_lifecycle or not endpoint.machine_id
            or endpoint.is_pilot_endpoint or endpoint.hostname.upper().split('.')[0] in QUARANTINE):
        return 'protected_endpoint'
    ad_os = str((record or {}).get('operating_system') or '').casefold()
    if 'server' in ad_os or 'server' in str(endpoint.os_name or '').casefold():
        return 'server_excluded'
    if record and record.get('enabled') is not True:
        return 'ad_computer_disabled_or_unknown'
    dn = str((record or {}).get('distinguished_name') or '').casefold()
    if any(part in {'lab', 'laboratory', 'laboratorio', 'test', 'testing', 'homologation', 'homologacao'}
           for name, part, _sep in _parse_dn_safe(dn) if name.casefold() == 'ou'):
        return 'laboratory_excluded'
    ad_groups = {str(row.get('name') or '').strip().casefold().replace(' ', '-')
                 for row in (record or {}).get('group_identities', []) if isinstance(row, dict)}
    endpoint_groups = (groups_by_endpoint or {}).get(endpoint.pk, set())
    if (ad_groups | endpoint_groups) & EXCLUDED_GROUPS:
        return 'protected_endpoint_group'
    latest = (inventory_by_endpoint or {}).get(endpoint.pk)
    raw = latest.raw_payload if latest and isinstance(latest.raw_payload, dict) else {}
    observed_at = latest.received_at if latest else None
    if (not observed_at or observed_at > now + timedelta(seconds=30)
            or now - observed_at > timedelta(minutes=15)
            or str(raw.get('machine_id') or '').casefold() != endpoint.machine_id.casefold()
            or str(raw.get('agent_version') or '') != str(endpoint.agent_version or '')):
        return 'machine_type_unconfirmed'
    collections = raw.get('collections') if isinstance(raw.get('collections'), dict) else {}
    system = collections.get('system') if isinstance(collections.get('system'), dict) else {}
    machine_type = str(system.get('machine_type') or '').strip().casefold().replace(' ', '_')
    if machine_type in {'server', 'virtual_machine', 'vm', 'hypervisor', 'unknown'}:
        return 'protected_endpoint_type'
    if machine_type not in {'workstation', 'notebook', 'desktop'}:
        return 'machine_type_unconfirmed'
    hardware_identity = f'{endpoint.manufacturer} {endpoint.model}'.casefold()
    if any(marker in hardware_identity for marker in ('virtual machine', 'vmware', 'virtualbox',
            'virtual box', 'qemu', 'kvm', 'hyper-v', 'proxmox', 'xen', 'parallels')):
        return 'protected_endpoint_type'
    return ''


def _parse_dn_safe(value):
    from ldap3.utils.dn import parse_dn
    try:
        return parse_dn(value, escape=True)
    except Exception:
        return []


def _batch_endpoint_identities(endpoints):
    """Build identity proofs in bounded queries instead of endpoint-level lookups."""
    if not endpoints:
        return {}, set()
    from .automation import QUARANTINE
    from .identity import normalized_domain, normalized_hostname
    machine_keys = {str(endpoint.machine_id).strip().casefold() for endpoint in endpoints if endpoint.machine_id}
    host_keys, domain_keys = set(), set()
    for endpoint in endpoints:
        domain = normalized_domain(endpoint.domain)
        host = normalized_hostname(endpoint.hostname, domain)
        domain_keys.update((domain, domain + '.'))
        host_keys.update((host, host + '.', host + '.' + domain, host + '.' + domain + '.'))
    duplicate_machine_ids = set(AgentMachine.objects.annotate(identity_key=Lower(Trim('machine_id')))
        .filter(identity_key__in=machine_keys).values('identity_key').annotate(n=Count('pk'))
        .filter(n__gt=1).values_list('identity_key', flat=True))
    name_rows = AgentMachine.objects.annotate(identity_hostname=Lower(Trim('hostname')),
        identity_domain=Lower(Trim('domain'))).filter(identity_hostname__in=host_keys,
        identity_domain__in=domain_keys).values_list('hostname', 'domain')
    name_counts = Counter((normalized_hostname(host, domain), normalized_domain(domain))
                          for host, domain in name_rows)
    identity_map = {}
    invalid = set()
    for endpoint in endpoints:
        host = normalized_hostname(endpoint.hostname, endpoint.domain)
        domain = normalized_domain(endpoint.domain)
        key = str(endpoint.machine_id or '').strip().casefold()
        if (not key or key in duplicate_machine_ids or not host or name_counts[(host, domain)] != 1
                or endpoint.has_terminal_lifecycle or endpoint.hostname.upper().split('.')[0] in QUARANTINE):
            invalid.add(endpoint.pk)
            continue
        identity_map[endpoint.pk] = {'id': str(endpoint.pk), 'machine_id': endpoint.machine_id,
                                     'hostname': endpoint.hostname, 'domain': endpoint.domain}
    return identity_map, invalid


def resolve_scope_spec(scope_spec, now=None, *, snapshot=None):
    """Return unique endpoint identities plus AD object proof for the current scope."""
    now = now or timezone.now()
    spec = normalize_scope_spec(scope_spec, allow_static=False)
    include, exclude = spec['include'], spec['exclude']
    uses_directory = scope_uses_directory(spec)
    if uses_directory:
        snapshot = snapshot or current_scope_snapshot(now)
        records = snapshot.computers
    else:
        records = []
    records_by_guid = {str(row.get('object_guid', '')).lower(): row for row in records}
    group_selectors = include['groups'] or exclude['groups']
    if uses_directory and group_selectors and any('direct_group_identities' not in row for row in records):
        raise ValueError('ad_scope_group_membership_incomplete')
    endpoints_by_id = {}
    binding_rows = []
    bindings_by_guid = {}
    if uses_directory:
        binding_rows = list(ADComputerEndpointBinding.objects.filter(active=True,
            object_guid__in=records_by_guid).select_related('endpoint'))
        bindings_by_guid = {row.object_guid.lower(): row for row in binding_rows}
        group_index = {str(row.get('object_guid', '')).lower(): str(row.get('object_sid', '')).upper()
                       for row in (snapshot.groups if snapshot else []) if isinstance(row, dict)}
        for record in records:
            for group in record.get('group_identities', []) + record.get('direct_group_identities', []):
                if isinstance(group, dict) and group.get('object_guid'):
                    group_index.setdefault(str(group['object_guid']).lower(), str(group.get('object_sid', '')).upper())
        for group in include['groups'] + exclude['groups']:
            if group_index.get(group['object_guid'].lower()) != group['object_sid'].upper():
                raise ValueError('ad_scope_group_identity_unavailable')
        for record in records:
            guid = str(record.get('object_guid', '')).lower()
            sid = str(record.get('object_sid', '')).upper()
            binding = bindings_by_guid.get(guid)
            if not binding or binding.object_sid.upper() != sid:
                continue
            endpoint = binding.endpoint
            if (binding.endpoint_uuid_snapshot != endpoint.pk
                    or binding.machine_id_snapshot.casefold() != endpoint.machine_id.casefold()
                    or (binding.domain_dns and record.get('domain_dns')
                        and binding.domain_dns.casefold() != record['domain_dns'].casefold())
                    or not endpoint.machine_id):
                continue
            if not record.get('enabled', False):
                continue
            endpoints_by_id[endpoint.pk] = endpoint
    for endpoint_id in include['endpoint_ids']:
        endpoints_by_id.setdefault(uuid.UUID(endpoint_id), None)
    requested_ids = [pk for pk, endpoint in endpoints_by_id.items() if endpoint is None]
    manual_endpoints = AgentMachine.objects.filter(pk__in=requested_ids).prefetch_related('rollout_groups')
    endpoints_by_id.update({endpoint.pk: endpoint for endpoint in manual_endpoints})
    endpoint_rows = list(AgentMachine.objects.filter(pk__in=endpoints_by_id).prefetch_related('rollout_groups'))
    endpoints_by_id = {endpoint.pk: endpoint for endpoint in endpoint_rows}
    identities, invalid_identity_ids = _batch_endpoint_identities(endpoint_rows)
    latest_inventory = InventorySnapshot.objects.filter(machine_id=OuterRef('machine_id'))
    if connection.vendor == 'postgresql':
        latest_inventory = latest_inventory.annotate(
            payload_source=KeyTextTransform('snapshot_source', 'raw_payload'),
            payload_machine_id=KeyTextTransform('machine_id', 'raw_payload'),
            payload_agent_version=KeyTextTransform('agent_version', 'raw_payload'),
        ).filter(payload_source='heartbeat',
            payload_machine_id=OuterRef('machine__machine_id'),
            payload_agent_version=OuterRef('machine__agent_version'),
        )
    else:
        latest_inventory = latest_inventory.filter(raw_payload__snapshot_source='heartbeat',
            raw_payload__machine_id=OuterRef('machine__machine_id'),
            raw_payload__agent_version=OuterRef('machine__agent_version'),
        )
    latest_inventory = latest_inventory.order_by('-received_at', '-pk').values('pk')[:1]
    inventory_rows = InventorySnapshot.objects.filter(machine_id__in=endpoints_by_id).annotate(
        latest_heartbeat_id=Subquery(latest_inventory)).filter(pk=F('latest_heartbeat_id'))
    inventory_by_endpoint = {}
    for item in inventory_rows:
        inventory_by_endpoint.setdefault(item.machine_id, item)
    rollout_groups = {}
    for endpoint in endpoint_rows:
        rollout_groups[endpoint.pk] = {str(group.slug).casefold() for group in endpoint.rollout_groups.all()}
    inventory_by_endpoint = {endpoint.pk: inventory_by_endpoint.get(endpoint.pk) for endpoint in endpoint_rows}
    bindings_by_endpoint = {row.endpoint_id: row for row in binding_rows}

    included = {}
    manual_exclusions = set(exclude['endpoint_ids'])
    excluded_reasons = Counter()
    for endpoint_pk, endpoint in endpoints_by_id.items():
        endpoint_id = str(endpoint_pk)
        if not endpoint or endpoint_id in manual_exclusions or endpoint_pk in invalid_identity_ids:
            continue
        record = None
        ad_identity = None
        binding = bindings_by_endpoint.get(endpoint_pk) if uses_directory else None
        if binding:
            record = records_by_guid.get(binding.object_guid.lower())
            if not record or str(record.get('object_sid', '')).upper() != binding.object_sid.upper():
                continue
            ad_identity = {'object_guid': binding.object_guid.lower(), 'object_sid': binding.object_sid.upper(),
                           'domain_dns': record.get('domain_dns', ''), 'snapshot_id': str(snapshot.pk)}
        protection_reason = _protected_scope_reason(endpoint, record, rollout_groups,
            inventory_by_endpoint, now=now)
        if protection_reason:
            excluded_reasons[protection_reason] += 1
            continue
        if record and uses_directory:
            if _matches_ad(record, exclude):
                excluded_reasons['scope_excluded'] += 1
                continue
            if not _matches_ad(record, include) and endpoint_id not in include['endpoint_ids']:
                continue
        elif scope_uses_directory(exclude):
            # An AD exclusion cannot be evaluated against an unbound manual target.
            excluded_reasons['ad_exclusion_unverifiable'] += 1
            continue
        elif endpoint_id not in include['endpoint_ids']:
            continue
        if not ad_identity and endpoint_id not in include['endpoint_ids']:
            continue
        included[endpoint_id] = {'target': identities[endpoint_pk], 'ad_identity': ad_identity}
    return {'snapshot_id': str(snapshot.pk) if uses_directory else None,
            'targets': [included[key] for key in sorted(included)],
            'unbound_count': sum(1 for record in records if _matches_ad(record, include)
                and not _matches_ad(record, exclude)
                and str(record.get('object_guid', '')).lower() not in bindings_by_guid) if uses_directory else 0,
            'excluded_reason_counts': dict(excluded_reasons)}


def endpoint_scope_authorized(revision, endpoint, occurrence_ad_identity=None, now=None):
    """Revalidate current dynamic membership and the occurrence's AD identity proof."""
    from .automation import endpoint_identity
    now = now or timezone.now()
    try:
        current = resolve_scope_spec(revision.scope_spec, now)
        endpoint_identity(endpoint)
    except (ValueError, TypeError):
        return False
    row = next((item for item in current['targets']
                if item['target']['id'] == str(endpoint.pk)), None)
    if not row:
        return False
    if occurrence_ad_identity:
        current_ad = row.get('ad_identity')
        return bool(current_ad and current_ad.get('object_guid') == occurrence_ad_identity.get('object_guid')
                    and current_ad.get('object_sid') == occurrence_ad_identity.get('object_sid'))
    # A manually selected endpoint has its own UUID/Machine ID proof and remains independent of AD.
    return str(endpoint.pk) in revision.scope_spec.get('include', {}).get('endpoint_ids', [])


def serialize_scope_catalog(now=None):
    snapshot = current_scope_snapshot(now)
    records = snapshot.computers
    config = _directory_config()
    search_base = str(config.get('COMPUTER_SEARCH_BASE') or '').strip()
    base_domain = _domain_from_dn(search_base) if search_base else ''
    domains = {row.get('domain_dns', '') for row in records if row.get('domain_dns')}
    if base_domain:
        domains.add(base_domain)
    ous = {row.get('ou_dn', '').casefold() for row in records if row.get('ou_dn')}
    if search_base and search_base.casefold().startswith('ou='):
        ous.add(search_base.casefold())
    groups = {item['object_guid']: item for item in snapshot.groups
              if isinstance(item, dict) and item.get('object_guid') and item.get('object_sid')}
    for row in records:
        for item in row.get('group_identities', []):
            if isinstance(item, dict) and item.get('object_guid') and item.get('object_sid'):
                groups[item['object_guid']] = item
    active_bindings = list(ADComputerEndpointBinding.objects.filter(active=True).select_related('endpoint'))
    bindings = {row.object_guid.lower(): row for row in active_bindings}
    computers = []
    for row in records:
        binding = bindings.get(str(row.get('object_guid', '')).lower())
        computers.append({
            'object_guid': row.get('object_guid'), 'object_sid': row.get('object_sid'),
            'domain_dns': row.get('domain_dns'), 'distinguished_name': row.get('distinguished_name'),
            'hostname': row.get('hostname'), 'fqdn': row.get('fqdn'),
            'operating_system': row.get('operating_system'), 'enabled': row.get('enabled'),
            'groups': row.get('group_identities', []),
            'binding_id': str(binding.pk) if binding else None,
            'endpoint_id': str(binding.endpoint_id) if binding else None,
            'machine_id': binding.endpoint.machine_id if binding else None,
        })
    return {'snapshot_id': str(snapshot.pk), 'synchronized_at': snapshot.completed_at.isoformat(),
            'expires_at': snapshot.expires_at.isoformat(), 'domains': sorted(filter(None, domains)),
            'ous': sorted(filter(None, ous)),
            'groups': sorted(groups.values(), key=lambda item: item['object_guid']),
            'active_bindings': [{'binding_id': str(row.pk), 'object_guid': row.object_guid,
                'object_sid': row.object_sid, 'endpoint_id': str(row.endpoint_id),
                'endpoint_uuid_snapshot': str(row.endpoint_uuid_snapshot),
                'machine_id': row.machine_id_snapshot} for row in active_bindings],
            'computers': computers,
            'complete': True}


@transaction.atomic
def bind_ad_computer(user, *, endpoint_id, machine_id, object_guid, object_sid, reason,
                     confirmed=False, replace_binding_ids=None, now=None):
    from .automation import authorize, endpoint_identity
    authorize(user, 'manage_adcomputerscopebinding')
    now = now or timezone.now()
    reason = str(reason or '').strip()
    if not 8 <= len(reason) <= 500:
        raise ValueError('ad_scope_binding_reason_required')
    if confirmed is not True:
        raise ValueError('ad_scope_binding_confirmation_required')
    if replace_binding_ids is None:
        replace_binding_ids = []
    if not isinstance(replace_binding_ids, list) or len(replace_binding_ids) > 10:
        raise ValueError('ad_scope_binding_invalid')
    try:
        parsed_replacements = [str(uuid.UUID(str(value))) for value in replace_binding_ids]
    except (ValueError, TypeError, AttributeError):
        raise ValueError('ad_scope_binding_invalid') from None
    if len(set(parsed_replacements)) != len(parsed_replacements):
        raise ValueError('ad_scope_binding_invalid')
    replace_binding_ids = sorted(parsed_replacements)
    try:
        guid = str(uuid.UUID(str(object_guid)))
    except (ValueError, TypeError, AttributeError):
        raise ValueError('ad_scope_binding_invalid') from None
    try:
        sid = _normalize_sid(object_sid)
    except ValueError:
        raise ValueError('ad_scope_binding_invalid') from None
    snapshot = current_scope_snapshot(now)
    record = next((item for item in snapshot.computers
                   if str(item.get('object_guid', '')).lower() == guid and
                   str(item.get('object_sid', '')).upper() == sid), None)
    if not record:
        raise ValueError('ad_scope_object_not_in_current_snapshot')
    endpoint = AgentMachine.objects.select_for_update().filter(pk=endpoint_id).first()
    if (not endpoint or not machine_id or endpoint.machine_id.casefold() != str(machine_id).strip().casefold()
            or AgentMachine.objects.filter(machine_id__iexact=endpoint.machine_id).exclude(pk=endpoint.pk).exists()):
        raise ValueError('endpoint_identity_changed')
    endpoint_identity(endpoint)
    if endpoint.domain and record.get('domain_dns') and endpoint.domain.casefold() != record['domain_dns'].casefold():
        raise ValueError('ad_scope_domain_mismatch')
    old_bindings = list(ADComputerEndpointBinding.objects.select_for_update().filter(
        models_q_active()).filter(Q(object_guid=guid) | Q(object_sid=sid) | Q(endpoint=endpoint)).order_by('pk'))
    replaced_ids = [str(row.pk) for row in old_bindings]
    conflicting_ids = sorted(str(row.pk) for row in old_bindings
                             if row.object_guid.lower() != guid or row.object_sid.upper() != sid.upper()
                             or row.endpoint_id != endpoint.pk or row.endpoint_uuid_snapshot != endpoint.pk
                             or row.machine_id_snapshot.casefold() != endpoint.machine_id.casefold())
    if conflicting_ids and replace_binding_ids != conflicting_ids:
        raise ValueError('ad_scope_binding_conflict_confirmation_required')
    if not conflicting_ids and replace_binding_ids:
        raise ValueError('ad_scope_binding_conflict_changed')
    for old_binding in old_bindings:
        old_binding.active = False
        old_binding.save(update_fields=['active'])
    binding = ADComputerEndpointBinding.objects.create(
        object_guid=guid, object_sid=sid, domain_dns=record.get('domain_dns', ''),
        endpoint=endpoint, endpoint_uuid_snapshot=endpoint.pk,
        machine_id_snapshot=endpoint.machine_id, verified_at=now,
        verified_by=user, verification_reason=reason)
    AuditEvent.objects.create(event_type='execution_policy.ad_scope_endpoint_bound',
        title='Identidade AD vinculada ao endpoint',
        description='Vínculo explícito entre objeto de computador AD e identidade NightOwl.',
        actor_type=AuditEvent.ACTOR_USER, actor_name=user.get_username(), endpoint=endpoint,
        metadata={'binding_id': str(binding.pk), 'object_guid': guid, 'object_sid': sid,
                  'domain_dns': record.get('domain_dns', ''), 'machine_id': endpoint.machine_id,
                  'replaced_binding_ids': replaced_ids, 'conflict_reassignment_confirmed': bool(conflicting_ids),
                  'confirmation': True, 'reason': reason[:500]})
    return binding


@transaction.atomic
def unbind_ad_computer(user, *, binding_id, reason):
    from .automation import authorize
    authorize(user, 'manage_adcomputerscopebinding')
    reason = str(reason or '').strip()
    if not 8 <= len(reason) <= 500:
        raise ValueError('ad_scope_binding_reason_required')
    binding = ADComputerEndpointBinding.objects.select_for_update().filter(
        pk=binding_id, active=True).first()
    if not binding:
        raise ValueError('ad_scope_binding_not_found')
    binding.active = False
    binding.save(update_fields=['active'])
    AuditEvent.objects.create(event_type='execution_policy.ad_scope_endpoint_unbound',
        title='Vínculo AD removido',
        description='Vínculo entre computador AD e endpoint NightOwl desativado.',
        actor_type=AuditEvent.ACTOR_USER, actor_name=user.get_username(), endpoint=binding.endpoint,
        metadata={'binding_id': str(binding.pk), 'object_guid': binding.object_guid,
                  'object_sid': binding.object_sid, 'machine_id': binding.machine_id_snapshot,
                  'reason': reason[:500]})
    return binding


def models_q_active():
    from django.db.models import Q
    return Q(active=True)


def synchronize_ad_scope_snapshot(now=None, *, force=False):
    """Refresh via the existing job runner; only a complete LDAP read is activated."""
    now = now or timezone.now()
    if not _directory_enabled():
        return {'status': 'disabled'}
    interval, max_age = _scope_limits()
    sync_configuration_sha256 = _configuration_digest()
    token = uuid.uuid4()
    with transaction.atomic():
        state, _ = ADComputerScopeState.objects.get_or_create(
            scope_key=ADComputerScopeState.SCOPE_COMPUTERS)
        state = ADComputerScopeState.objects.select_for_update().get(pk=state.pk)
        if state.lease_expires_at and state.lease_expires_at > now:
            return {'status': 'already_running'}
        if (not force and state.last_attempt_at
                and state.last_attempt_at > now - timedelta(minutes=interval)):
            return {'status': state.last_status or 'not_due'}
        state.last_attempt_at = now
        state.last_status = 'syncing'
        state.last_error_code = ''
        state.lease_token = token
        state.lease_expires_at = now + timedelta(minutes=10)
        state.save(update_fields=['last_attempt_at', 'last_status', 'last_error_code',
                                  'lease_token', 'lease_expires_at'])
    try:
        from access_inventory.services.ad_computer_discovery import (
            discover_ad_computer_groups, discover_ad_computers, expand_computer_group_memberships)
        groups = discover_ad_computer_groups(max_groups=20000)
        computers = expand_computer_group_memberships(
            discover_ad_computers(require_complete=True), groups=groups, max_group_reads=10000,
            max_duration_seconds=480)
        if len(computers) > MAX_SCOPE_COMPUTERS:
            raise ValueError('ad_scope_computer_limit_exceeded')
        normalized = []
        for item in computers:
            guid = str(item.get('object_guid') or '').lower()
            sid = _normalize_sid(item.get('sid'))
            dn = str(item.get('distinguished_name') or '')
            try:
                guid = str(uuid.UUID(guid))
            except (ValueError, TypeError, AttributeError):
                raise ValueError('ad_scope_computer_identity_incomplete') from None
            domain = _domain_from_dn(dn)
            if not domain:
                raise ValueError('ad_scope_computer_identity_incomplete')
            normalized.append({'object_guid': guid, 'object_sid': sid, 'domain_dns': domain,
                'distinguished_name': dn, 'fqdn': item.get('fqdn', ''), 'hostname': item.get('hostname', ''),
                'ou_dn': str(item.get('ou_dn', '')).casefold(), 'enabled': item.get('enabled') is True,
                'operating_system': item.get('operating_system', ''),
                'group_identities': item.get('group_identities', []),
                'direct_group_identities': item.get('direct_group_identities', []),
                'primary_group_sid': item.get('primary_group_sid', '')})
        normalized_groups = [{key: group.get(key) for key in
            ('object_guid', 'object_sid', 'name', 'distinguished_name')} for group in groups]
        content = json.dumps({'computers': normalized, 'groups': normalized_groups},
                             sort_keys=True, separators=(',', ':'), ensure_ascii=True)
        completed = timezone.now()
        if _configuration_digest() != sync_configuration_sha256:
            raise ValueError('ad_scope_configuration_changed_during_sync')
        with transaction.atomic():
            state = ADComputerScopeState.objects.select_for_update().get(pk=ADComputerScopeState.SCOPE_COMPUTERS)
            if state.lease_token != token:
                raise ValueError('ad_scope_sync_lease_lost')
            snapshot = ADComputerScopeSnapshot.objects.create(status=ADComputerScopeSnapshot.STATUS_COMPLETE,
                started_at=now, completed_at=completed, expires_at=completed + timedelta(minutes=max_age),
                configuration_sha256=sync_configuration_sha256,
                content_sha256=hashlib.sha256(content.encode()).hexdigest(), computers=normalized,
                groups=normalized_groups,
                warnings=[], active=False)
            ADComputerScopeSnapshot.objects.filter(active=True).update(active=False)
            snapshot.active = True
            snapshot.save(update_fields=['active'])
            state.current_snapshot = snapshot
            state.last_status = ADComputerScopeSnapshot.STATUS_COMPLETE
            state.last_error_code = ''
            state.lease_token = None
            state.lease_expires_at = None
            state.save(update_fields=['current_snapshot', 'last_status', 'last_error_code',
                                      'lease_token', 'lease_expires_at'])
            AuditEvent.objects.create(event_type='execution_policy.ad_scope_sync_completed',
                title='Sincronização de escopo AD concluída',
                description='Snapshot completo de computadores e grupos AD ativado.',
                actor_type=AuditEvent.ACTOR_SCHEDULER, actor_name='process_job_automations',
                metadata={'snapshot_id': str(snapshot.pk), 'computer_count': len(normalized),
                          'group_count': len(normalized_groups), 'content_sha256': snapshot.content_sha256})
        return {'status': 'complete', 'snapshot_id': str(snapshot.pk), 'computer_count': len(normalized),
                'group_count': len(normalized_groups)}
    except Exception as error:
        code = str(error) if type(error) is ValueError and str(error).replace('_', '').isalnum() else 'ad_scope_sync_failed'
        with transaction.atomic():
            state = ADComputerScopeState.objects.select_for_update().get(pk=ADComputerScopeState.SCOPE_COMPUTERS)
            if state.lease_token == token:
                ADComputerScopeSnapshot.objects.create(status=ADComputerScopeSnapshot.STATUS_INCOMPLETE,
                    started_at=now, completed_at=timezone.now(), configuration_sha256=_configuration_digest(),
                    computers=[], warnings=[], error_code=code, active=False)
                state.last_status = ADComputerScopeSnapshot.STATUS_INCOMPLETE
                state.last_error_code = code
                state.lease_token = None
                state.lease_expires_at = None
                state.save(update_fields=['last_status', 'last_error_code', 'lease_token', 'lease_expires_at'])
                AuditEvent.objects.create(event_type='execution_policy.ad_scope_sync_incomplete',
                    title='Sincronização de escopo AD incompleta',
                    description='A leitura incompleta foi registrada sem substituir o último snapshot completo.',
                    actor_type=AuditEvent.ACTOR_SCHEDULER, actor_name='process_job_automations',
                    metadata={'error_code': code})
        return {'status': 'incomplete', 'error_code': code}


def synchronize_if_due(now=None):
    now = now or timezone.now()
    revisions = IntelligentExecutionPolicyRevision.objects.filter(
        policy__automation_definition__state='active').only('scope_spec').iterator(chunk_size=500)
    if not any(scope_uses_directory(item.scope_spec) for item in revisions):
        return {'status': 'not_configured'}
    state = ADComputerScopeState.objects.select_related('current_snapshot').filter(
        pk=ADComputerScopeState.SCOPE_COMPUTERS).first()
    stale_configuration = bool(state and state.current_snapshot and
                                state.current_snapshot.configuration_sha256 != _configuration_digest())
    expired = bool(state and state.current_snapshot and state.current_snapshot.expires_at
                   and state.current_snapshot.expires_at <= now)
    return synchronize_ad_scope_snapshot(now, force=stale_configuration or expired)
