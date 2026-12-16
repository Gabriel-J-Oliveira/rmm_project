import json
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from agents.models import AgentMachine, InventorySnapshot
from dashboard.agent_recovery import recover_offline_agent, run_offline_recovery
from dashboard.models import RemoteInstallJob
from dashboard.remote_install import InstallFailure


class OfflineRecoveryTests(TestCase):
    def setUp(self):
        self.machine, _ = AgentMachine.create_with_token(hostname='FIXTURE', machine_id='fixture-machine')
        self.machine.fqdn = 'fixture.example.local'
        self.machine.domain = 'example.local'
        self.machine.status = AgentMachine.STATUS_OFFLINE
        self.machine.last_seen_at = timezone.now() - timedelta(hours=1)
        self.machine.agent_version = '1.0'
        self.machine.save()
        self.actor = get_user_model().objects.create_user('recovery-staff', is_staff=True)
        self.computer = {'hostname':'FIXTURE','fqdn':self.machine.fqdn,
            'distinguished_name':'CN=FIXTURE,DC=example,DC=local','sid':'S-1-5-21-1-2-3-1001'}
        self.preflight = {'checks': {name: {'status': 'PASS'} for name in (
                'TARGET','DNS','REMOTE_TRANSPORT','AUTHENTICATION','TARGET_IDENTITY','ADMIN_PRIVILEGE')},
            'nightowl_absence': {'correlation':'MANAGED','service_present':True},
            'target': {'winrm_transport':'HTTPS','winrm_port':5986,'selected_ip':'10.0.0.10',
                       'endpoint_attempts':[{'ip':'10.0.0.10','tcp_status':'OPEN'}]}}
        self.stack = mock.patch.multiple('dashboard.agent_recovery', _ad_target=mock.DEFAULT,
            _matching_endpoint=mock.DEFAULT, run_remote_install_preflight=mock.DEFAULT,
            _transport_selection=mock.DEFAULT, _remote_script_candidates=mock.DEFAULT,
            start_remote_install=mock.DEFAULT)
        self.mocks = self.stack.start()
        self.addCleanup(self.stack.stop)
        self.mocks['_ad_target'].return_value = self.computer
        self.mocks['_matching_endpoint'].return_value = self.machine
        self.mocks['run_remote_install_preflight'].return_value = self.preflight
        self.mocks['_transport_selection'].return_value = {'label':'HTTPS','port':5986}

    def queue(self, restart=False):
        return recover_offline_agent(self.machine, self.actor, 'fixture-admin', 'fixture-password', restart)

    def run_worker(self, result_code=0, heartbeat=False, *, restart=False):
        queued = self.queue(restart=restart)
        if heartbeat:
            def remote(*args, **kwargs):
                self.assertIn('Start-Service', args[3])
                self.assertNotIn('fixture-password', args[3])
                received = timezone.now() + timedelta(microseconds=1)
                InventorySnapshot.objects.create(machine=self.machine, hostname=self.machine.hostname,
                    collected_at=received, received_at=received,
                    raw_payload={'snapshot_source':'heartbeat','machine_id':self.machine.machine_id,
                                 'agent_version':self.machine.agent_version})
                return result_code, '10.0.0.10', []
            self.mocks['_remote_script_candidates'].side_effect = remote
        else:
            self.mocks['_remote_script_candidates'].return_value = (result_code, '10.0.0.10', [])
        run_offline_recovery(queued['job_id'], 'fixture-admin', 'fixture-password')
        return RemoteInstallJob.objects.get(pk=queued['job_id'])

    def test_recovery_post_queues_once_and_does_not_wait_or_persist_password(self):
        queued = self.queue()
        self.assertEqual(queued['status'], 'QUEUED')
        self.assertEqual(self.mocks['start_remote_install'].call_count, 1)
        job = RemoteInstallJob.objects.get(pk=queued['job_id'])
        self.assertEqual(job.diagnostics['operation'], 'offline_recovery')
        self.assertFalse(job.diagnostics['restart_running'])
        self.assertNotIn('fixture-password', str(job.diagnostics))
        self.assertNotIn('fixture-password', str(list(RemoteInstallJob.objects.values())))

    def test_command_execution_and_heartbeat_are_separate_evidence(self):
        job = self.run_worker(heartbeat=True)
        self.assertEqual(job.status, 'COMPLETED')
        self.assertTrue(job.diagnostics['command_executed'])
        self.assertEqual(job.diagnostics['service_state'], 'RUNNING')
        self.assertTrue(job.diagnostics['heartbeat_confirmed'])
        self.assertEqual(self.mocks['_remote_script_candidates'].call_count, 1)

    @override_settings(NIGHTOWL_OFFLINE_RECOVERY_TIMEOUT_SECONDS=15)
    def test_heartbeat_timeout_preserves_successful_command_and_running_service(self):
        queued = self.queue()
        self.mocks['_remote_script_candidates'].return_value = (0, '10.0.0.10', [])
        with mock.patch('dashboard.agent_recovery.time.monotonic', side_effect=[0, 0, 20]):
            run_offline_recovery(queued['job_id'], 'fixture-admin', 'fixture-password')
        job = RemoteInstallJob.objects.get(pk=queued['job_id'])
        self.assertEqual(job.status, 'FAILED')
        self.assertEqual(job.error_code, 'HEARTBEAT_TIMEOUT')
        self.assertTrue(job.diagnostics['command_executed'])
        self.assertEqual(job.diagnostics['service_state'], 'RUNNING')
        self.assertFalse(job.diagnostics['heartbeat_confirmed'])

    def test_service_returning_to_stopped_is_distinct_from_missing_heartbeat(self):
        job = self.run_worker(result_code=13)
        self.assertEqual(job.status, 'FAILED')
        self.assertEqual(job.error_code, 'RECOVERY_SERVICE_FAILED_AGAIN')
        self.assertEqual(job.diagnostics['service_state'], 'STOPPED')
        self.assertFalse(job.diagnostics['heartbeat_confirmed'])

    def test_running_service_requires_explicit_restart_and_command_is_not_replayed(self):
        self.mocks['_remote_script_candidates'].return_value = (10, '10.0.0.10', [])
        job = self.run_worker(result_code=10)
        self.assertEqual(job.error_code, 'RECOVERY_RESTART_CONFIRMATION_REQUIRED')
        self.assertNotIn('Restart-Service', self.mocks['_remote_script_candidates'].call_args.args[3])
        self.assertEqual(self.mocks['_remote_script_candidates'].call_count, 1)

    def test_ambiguous_transport_loss_is_unknown_and_holds_global_slot(self):
        queued = self.queue(restart=True)
        self.mocks['_remote_script_candidates'].side_effect = InstallFailure('WINRM_DISCONNECTED', command_attempted=True)
        run_offline_recovery(queued['job_id'], 'fixture-admin', 'fixture-password')
        job = RemoteInstallJob.objects.get(pk=queued['job_id'])
        self.assertEqual(job.status, 'OUTCOME_UNKNOWN')
        self.assertEqual(job.active_slot, 'global')
        self.assertEqual(job.diagnostics['command_executed'], 'UNKNOWN')

    def test_endpoint_must_be_offline_for_recovery_but_identity_is_still_checked(self):
        self.machine.status = AgentMachine.STATUS_ONLINE
        self.machine.save(update_fields=['status'])
        with self.assertRaisesMessage(InstallFailure, 'RECOVERY_ENDPOINT_NOT_OFFLINE'):
            self.queue()
        self.mocks['run_remote_install_preflight'].assert_not_called()

    def test_http_requires_staff_https_and_strict_payload(self):
        client = Client()
        client.force_login(self.actor)
        url = reverse('agent-offline-recovery', args=[self.machine.pk])
        payload = {'username':'fixture-admin','password':'fixture-password','restart_running':False}
        self.assertEqual(client.post(url, json.dumps(payload), content_type='application/json').status_code, 403)
        self.assertEqual(client.post(url, json.dumps(payload), content_type='application/json', secure=True).status_code, 202)
        self.assertNotIn('fixture-password', str(list(RemoteInstallJob.objects.values())))

    def test_status_poll_reads_same_job_and_does_not_repeat_start_command(self):
        queued = self.queue()
        client = Client()
        client.force_login(self.actor)
        response = client.get(reverse('agent-recovery-status', args=[self.machine.pk]), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['latest_recovery']['id'], queued['job_id'])
        self.assertEqual(self.mocks['start_remote_install'].call_count, 1)

    def test_history_exposes_only_allowlisted_recovery_fields(self):
        job = RemoteInstallJob.objects.create(target_hostname=self.machine.hostname,
            target_fqdn=self.machine.fqdn, requested_by=self.actor, endpoint=self.machine,
            status='FAILED', stage='WAITING_HEARTBEAT', error_code='HEARTBEAT_TIMEOUT',
            started_at=timezone.now(), finished_at=timezone.now(),
            diagnostics={'operation':'offline_recovery','password':'fixture-password',
                         'command_executed':True,'service_state':'RUNNING','heartbeat_confirmed':False})
        client = Client()
        client.force_login(self.actor)
        response = client.get(reverse('agent-recovery-status', args=[self.machine.pk]), secure=True)
        self.assertEqual(response.json()['latest_recovery']['id'], str(job.pk))
        self.assertTrue(response.json()['latest_recovery']['command_executed'])
        self.assertFalse(response.json()['latest_recovery']['heartbeat_confirmed'])
        self.assertNotContains(response, 'fixture-password')
