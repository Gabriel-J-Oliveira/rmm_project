import json
import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import AgentJob, AgentMachine, AuditEvent, InventorySnapshot


@override_settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True, NIGHTOWL_ADMIN_ACTIONS_ENABLED=True,
    NIGHTOWL_SERVICE_CONTROL_ENABLED=True)
class ServiceControlApiTests(TestCase):
    def setUp(self):
        self.machine, self.token = AgentMachine.create_with_token(hostname='SYNTHETIC-SERVICE-CONTROL',
            machine_id=str(uuid.uuid4()), agent_version='synthetic-v2', last_seen_at=timezone.now(),
            status=AgentMachine.STATUS_ONLINE)
        self._last_heartbeat_received_at = timezone.now() - timedelta(microseconds=1)
        self.operator = get_user_model().objects.create_user('synthetic-service-control', password='synthetic-only')
        self.operator.user_permissions.add(Permission.objects.get(content_type__app_label='agents',
            codename='use_homologated_operations'))
        self.client.force_login(self.operator)
        self.agent = Client(HTTP_AUTHORIZATION='Bearer ' + self.token)
        self.request_id = str(uuid.uuid4())
        self.capabilities = ['jobs_protocol_v2', *[
            f'operational_action:{action}:1' for action in ('start_service', 'stop_service', 'restart_service')]]
        self.heartbeat(self.capabilities)
        self.create_url = reverse('service-manager-action-create', args=[self.machine.pk])

    def heartbeat(self, capabilities):
        self._last_heartbeat_received_at = max(
            timezone.now(), self._last_heartbeat_received_at + timedelta(microseconds=1))
        return InventorySnapshot.objects.create(machine=self.machine, hostname=self.machine.hostname,
            collected_at=timezone.now(), received_at=self._last_heartbeat_received_at,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': self.machine.machine_id,
                'agent_version': self.machine.agent_version, 'agent': {'capabilities': capabilities}})

    def body(self, *, action='start_service', service='AcmePilotService', request_id=None):
        return {'request_id': request_id or self.request_id, 'action_id': action, 'service_name': service}

    def post(self, **kwargs):
        return self.client.post(self.create_url, json.dumps(self.body(**kwargs)), content_type='application/json')

    def pull(self):
        return self.agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')

    def test_manual_controls_use_central_permission_and_preserve_critical_service_checks(self):
        with override_settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=False,
                NIGHTOWL_ADMIN_ACTIONS_ENABLED=False, NIGHTOWL_SERVICE_CONTROL_ENABLED=False):
            response = self.post()
            self.assertEqual(response.status_code, 202)
        AgentJob.objects.all().delete()
        with override_settings(NIGHTOWL_ADMIN_ACTION_SCOPES={}):
            self.assertEqual(self.post(request_id=str(uuid.uuid4())).status_code, 202)
        AgentJob.objects.all().delete()
        # The central operator permission is authoritative; the backend and
        # agent still deny protected/invalid service names independently.
        self.assertEqual(self.post(service='NotProtectedService', request_id=str(uuid.uuid4())).status_code, 202)
        AgentJob.objects.all().delete()

        user = get_user_model().objects.create_user('service-view-only', is_staff=True)
        user.user_permissions.add(*Permission.objects.filter(content_type__app_label='agents',
            codename__in=['add_agentjob', 'view_agentmachine', 'view_agentjob']))
        self.client.force_login(user)
        response = self.post(request_id=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 403)
        self.assertFalse(AgentJob.objects.exists())

    def test_persistent_permission_selects_operator_without_endpoint_scope(self):
        allowed_operator = get_user_model().objects.create_user('synthetic-service-allowed', is_staff=True)
        peer = get_user_model().objects.create_user('synthetic-service-peer', is_staff=True)
        allowed_operator.user_permissions.add(Permission.objects.get(content_type__app_label='agents',
            codename='use_homologated_operations'))

        self.client.force_login(peer)
        denied = self.post(request_id=str(uuid.uuid4()))
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()['error'], 'service_manager_forbidden')
        self.assertFalse(AgentJob.objects.exists())

        self.client.force_login(allowed_operator)
        allowed = self.post(request_id=str(uuid.uuid4()))
        self.assertEqual(allowed.status_code, 202)
        self.assertEqual(AgentJob.objects.get().created_by, allowed_operator.get_username())

        AgentJob.objects.all().delete()
        with override_settings(NIGHTOWL_ADMIN_ACTION_SCOPES={}):
            still_allowed = self.post(request_id=str(uuid.uuid4()))
        self.assertEqual(still_allowed.status_code, 202)

    def test_protected_services_and_invalid_requests_are_rejected_without_jobs(self):
        for service in ('EventLog', 'WinRM', 'NightOwlAgentDotNet', '*', 'Spooler;whoami'):
            response = self.post(service=service, request_id=str(uuid.uuid4()))
            self.assertIn(response.status_code, (400, 409))
        for payload in ({}, {'request_id': str(uuid.uuid4()), 'action_id': 'gpupdate', 'service_name': 'AcmePilotService'},
                        {**self.body(), 'ignored': True}):
            response = self.client.post(self.create_url, json.dumps(payload), content_type='application/json')
            self.assertEqual(response.status_code, 400)
        self.assertFalse(AgentJob.objects.exists())

    def test_online_unique_identity_recent_capability_and_conflict_are_required(self):
        self.machine.status = AgentMachine.STATUS_OFFLINE
        self.machine.save(update_fields=['status'])
        self.assertEqual(self.post().json()['error'], 'service_endpoint_ineligible')
        self.machine.status = AgentMachine.STATUS_ONLINE
        self.machine.save(update_fields=['status'])
        InventorySnapshot.objects.filter(machine=self.machine).update(received_at=timezone.now() - timedelta(minutes=16))
        self.assertEqual(self.post().json()['error'], 'action_capability_unconfirmed')
        self.heartbeat(self.capabilities)
        duplicate, _ = AgentMachine.create_with_token(hostname='SYNTHETIC-DUPLICATE', machine_id=self.machine.machine_id)
        self.assertEqual(self.post().json()['error'], 'identity_unavailable')
        duplicate.delete()
        AgentJob.objects.create(endpoint=self.machine, job_type='ping', created_by='synthetic', status=AgentJob.STATUS_QUEUED)
        response = self.post()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error'], 'job_conflict')

    def test_idempotent_request_does_not_create_or_dispatch_duplicate(self):
        first = self.post()
        second = self.post()
        self.assertEqual(first.status_code, 202)
        self.assertEqual(second.status_code, 202)
        self.assertEqual(first.json()['job_id'], second.json()['job_id'])
        self.assertEqual(AgentJob.objects.filter(job_type='operational_action').count(), 1)
        self.assertEqual(AuditEvent.objects.filter(event_type='job.created', metadata__job_id=first.json()['job_id']).count(), 1)
        conflict = self.post(action='stop_service')
        self.assertEqual(conflict.status_code, 400)
        self.assertEqual(conflict.json()['error'], 'request_id_conflict')

    def test_revoked_permission_cancels_pending_job_and_is_rechecked_at_agent_start(self):
        pending = self.post().json()['job_id']
        self.operator.user_permissions.remove(Permission.objects.get(content_type__app_label='agents',
            codename='use_homologated_operations'))
        self.assertEqual(self.pull().json()['jobs'], [])
        job = AgentJob.objects.get(pk=pending)
        self.assertEqual(job.status, AgentJob.STATUS_CANCELLED)
        self.assertEqual(job.error_code, 'ACTION_AUTHORIZATION_REVOKED')
        self.assertTrue(AuditEvent.objects.filter(event_type='job.cancelled', metadata__job_id=pending).exists())

        self.operator.user_permissions.add(Permission.objects.get(content_type__app_label='agents',
            codename='use_homologated_operations'))
        pending = self.post(request_id=str(uuid.uuid4())).json()['job_id']
        self.assertEqual(len(self.pull().json()['jobs']), 1)
        self.operator.user_permissions.remove(Permission.objects.get(content_type__app_label='agents',
            codename='use_homologated_operations'))
        response = self.agent.post(reverse('agent-jobs-started', args=[pending]),
            {'machine_id': self.machine.machine_id}, content_type='application/json')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(AgentJob.objects.get(pk=pending).status, AgentJob.STATUS_SENT)

    def test_status_only_reports_success_after_exact_agent_confirmation(self):
        job_id = self.post().json()['job_id']
        job = AgentJob.objects.get(pk=job_id)
        job.status = AgentJob.STATUS_COMPLETED
        job.finished_at = timezone.now()
        job.result = {'machine_id': self.machine.machine_id, 'output': {'schema_version': 1,
            'action_id': 'start_service', 'action_version': 1, 'success': True,
            'service_name': 'AcmePilotService', 'state': 'Running', 'changed': True}}
        job.save(update_fields=['status', 'finished_at', 'result'])
        status_url = reverse('service-manager-action-status', args=[self.machine.pk, job.pk])
        response = self.client.get(status_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'completed')
        self.assertTrue(response.json()['result_confirmed'])
        self.assertEqual(response.json()['result'], {'state': 'Running', 'changed': True})
        job.result['output']['state'] = 'Stopped'
        job.save(update_fields=['result'])
        response = self.client.get(status_url)
        self.assertEqual(response.json()['status'], 'failed')
        self.assertFalse(response.json()['result_confirmed'])
        self.assertEqual(response.json()['error_code'], 'SERVICE_RESULT_UNCONFIRMED')

    def test_agent_without_capability_cannot_create_job_and_query_feature_is_separate(self):
        self.heartbeat(['jobs_protocol_v2'])
        response = self.post()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error'], 'action_capability_unconfirmed')
        self.assertFalse(AgentJob.objects.exists())
