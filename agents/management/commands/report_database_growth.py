import json
import time
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import Count
from django.utils import timezone

from agents.models import AuditEvent, InventorySnapshot


class Command(BaseCommand):
    help = 'Emit a bounded, read-only daily growth sample for inventory snapshots and audit events.'

    def add_arguments(self, parser):
        parser.add_argument('--hours', type=int, default=24, help='Rolling observation window (1-168 hours).')
        parser.add_argument('--statement-timeout-ms', type=int, default=5000,
                            help='Per-statement database timeout (100-30000 ms).')

    def handle(self, *args, **options):
        hours = options['hours']
        if not 1 <= hours <= 168:
            raise CommandError('--hours must be between 1 and 168.')
        timeout_ms = options['statement_timeout_ms']
        if not 100 <= timeout_ms <= 30000:
            raise CommandError('--statement-timeout-ms must be between 100 and 30000.')

        sampled_at = timezone.now()
        window_start = sampled_at - timedelta(hours=hours)
        durations = {}
        with transaction.atomic():
            self._set_statement_timeout(timeout_ms)
            started = time.perf_counter()
            audit_counts = list(AuditEvent.objects.filter(created_at__gte=window_start)
                .order_by().values('event_type').annotate(events=Count('pk')).order_by('event_type'))
            durations['audit_events'] = round((time.perf_counter() - started) * 1000, 2)
            started = time.perf_counter()
            snapshot_count = InventorySnapshot.objects.filter(received_at__gte=window_start).count()
            durations['inventory_snapshots'] = round((time.perf_counter() - started) * 1000, 2)
            started = time.perf_counter()
            storage_bytes = self._storage_bytes()
            durations['relation_sizes'] = round((time.perf_counter() - started) * 1000, 2)

        event_categories = {}
        for row in audit_counts:
            category = row['event_type'].split('.', 1)[0]
            event_categories[category] = event_categories.get(category, 0) + row['events']

        payload = {
            'metric': 'nightowl.database_growth.v1',
            'sampled_at': sampled_at.isoformat(),
            'window_start': window_start.isoformat(),
            'window_hours': hours,
            'audit_events': {
                'by_category': dict(sorted(event_categories.items())),
                'by_type': {row['event_type']: row['events'] for row in audit_counts},
            },
            'inventory_snapshots': {'total': snapshot_count},
            'storage_bytes': storage_bytes,
            'query_durations_ms': durations,
            'statement_timeout_ms': timeout_ms,
        }
        self.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(',', ':'), sort_keys=True))

    @staticmethod
    def _set_statement_timeout(timeout_ms):
        if connection.vendor != 'postgresql':
            return
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('statement_timeout', %s, true)", [f'{timeout_ms}ms'])

    @staticmethod
    def _storage_bytes():
        if connection.vendor != 'postgresql':
            return None
        with connection.cursor() as cursor:
            cursor.execute('''
                SELECT s.relname,
                       pg_total_relation_size(s.relid),
                       pg_relation_size(s.relid),
                       pg_indexes_size(s.relid),
                       COALESCE(s.n_live_tup, 0),
                       COALESCE(s.n_dead_tup, 0),
                       pg_total_relation_size(c.reltoastrelid)
                  FROM pg_stat_user_tables s
                  JOIN pg_class c ON c.oid = s.relid
                 WHERE s.schemaname = current_schema()
                   AND s.relname IN (%s, %s)
            ''', ['agents_auditevent', 'agents_inventorysnapshot'])
            rows = cursor.fetchall()
        return {
            name: {
                'total': total,
                'heap': heap,
                'indexes': indexes,
                'live_rows_estimate': live,
                'dead_rows_estimate': dead,
                'toast': toast,
            }
            for name, total, heap, indexes, live, dead, toast in rows
        }
