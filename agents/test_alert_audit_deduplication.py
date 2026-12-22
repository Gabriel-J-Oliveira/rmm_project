from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from agents.alerting import apply_alerts_for_endpoint
from agents.models import AgentMachine, AlertEvent, AuditEvent, EndpointAlert


class AlertAuditDeduplicationTests(TestCase):
    def setUp(self):
        self.endpoint = AgentMachine.objects.create(
            hostname='SYNTHETIC-ALERT-AUDIT',
            machine_id='synthetic-alert-audit-machine',
            agent_token_hash='b' * 64,
            status=AgentMachine.STATUS_ONLINE,
        )

    def item(self, *, age_seconds=86401, severity=EndpointAlert.SEVERITY_WARNING,
             last_snapshot_at='2026-12-22T10:00:00+00:00'):
        return {
            'alert_type': 'stale_inventory',
            'dedupe_key': 'stale_inventory',
            'severity': severity,
            'title': 'Inventário desatualizado',
            'description': 'Último inventário recebido há mais de 24 horas.',
            'metadata': {
                'dedupe_key': 'stale_inventory',
                'last_snapshot_at': last_snapshot_at,
                'age_seconds': age_seconds,
            },
        }

    def test_age_tick_updates_latest_state_without_repeating_history_events(self):
        old_seen = timezone.now() - timedelta(minutes=5)
        alert = EndpointAlert.objects.create(
            endpoint=self.endpoint, alert_type='stale_inventory', severity='warning',
            title='Inventário desatualizado',
            description='Último inventário recebido há mais de 24 horas.',
            first_seen_at=old_seen, last_seen_at=old_seen,
            metadata={
                'dedupe_key': 'stale_inventory',
                'last_snapshot_at': '2026-12-22T10:00:00+00:00',
                'age_seconds': 86400,
            },
        )

        result = apply_alerts_for_endpoint(self.endpoint, [self.item(age_seconds=86700)])

        alert.refresh_from_db()
        self.assertEqual(result.updated, 1)
        self.assertEqual(alert.metadata['age_seconds'], 86700)
        self.assertGreater(alert.last_seen_at, old_seen)
        self.assertFalse(AlertEvent.objects.filter(alert=alert, event_type=AlertEvent.TYPE_UPDATED).exists())
        self.assertFalse(AuditEvent.objects.filter(alert=alert, event_type='alert.updated').exists())

    def test_material_alert_change_still_creates_auditable_history(self):
        alert = EndpointAlert.objects.create(
            endpoint=self.endpoint, alert_type='stale_inventory', severity='warning',
            title='Inventário desatualizado',
            description='Último inventário recebido há mais de 24 horas.',
            metadata={
                'dedupe_key': 'stale_inventory',
                'last_snapshot_at': '2026-12-22T10:00:00+00:00',
                'age_seconds': 86400,
            },
        )

        apply_alerts_for_endpoint(self.endpoint, [self.item(age_seconds=86700, severity='critical')])

        self.assertEqual(AlertEvent.objects.filter(alert=alert, event_type=AlertEvent.TYPE_UPDATED).count(), 1)
        self.assertEqual(AuditEvent.objects.filter(alert=alert, event_type='alert.updated').count(), 1)

    def test_new_snapshot_evidence_remains_auditable_even_if_alert_kind_is_same(self):
        alert = EndpointAlert.objects.create(
            endpoint=self.endpoint, alert_type='stale_inventory', severity='warning',
            title='Inventário desatualizado',
            description='Último inventário recebido há mais de 24 horas.',
            metadata={
                'dedupe_key': 'stale_inventory',
                'last_snapshot_at': '2026-12-22T10:00:00+00:00',
                'age_seconds': 86400,
            },
        )

        apply_alerts_for_endpoint(self.endpoint, [self.item(
            age_seconds=86700, last_snapshot_at='2026-12-22T10:05:00+00:00',
        )])

        self.assertEqual(AlertEvent.objects.filter(alert=alert, event_type=AlertEvent.TYPE_UPDATED).count(), 1)
        self.assertEqual(AuditEvent.objects.filter(alert=alert, event_type='alert.updated').count(), 1)
