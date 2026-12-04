from datetime import datetime, timedelta, timezone
import time

from ldap3.utils.dn import parse_dn
from ldap3.core.exceptions import LDAPInvalidDnError

from config import ad_ldap


COMPUTER_FILTER = '(objectCategory=computer)'
PAGED_RESULTS_OID = '1.2.840.113556.1.4.319'
PAGE_SIZE = 100
MAX_LIMIT = 5000
ATTRIBUTES = (
    'name', 'dNSHostName', 'distinguishedName', 'operatingSystem',
    'operatingSystemVersion', 'userAccountControl', 'lastLogonTimestamp',
    'objectSid', 'objectGUID', 'memberOf', 'primaryGroupID',
)
FILETIME_EPOCH = datetime(1601, 1, 1, tzinfo=timezone.utc)


def _single_ldap_value(value):
    if isinstance(value, (list, tuple)):
        return value[0] if value else None
    return value


def _values(value):
    if isinstance(value, (list, tuple, set)):
        return value
    return [] if value is None else [value]


def _text(value):
    value = _single_ldap_value(value)
    return str(value).strip() if value is not None else ''


def normalize_fqdn(value):
    return _text(value).rstrip('.').casefold()


def normalize_hostname(value):
    return _text(value).rstrip('.').split('.', 1)[0].casefold()


def project_ou(distinguished_name):
    try:
        components = parse_dn(distinguished_name, escape=True)
    except (TypeError, ValueError, LDAPInvalidDnError):
        return '', ''
    first_ou = next((index for index, (name, _value, _separator) in enumerate(components)
                     if name.casefold() == 'ou'), None)
    if first_ou is None:
        return '', ''
    ou_name = components[first_ou][1]
    ou_dn = ''.join(f'{name}={value}{separator}' for name, value, separator in components[first_ou:])
    return ou_name, ou_dn


