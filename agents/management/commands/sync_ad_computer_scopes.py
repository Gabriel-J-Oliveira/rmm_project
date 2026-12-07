import hashlib
import json

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = 'Preview or synchronize the complete AD computer scope snapshot used by execution policies.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Persist and activate a complete snapshot.')
        parser.add_argument('--force', action='store_true', help='Bypass the configured synchronization interval.')

    def handle(self, *args, **options):
        from agents.ad_policy_scopes import _domain_from_dn, _directory_enabled, _normalize_sid
        if not _directory_enabled():
            raise CommandError('ad_scope_discovery_disabled')
        if options['force'] and not options['apply']:
            raise CommandError('--force requires --apply')
        if options['apply']:
            from agents.ad_policy_scopes import synchronize_ad_scope_snapshot
            result = synchronize_ad_scope_snapshot(force=options['force'])
            self.stdout.write(json.dumps(result, sort_keys=True))
            if result.get('status') == 'incomplete':
                raise CommandError('ad_scope_sync_incomplete')
            return
        from access_inventory.services.ad_computer_discovery import (
            discover_ad_computer_groups, discover_ad_computers, expand_computer_group_memberships)
        try:
            groups = discover_ad_computer_groups(max_groups=20000)
            computers = expand_computer_group_memberships(
                discover_ad_computers(require_complete=True), groups=groups, max_group_reads=10000,
                max_duration_seconds=480)
            identities = []
            for item in computers:
                dn = str(item.get('distinguished_name') or '')
                computer_domain = _domain_from_dn(dn)
                _normalize_sid(item.get('sid'))
                if not item.get('object_guid') or not computer_domain:
                    raise ValueError('ad_scope_computer_identity_incomplete')
                identities.append({'object_guid': item['object_guid'], 'object_sid': item['sid'],
                                   'domain_dns': computer_domain,
                                   'primary_group_sid': item.get('primary_group_sid', ''),
                                   'direct_groups': item.get('direct_group_identities', []),
                                   'nested_groups': item.get('group_identities', [])})
        except Exception as error:
            code = str(error) if type(error) is ValueError else 'ad_scope_preview_failed'
            raise CommandError(code if code.startswith('ad_scope_') else 'ad_scope_preview_failed') from None
        group_identities = [{key: row[key] for key in ('object_guid', 'object_sid')}
                            for row in groups]
        digest = hashlib.sha256(json.dumps({'computers': identities, 'groups': group_identities},
            sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        self.stdout.write(json.dumps({'status': 'preview_only', 'computer_count': len(identities),
                                      'group_count': len(groups),
                                      'identity_sha256': digest, 'database_changed': False}, sort_keys=True))
