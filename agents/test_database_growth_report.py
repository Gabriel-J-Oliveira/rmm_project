import json
from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from agents.models import AgentMachine, AuditEvent, InventorySnapshot


class DatabaseGrowthReportTests(TestCase):
    def setUp(self):
        self.endpoint = AgentMachine.objects.create(
            hostname='SYNTHETIC-GROWTH-REPORT',
            machine_id='synthetic-growth-machine',
            agent_token_hash='c' * 64,
        )

    def test_report_is_bounded_and_does_not_extract_snapshot_json_payloads(self):
        now = timezone.now()
        AuditEvent.objects.create(event_type='job.failed', title='Failure')
        AuditEvent.objects.create(event_type='job.dispatched', title='Dispatch')
        old = AuditEvent.objects.create(event_type='alert.updated', title='Old event')
        AuditEvent.objects.filter(pk=old.pk).update(created_at=now - timedelta(days=2))
        InventorySnapshot.objects.create(
            machine=self.endpoint, hostname=self.endpoint.hostname, collected_at=now, received_at=now,
            raw_payload={'snapshot_source': 'heartbeat'},
        )
        InventorySnapshot.objects.create(
            machine=self.endpoint, hostname=self.endpoint.hostname, collected_at=now, received_at=now,
            raw_payload={'snapshot_source': 'collection'},
        )
        output = StringIO()

        with CaptureQueriesContext(connection) as captured:
            call_command('report_database_growth', hours=24, statement_timeout_ms=4000, stdout=output)

        report = json.loads(output.getvalue())
        self.assertEqual(report['metric'], 'nightowl.database_growth.v1')
        self.assertEqual(report['audit_events']['by_type']['job.dispatched'], 1)
        self.assertEqual(report['audit_events']['by_type']['job.failed'], 1)
        self.assertEqual(report['audit_events']['by_category']['job'], 2)
        self.assertEqual(report['inventory_snapshots']['total'], 2)
        self.assertEqual(report['statement_timeout_ms'], 4000)
        self.assertEqual(set(report['query_durations_ms']), {'audit_events', 'inventory_snapshots', 'relation_sizes'})
        snapshot_queries = [query['sql'].lower() for query in captured.captured_queries
                            if 'agents_inventorysnapshot' in query['sql'].lower()]
        self.assertTrue(snapshot_queries)
        self.assertTrue(all('raw_payload' not in sql for sql in snapshot_queries))
        if connection.vendor == 'postgresql':
            self.assertEqual(set(report['storage_bytes']), {
                'agents_auditevent', 'agents_inventorysnapshot',
            })
            for table in report['storage_bytes'].values():
                self.assertGreaterEqual(table['total'], table['heap'])
                self.assertGreaterEqual(table['total'], table['indexes'])
                self.assertGreaterEqual(table['total'], table['toast'])
        else:
            self.assertIsNone(report['storage_bytes'])

    def test_invalid_window_is_rejected(self):
        with self.assertRaisesMessage(CommandError, '--hours must be between 1 and 168.'):
            call_command('report_database_growth', hours=0, stdout=StringIO())

    def test_invalid_statement_timeout_is_rejected(self):
        with self.assertRaisesMessage(CommandError, '--statement-timeout-ms must be between 100 and 30000.'):
            call_command('report_database_growth', statement_timeout_ms=30001, stdout=StringIO())