def _filetime_iso(value):
    value = _single_ldap_value(value)
    if isinstance(value, datetime):
        moment = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
        return moment.isoformat() if moment > FILETIME_EPOCH else None
    raw = _text(value)
    try:
        ticks = int(raw)
        if ticks <= 0:
            return None
        return (FILETIME_EPOCH + timedelta(microseconds=ticks // 10)).isoformat()
    except (ValueError, OverflowError):
        return None


def _guid(value):
    value = _single_ldap_value(value)
    try:
        if isinstance(value, bytes) and len(value) == 16:
            import uuid
            return str(uuid.UUID(bytes_le=value))
        text = _text(value).strip('{}').lower()
        import uuid
        return str(uuid.UUID(text))
    except (ValueError, TypeError, AttributeError):
        return ''


def _sid(value):
    value = _single_ldap_value(value)
    if isinstance(value, bytes) and len(value) >= 8:
        revision, count = value[0], value[1]
        if len(value) != 8 + count * 4:
            return ''
        authority = int.from_bytes(value[2:8], 'big')
        subauthorities = [int.from_bytes(value[8 + offset * 4:12 + offset * 4], 'little')
                          for offset in range(count)]
        return 'S-%s-%s%s' % (revision, authority,
                              ''.join('-%s' % item for item in subauthorities))
    return _text(value)


def _computer(entry):
    attrs = entry.entry_attributes_as_dict
    if any(str(key).casefold().startswith('memberof;range=') for key in attrs):
        raise ad_ldap.ActiveDirectoryUnavailable('Associação de grupos AD incompleta.')
    distinguished_name = _text(attrs.get('distinguishedName')) or _text(entry.entry_dn)
    ou_name, ou_dn = project_ou(distinguished_name)
    fqdn = normalize_fqdn(attrs.get('dNSHostName'))
    hostname = normalize_hostname(attrs.get('name') or fqdn)
    try:
        uac = int(_text(attrs.get('userAccountControl')))
    except ValueError:
        uac = None
    sid = _sid(attrs.get('objectSid'))
    try:
        primary_group_id = int(_text(attrs.get('primaryGroupID')))
        domain_sid = '-'.join(sid.split('-')[:-1])
        primary_group_sid = f'{domain_sid}-{primary_group_id}' if domain_sid and primary_group_id > 0 else ''
    except (TypeError, ValueError):
        primary_group_sid = ''
    return {
        'hostname': hostname, 'fqdn': fqdn, 'distinguished_name': distinguished_name,
        'ou_name': ou_name, 'ou_dn': ou_dn,
        'object_guid': _guid(attrs.get('objectGUID')),
        'member_of_dns': sorted({_text(item).casefold() for item in _values(attrs.get('memberOf'))
                                 if _text(item)}),
        'operating_system': _text(attrs.get('operatingSystem')),
        'operating_system_version': _text(attrs.get('operatingSystemVersion')),
        'enabled': None if uac is None else not bool(uac & 2),
        'last_logon_at': _filetime_iso(attrs.get('lastLogonTimestamp')),
        'sid': sid, 'primary_group_sid': primary_group_sid,
    }


def discover_ad_computers(*, require_complete=False):
    config = ad_ldap.ad_config()
    if not config.get('COMPUTER_DISCOVERY_ENABLED'):
        raise ad_ldap.ActiveDirectoryConfigError('Descoberta de computadores AD desabilitada.')
    base = str(config.get('COMPUTER_SEARCH_BASE') or '').strip()
    if not base:
        raise ad_ldap.ActiveDirectoryConfigError('AD_COMPUTER_SEARCH_BASE nao configurada.')
    try:
        limit = int(config.get('COMPUTER_DISCOVERY_LIMIT', 500))
        timeout = int(config.get('TIMEOUT', 8))
    except (TypeError, ValueError):
        raise ad_ldap.ActiveDirectoryConfigError('Limite ou timeout AD invalido.') from None
    if not 1 <= limit <= MAX_LIMIT or timeout < 1:
        raise ad_ldap.ActiveDirectoryConfigError('Limite ou timeout AD invalido.')
    ad_ldap.require_secure_ad_transport()

    try:
        conn = ad_ldap.service_connection()
    except Exception:
        raise ad_ldap.ActiveDirectoryUnavailable('Conexao para descoberta AD falhou.') from None
    computers = []
    cookie = None
    seen_cookies = set()
    try:
        for _ in range(limit + 1):
            page_size = min(PAGE_SIZE, limit - len(computers))
            conn.search(
                search_base=base, search_filter=COMPUTER_FILTER,
                search_scope=ad_ldap.SUBTREE, attributes=list(ATTRIBUTES),
                paged_size=page_size,
                paged_cookie=cookie, time_limit=timeout,
            )
            result = conn.result or {}
            if result.get('result') != 0:
                raise ad_ldap.ActiveDirectoryUnavailable('Busca de computadores AD falhou.')
            controls = result.get('controls') or {}
            control = controls.get(PAGED_RESULTS_OID) if isinstance(controls, dict) else None
            control_value = control.get('value') if isinstance(control, dict) else None
            if not isinstance(control_value, dict) or 'cookie' not in control_value:
                raise ad_ldap.ActiveDirectoryUnavailable('Controle de paginacao AD ausente.')
            next_cookie = control_value['cookie']
            if not isinstance(next_cookie, (bytes, str)):
                raise ad_ldap.ActiveDirectoryUnavailable('Cookie de paginacao AD invalido.')
            page_entries = conn.entries
            for entry in page_entries:
                computers.append(_computer(entry))
                if len(computers) >= limit:
                    if require_complete and next_cookie:
                        raise ad_ldap.ActiveDirectoryUnavailable(
                            'Limite de computadores AD excedido antes do fim da paginacao.')
                    return computers
            if not next_cookie:
                return computers
            if next_cookie in seen_cookies:
                raise ad_ldap.ActiveDirectoryUnavailable('Paginacao AD invalida.')
            seen_cookies.add(next_cookie)
            cookie = next_cookie
        raise ad_ldap.ActiveDirectoryUnavailable('Limite de paginas AD excedido.')
    except Exception:
        raise ad_ldap.ActiveDirectoryUnavailable('Busca de computadores AD falhou.') from None
    finally:
        try:
            conn.unbind()
        except Exception:
            pass


def _domain_search_base(search_base):
    try:
        components = parse_dn(search_base, escape=True)
    except (TypeError, ValueError, LDAPInvalidDnError):
        raise ad_ldap.ActiveDirectoryConfigError('Base de domínio AD inválida.') from None
    dc_components = [(name, value, separator) for name, value, separator in components
                     if name.casefold() == 'dc']
    if not dc_components:
        raise ad_ldap.ActiveDirectoryConfigError('A base de busca não identifica um domínio AD.')
    return ''.join(f'{name}={value}{separator}' for name, value, separator in dc_components)


def discover_ad_computer_groups(*, max_groups=10000):
    """Read complete computer-group identities, including groups with no members."""
    from ldap3 import SUBTREE
    config = ad_ldap.ad_config()
    base = str(config.get('COMPUTER_SEARCH_BASE') or '').strip()
    if not config.get('COMPUTER_DISCOVERY_ENABLED') or not base:
        raise ad_ldap.ActiveDirectoryConfigError('Descoberta de computadores AD não configurada.')
    ad_ldap.require_secure_ad_transport()
    domain_base = _domain_search_base(base)
    try:
        timeout = max(1, int(config.get('TIMEOUT', 8)))
        max_groups = min(20000, max(1, int(max_groups)))
    except (TypeError, ValueError):
        raise ad_ldap.ActiveDirectoryConfigError('Limite ou timeout AD inválido.') from None
    try:
        conn = ad_ldap.service_connection()
    except Exception:
        raise ad_ldap.ActiveDirectoryUnavailable('Conexão para descoberta de grupos AD falhou.') from None
    groups, cookie, seen_cookies = [], None, set()
    try:
        while True:
            page_size = min(PAGE_SIZE, max_groups - len(groups))
            if page_size <= 0:
                raise ad_ldap.ActiveDirectoryUnavailable('Limite de grupos AD excedido antes do fim da paginação.')
            conn.search(search_base=domain_base, search_filter='(objectCategory=group)',
                search_scope=SUBTREE, attributes=['name', 'distinguishedName', 'objectGUID',
                'objectSid', 'memberOf'], paged_size=page_size, paged_cookie=cookie, time_limit=timeout)
            result = conn.result or {}
            if result.get('result') != 0:
                raise ad_ldap.ActiveDirectoryUnavailable('Busca de grupos AD falhou.')
            control = (result.get('controls') or {}).get(PAGED_RESULTS_OID)
            value = control.get('value') if isinstance(control, dict) else None
            if not isinstance(value, dict) or not isinstance(value.get('cookie'), (bytes, str)):
                raise ad_ldap.ActiveDirectoryUnavailable('Paginação de grupos AD incompleta.')
            next_cookie = value['cookie']
            for entry in conn.entries:
                attrs = entry.entry_attributes_as_dict
                if any(str(key).casefold().startswith('memberof;range=') for key in attrs):
                    raise ad_ldap.ActiveDirectoryUnavailable('Hierarquia de grupos AD incompleta.')
                row = {'distinguished_name': _text(attrs.get('distinguishedName')) or _text(entry.entry_dn),
                    'name': _text(attrs.get('name')), 'object_guid': _guid(attrs.get('objectGUID')),
                    'object_sid': _sid(attrs.get('objectSid')),
                    'member_of_dns': sorted({_text(item).casefold() for item in _values(attrs.get('memberOf')) if _text(item)})}
                if not row['object_guid'] or not row['object_sid'] or not row['distinguished_name']:
                    raise ad_ldap.ActiveDirectoryUnavailable('Identidade estável de grupo AD ausente.')
                groups.append(row)
                if len(groups) > max_groups:
                    raise ad_ldap.ActiveDirectoryUnavailable('Limite de grupos AD excedido.')
            if not next_cookie:
                return groups
            if next_cookie in seen_cookies:
                raise ad_ldap.ActiveDirectoryUnavailable('Paginação de grupos AD inválida.')
            seen_cookies.add(next_cookie)
            cookie = next_cookie
    except ad_ldap.ActiveDirectoryUnavailable:
        raise
    except Exception:
        raise ad_ldap.ActiveDirectoryUnavailable('Busca paginada de grupos AD falhou.') from None
    finally:
        try:
            conn.unbind()
        except Exception:
            pass


def expand_computer_group_memberships(computers, *, groups=None, max_group_reads=10000, max_duration_seconds=480):
    """Resolve computer group ancestry by stable GUID/SID; cycles fail closed."""
    from ldap3 import BASE
    from config.ad_ldap import ActiveDirectoryUnavailable

    if not computers:
        return computers
    known_groups = {str(group['distinguished_name']).casefold(): group for group in (groups or [])}
    groups_by_sid = {str(group.get('object_sid', '')).upper(): group for group in (groups or [])}
    unresolved_dns = {str(dn).strip().casefold() for item in computers for dn in item.get('member_of_dns', [])
                      if str(dn).strip().casefold() not in known_groups}
    conn = ad_ldap.service_connection() if unresolved_dns else None
    cache = {}
    queries = 0
    deadline = time.monotonic() + max_duration_seconds
    try:
        def read_group(dn):
            nonlocal queries
            key = str(dn or '').strip().casefold()
            if key in cache:
                return cache[key]
            queries += 1
            remaining = deadline - time.monotonic()
            if not key or queries > max_group_reads or remaining <= 0:
                raise ActiveDirectoryUnavailable('Limite de grupos AD excedido.')
            found = conn.search(search_base=dn, search_filter='(objectClass=group)',
                                search_scope=BASE,
                                attributes=['distinguishedName', 'objectGUID', 'objectSid', 'memberOf'],
                                size_limit=2, time_limit=max(1, min(
                                    int(ad_ldap.ad_config().get('TIMEOUT') or 8), int(remaining))))
            if not found or (conn.result or {}).get('result') != 0 or len(conn.entries) != 1:
                raise ActiveDirectoryUnavailable('Consulta de grupo AD incompleta.')
            attrs = conn.entries[0].entry_attributes_as_dict
            if any(str(name).casefold().startswith('memberof;range=') for name in attrs):
                raise ActiveDirectoryUnavailable('Hierarquia de grupos AD incompleta.')
            identity = {'object_guid': _guid(attrs.get('objectGUID')),
                        'object_sid': _sid(attrs.get('objectSid')),
                        'name': _text(attrs.get('name')),
                        'distinguished_name': _text(attrs.get('distinguishedName')) or _text(
                            getattr(conn.entries[0], 'entry_dn', dn))}
            if not identity['object_guid'] or not identity['object_sid']:
                raise ActiveDirectoryUnavailable('Identidade estavel de grupo AD ausente.')
            parents = sorted({_text(item).casefold() for item in _values(attrs.get('memberOf')) if _text(item)})
            value = (identity, parents)
            cache[key] = value
            return value

        for computer in computers:
            queue = [(dn, frozenset()) for dn in computer.get('member_of_dns', [])]
            visited = set()
            identities, direct = {}, {}
            primary_sid = str(computer.get('primary_group_sid') or '').upper()
            primary_group = groups_by_sid.get(primary_sid) if primary_sid else None
            if groups is not None and not primary_group:
                raise ActiveDirectoryUnavailable('Grupo primário do computador não foi comprovado.')
            if primary_group:
                primary_identity = {key: primary_group.get(key) for key in
                                    ('object_guid', 'object_sid', 'name', 'distinguished_name')}
                identities[primary_identity['object_guid']] = primary_identity
                direct[primary_identity['object_guid']] = primary_identity
            while queue:
                dn, ancestry = queue.pop(0)
                key = str(dn).casefold()
                if key in ancestry:
                    raise ActiveDirectoryUnavailable('Ciclo na hierarquia de grupos AD.')
                if key in visited:
                    continue
                visited.add(key)
                group = known_groups.get(key)
                if group:
                    identity = {name: group.get(name) for name in
                                ('object_guid', 'object_sid', 'name', 'distinguished_name')}
                    parents = group.get('member_of_dns', [])
                else:
                    identity, parents = read_group(dn)
                identities[identity['object_guid']] = identity
                if not ancestry:
                    direct[identity['object_guid']] = identity
                queue.extend((parent, ancestry | {key}) for parent in parents)
            computer['group_identities'] = sorted(identities.values(), key=lambda item: item['object_guid'])
            computer['direct_group_identities'] = sorted(direct.values(), key=lambda item: item['object_guid'])
            computer.pop('member_of_dns', None)
        return computers
    except ActiveDirectoryUnavailable:
        raise
    except Exception:
        raise ActiveDirectoryUnavailable('Expansao de grupos AD incompleta.') from None
    finally:
        try:
            if conn:
                conn.unbind()
        except Exception:
            pass
