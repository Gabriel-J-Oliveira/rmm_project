from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock
import uuid

from django.test import SimpleTestCase, override_settings

from config import ad_ldap
from access_inventory.services.ad_computer_discovery import (
    COMPUTER_FILTER, PAGED_RESULTS_OID, discover_ad_computer_groups, discover_ad_computers,
    normalize_fqdn, normalize_hostname, project_ou,
    expand_computer_group_memberships,
)


CONFIG = {
    'ENABLED': True,
    'SERVER_URI': 'ldaps://ad.example.test',
    'REQUIRE_TLS': True,
    'COMPUTER_DISCOVERY_ENABLED': True,
    'COMPUTER_SEARCH_BASE': 'OU=Computers,DC=example,DC=test',
    'COMPUTER_DISCOVERY_LIMIT': 10,
    'TIMEOUT': 8,
}


def computer(name='LAB-01', **attributes):
    values = {
        'name': name, 'dNSHostName': f'{name}.example.test',
        'operatingSystem': 'Windows Server', 'operatingSystemVersion': '10.0',
        'userAccountControl': 4096,
    }
    values.update(attributes)
    return SimpleNamespace(
        entry_dn=f'CN={name},OU=Computers,DC=example,DC=test',
        entry_attributes_as_dict=values,
    )


class FakeConnection:
    def __init__(self, pages):
        self.pages = pages
        self.entries = []
        self.result = {}
        self.search_calls = []
        self.unbound = False

    def search(self, **kwargs):
        self.search_calls.append(kwargs)
        page = self.pages.pop(0)
        entries, cookie, code = page[:3]
        include_control = page[3] if len(page) == 4 else True
        self.entries = entries
        self.result = {
            'result': code,
            'controls': {PAGED_RESULTS_OID: {'value': {'cookie': cookie}}} if include_control else {},
        }

    def unbind(self):
        self.unbound = True


@override_settings(AD_AUTH_CONFIG=CONFIG)
class ADComputerDiscoveryTests(SimpleTestCase):
    def discover(self, pages):
        conn = FakeConnection(pages)
        with mock.patch.object(ad_ldap, 'service_connection', return_value=conn) as bind:
            result = discover_ad_computers()
        bind.assert_called_once_with()
        self.assertTrue(conn.unbound)
        return result, conn

    def test_zero_computers_and_read_only_search_contract(self):
        result, conn = self.discover([([], b'', 0)])
        self.assertEqual(result, [])
        self.assertEqual(conn.search_calls[0]['search_filter'], COMPUTER_FILTER)
        self.assertEqual(conn.search_calls[0]['search_base'], CONFIG['COMPUTER_SEARCH_BASE'])
        self.assertEqual(conn.search_calls[0]['time_limit'], 8)
        self.assertEqual(conn.search_calls[0]['paged_size'], 10)
        self.assertEqual(len(conn.search_calls), 1)

    def test_computer_fields_enabled_ou_and_valid_filetime(self):
        object_guid = uuid.uuid4()
        ticks = 132537600000000000
        result, _ = self.discover([([computer(
            name='LAB-01', dNSHostName='LAB-01.EXAMPLE.TEST.',
            lastLogonTimestamp=ticks, objectSid='S-1-5-21-SYNTHETIC',
            objectGUID=object_guid.bytes_le, memberOf=['CN=Workstations,OU=Groups,DC=example,DC=test'],
        )], b'', 0)])
        item = result[0]
        self.assertEqual(item['hostname'], 'lab-01')
        self.assertEqual(item['fqdn'], 'lab-01.example.test')
        self.assertEqual(item['ou_name'], 'Computers')
        self.assertEqual(item['ou_dn'], 'OU=Computers,DC=example,DC=test')
        self.assertEqual(item['operating_system'], 'Windows Server')
        self.assertEqual(item['operating_system_version'], '10.0')
        self.assertTrue(item['enabled'])
        self.assertEqual(item['last_logon_at'], '2020-12-30T00:00:00+00:00')
        self.assertEqual(item['sid'], 'S-1-5-21-SYNTHETIC')
        self.assertEqual(item['object_guid'], str(object_guid))
        self.assertEqual(item['member_of_dns'], ['cn=workstations,ou=groups,dc=example,dc=test'])
        self.assertNotIn('raw_attributes', item)

    def test_multivalued_groups_and_primary_group_sid_are_preserved(self):
        result, _ = self.discover([([computer(objectSid='S-1-5-21-10-20-30-1101',
            primaryGroupID='515', memberOf=['CN=Workstations,OU=Groups,DC=example,DC=test',
            'CN=Managed,OU=Groups,DC=example,DC=test'])], b'', 0)])
        self.assertEqual(result[0]['member_of_dns'], [
            'cn=managed,ou=groups,dc=example,dc=test',
            'cn=workstations,ou=groups,dc=example,dc=test'])
        self.assertEqual(result[0]['primary_group_sid'], 'S-1-5-21-10-20-30-515')

    def test_ranged_member_of_is_not_misread_as_no_group_membership(self):
        conn = FakeConnection([([computer(**{'memberOf;range=0-1499': ['CN=A,DC=example,DC=test']})], b'', 0)])
        with mock.patch.object(ad_ldap, 'service_connection', return_value=conn):
            with self.assertRaises(ad_ldap.ActiveDirectoryUnavailable):
                discover_ad_computers(require_complete=True)

    def test_group_catalog_is_paged_and_keeps_empty_groups(self):
        empty_guid, used_guid = uuid.uuid4(), uuid.uuid4()
        def group(name, guid, sid):
            return SimpleNamespace(entry_dn=f'CN={name},OU=Groups,DC=example,DC=test',
                entry_attributes_as_dict={'name': name,
                    'distinguishedName': f'CN={name},OU=Groups,DC=example,DC=test',
                    'objectGUID': guid.bytes_le, 'objectSid': sid, 'memberOf': []})
        conn = FakeConnection([([group('Empty', empty_guid, 'S-1-5-21-1-10')], b'next', 0),
            ([group('Used', used_guid, 'S-1-5-21-1-11')], b'', 0)])
        with mock.patch.object(ad_ldap, 'service_connection', return_value=conn):
            rows = discover_ad_computer_groups()
        self.assertEqual({row['object_guid'] for row in rows}, {str(empty_guid), str(used_guid)})
        self.assertIn('Empty', {row['name'] for row in rows})
        self.assertEqual(conn.search_calls[0]['search_base'], 'DC=example,DC=test')
        self.assertEqual([call['paged_cookie'] for call in conn.search_calls], [None, b'next'])

    def test_scope_group_expansion_includes_primary_and_nested_memberships(self):
        from config.ad_ldap import ActiveDirectoryUnavailable
        primary, direct, nested = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        groups = [
            {'object_guid': str(primary), 'object_sid': 'S-1-5-21-10-20-30-515',
             'name': 'Domain Users', 'distinguished_name': 'CN=Domain Users,DC=example,DC=test', 'member_of_dns': []},
            {'object_guid': str(direct), 'object_sid': 'S-1-5-21-10-20-30-1001',
             'name': 'Workstations', 'distinguished_name': 'CN=Workstations,OU=Groups,DC=example,DC=test',
             'member_of_dns': ['CN=Managed,OU=Groups,DC=example,DC=test']},
            {'object_guid': str(nested), 'object_sid': 'S-1-5-21-10-20-30-1002',
             'name': 'Managed', 'distinguished_name': 'CN=Managed,OU=Groups,DC=example,DC=test',
             'member_of_dns': []},
        ]
        computer_row = {'primary_group_sid': 'S-1-5-21-10-20-30-515',
            'member_of_dns': ['CN=Workstations,OU=Groups,DC=example,DC=test']}
        with mock.patch.object(ad_ldap, 'service_connection') as bind:
            expanded = expand_computer_group_memberships([computer_row], groups=groups)
        bind.assert_not_called()
        self.assertEqual({row['object_guid'] for row in expanded[0]['direct_group_identities']},
                         {str(primary), str(direct)})
        self.assertEqual({row['object_guid'] for row in expanded[0]['group_identities']},
                         {str(primary), str(direct), str(nested)})
        with self.assertRaises(ActiveDirectoryUnavailable):
            expand_computer_group_memberships([{'primary_group_sid': 'S-1-5-21-9-9-9-515',
                'member_of_dns': []}], groups=groups)

    def test_nested_computer_groups_are_resolved_by_guid_and_sid(self):
        group_a, group_b = uuid.uuid4(), uuid.uuid4()
        computer_dn = 'CN=HOST,OU=Computers,DC=example,DC=test'
        groups = {
            'cn=workstations,ou=groups,dc=example,dc=test': {
                'objectGUID': group_a.bytes_le, 'objectSid': 'S-1-5-21-100-10',
                'memberOf': ['CN=Managed,OU=Groups,DC=example,DC=test']},
            'cn=managed,ou=groups,dc=example,dc=test': {
                'objectGUID': group_b.bytes_le, 'objectSid': 'S-1-5-21-100-11', 'memberOf': []},
        }

        class GroupConnection:
            entries = []
            result = {'result': 0}
            def search(self, search_base, **kwargs):
                attrs = groups.get(search_base.casefold())
                self.entries = [SimpleNamespace(entry_attributes_as_dict=attrs)] if attrs else []
                return bool(attrs)
            def unbind(self): self.unbound = True

        connection = GroupConnection()
        computers = [{'distinguished_name': computer_dn,
                      'member_of_dns': ['CN=Workstations,OU=Groups,DC=example,DC=test']}]
        with mock.patch.object(ad_ldap, 'service_connection', return_value=connection):
            result = expand_computer_group_memberships(computers)
        self.assertEqual({item['object_guid'] for item in result[0]['group_identities']},
                         {str(group_a), str(group_b)})
        self.assertNotIn('member_of_dns', result[0])
        self.assertTrue(connection.unbound)

    def test_group_cycle_fails_the_scope_expansion_closed(self):
        from config.ad_ldap import ActiveDirectoryUnavailable
        group_a, group_b = uuid.uuid4(), uuid.uuid4()
        groups = {
            'cn=a,ou=groups,dc=example,dc=test': {'objectGUID': group_a.bytes_le,
                'objectSid': 'S-1-5-21-100-10', 'memberOf': ['CN=B,OU=Groups,DC=example,DC=test']},
            'cn=b,ou=groups,dc=example,dc=test': {'objectGUID': group_b.bytes_le,
                'objectSid': 'S-1-5-21-100-11', 'memberOf': ['CN=A,OU=Groups,DC=example,DC=test']},
        }

        class GroupConnection:
            entries = []
            result = {'result': 0}
            def search(self, search_base, **kwargs):
                attrs = groups.get(search_base.casefold())
                self.entries = [SimpleNamespace(entry_attributes_as_dict=attrs)] if attrs else []
                return bool(attrs)
            def unbind(self): pass

        with mock.patch.object(ad_ldap, 'service_connection', return_value=GroupConnection()):
            with self.assertRaises(ActiveDirectoryUnavailable):
                expand_computer_group_memberships([{'member_of_dns': ['CN=A,OU=Groups,DC=example,DC=test']}])

    def test_disabled_and_missing_or_invalid_logon(self):
        entries = [computer('DISABLED', userAccountControl=4098, lastLogonTimestamp='bad'),
                   computer('MISSING', userAccountControl=None)]
        result, _ = self.discover([(entries, b'', 0)])
        self.assertFalse(result[0]['enabled'])
        self.assertIsNone(result[0]['last_logon_at'])
        self.assertIsNone(result[1]['enabled'])
        self.assertIsNone(result[1]['last_logon_at'])

    def test_pagination_and_limit(self):
        with override_settings(AD_AUTH_CONFIG={**CONFIG, 'COMPUTER_DISCOVERY_LIMIT': 3}):
            conn = FakeConnection([([computer('ONE')], b'next', 0),
                                   ([computer('TWO'), computer('THREE')], b'more', 0)])
            with mock.patch.object(ad_ldap, 'service_connection', return_value=conn):
                result = discover_ad_computers()
        self.assertEqual([item['hostname'] for item in result], ['one', 'two', 'three'])
        self.assertEqual([call['paged_cookie'] for call in conn.search_calls], [None, b'next'])
        self.assertEqual([call['paged_size'] for call in conn.search_calls], [3, 2])
        self.assertTrue(conn.unbound)

    def test_scope_discovery_rejects_truncation_at_configured_limit(self):
        conn = FakeConnection([([computer('ONE'), computer('TWO')], b'more', 0)])
        with override_settings(AD_AUTH_CONFIG={**CONFIG, 'COMPUTER_DISCOVERY_LIMIT': 2}):
            with mock.patch.object(ad_ldap, 'service_connection', return_value=conn):
                with self.assertRaises(ad_ldap.ActiveDirectoryUnavailable):
                    discover_ad_computers(require_complete=True)
        self.assertTrue(conn.unbound)

    def test_server_without_confirmed_pagination_fails_closed(self):
        cases = [
            ([computer('ONE')], 10),
            ([computer(f'LAB-{index}') for index in range(100)], 101),
            ([computer('ONE')], 1),
        ]
        for entries, limit in cases:
            conn = FakeConnection([(entries, b'', 0, False)])
            with override_settings(AD_AUTH_CONFIG={**CONFIG, 'COMPUTER_DISCOVERY_LIMIT': limit}):
                with mock.patch.object(ad_ldap, 'service_connection', return_value=conn):
                    with self.assertRaises(ad_ldap.ActiveDirectoryUnavailable):
                        discover_ad_computers()
            self.assertTrue(conn.unbound)

    def test_missing_control_on_later_page_fails_closed(self):
        conn = FakeConnection([([computer('ONE')], b'next', 0),
                               ([computer('TWO')], b'', 0, False)])
        with mock.patch.object(ad_ldap, 'service_connection', return_value=conn):
            with self.assertRaises(ad_ldap.ActiveDirectoryUnavailable):
                discover_ad_computers()
        self.assertEqual(len(conn.search_calls), 2)
        self.assertTrue(conn.unbound)

    def test_single_value_last_logon_shapes(self):
        moment = datetime(2026, 1, 1, tzinfo=timezone.utc)
        entries = [
            computer('SCALAR', lastLogonTimestamp=moment),
            computer('LIST', lastLogonTimestamp=[moment]),
            computer('TUPLE', lastLogonTimestamp=(moment,)),
            computer('EMPTY', lastLogonTimestamp=[]),
            computer('NONE', lastLogonTimestamp=None),
            computer('INVALID', lastLogonTimestamp=['invalid']),
            computer('FILETIME', lastLogonTimestamp=['132537600000000000']),
        ]
        result, _ = self.discover([(entries, b'', 0)])
        self.assertEqual(result[0]['last_logon_at'], '2026-01-01T00:00:00+00:00')
        self.assertEqual(result[1]['last_logon_at'], result[0]['last_logon_at'])
        self.assertEqual(result[2]['last_logon_at'], result[0]['last_logon_at'])
        for item in result[3:6]:
            self.assertIsNone(item['last_logon_at'])
        self.assertEqual(result[6]['last_logon_at'], '2020-12-30T00:00:00+00:00')

    def test_ldap_failure_is_sanitized_and_unbinds(self):
        conn = FakeConnection([([], b'', 51)])
        with mock.patch.object(ad_ldap, 'service_connection', return_value=conn):
            with self.assertRaises(ad_ldap.ActiveDirectoryUnavailable) as raised:
                discover_ad_computers()
        self.assertNotIn('synthetic-password', str(raised.exception))
        with mock.patch.object(ad_ldap, 'service_connection', side_effect=RuntimeError('synthetic-password')):
            with self.assertRaises(ad_ldap.ActiveDirectoryUnavailable) as raised:
                discover_ad_computers()
        self.assertNotIn('synthetic-password', str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertTrue(conn.unbound)
        conn.search = mock.Mock(side_effect=RuntimeError('synthetic-password'))
        with mock.patch.object(ad_ldap, 'service_connection', return_value=conn):
            with self.assertRaises(ad_ldap.ActiveDirectoryUnavailable) as raised:
                discover_ad_computers()
        self.assertNotIn('synthetic-password', str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        conn.search = mock.Mock(side_effect=TimeoutError('synthetic-password'))
        with mock.patch.object(ad_ldap, 'service_connection', return_value=conn):
            with self.assertRaises(ad_ldap.ActiveDirectoryUnavailable) as raised:
                discover_ad_computers()
        self.assertNotIn('synthetic-password', str(raised.exception))

    def test_repeated_paging_cookie_and_invalid_limit_fail_closed(self):
        conn = FakeConnection([([computer('ONE')], b'same', 0),
                               ([computer('TWO')], b'same', 0)])
        with mock.patch.object(ad_ldap, 'service_connection', return_value=conn):
            with self.assertRaises(ad_ldap.ActiveDirectoryUnavailable):
                discover_ad_computers()
        self.assertTrue(conn.unbound)
        with override_settings(AD_AUTH_CONFIG={**CONFIG, 'COMPUTER_DISCOVERY_LIMIT': 5001}):
            with mock.patch.object(ad_ldap, 'service_connection') as bind:
                with self.assertRaises(ad_ldap.ActiveDirectoryConfigError):
                    discover_ad_computers()
                bind.assert_not_called()

    def test_disabled_missing_base_and_plain_ldap_never_bind(self):
        configurations = [
            {**CONFIG, 'COMPUTER_DISCOVERY_ENABLED': False},
            {**CONFIG, 'COMPUTER_SEARCH_BASE': ''},
            {**CONFIG, 'SERVER_URI': 'ldap://ad.example.test', 'REQUIRE_TLS': False},
        ]
        with mock.patch.object(ad_ldap, 'service_connection') as bind:
            for config in configurations:
                with override_settings(AD_AUTH_CONFIG=config):
                    with self.assertRaises(ad_ldap.ActiveDirectoryConfigError):
                        discover_ad_computers()
        bind.assert_not_called()

    def test_normalization_and_datetime_projection(self):
        self.assertEqual(normalize_hostname('  LAB-01.Example.Test. '), 'lab-01')
        self.assertEqual(normalize_fqdn('  LAB-01.Example.Test. '), 'lab-01.example.test')
        self.assertEqual(project_ou(r'CN=LAB\,01,OU=Field,DC=example,DC=test')[0], 'Field')
        self.assertEqual(project_ou('invalid'), ('', ''))
        result, _ = self.discover([([computer(lastLogonTimestamp=datetime(2026, 1, 1, tzinfo=timezone.utc))], b'', 0)])
        self.assertEqual(result[0]['last_logon_at'], '2026-01-01T00:00:00+00:00')
