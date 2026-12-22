import json
import os
import shutil
import subprocess
import tempfile
from datetime import timedelta
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from agents.models import AgentMachine
from dashboard.agent_diagnostics import build_diagnostic_script, sanitize_diagnostics
from dashboard.agent_recovery import diagnose_agent, run_agent_diagnostic
from dashboard.models import RemoteInstallJob


class AgentDiagnosticTests(TestCase):
    def setUp(self):
        self.machine, _ = AgentMachine.create_with_token(hostname='FIXTURE', machine_id='fixture-machine')
        self.machine.fqdn = 'fixture.example.local'
        self.machine.domain = 'example.local'
        self.machine.status = AgentMachine.STATUS_ONLINE
        self.machine.agent_version = '0.1.1.0-rc45'
        self.machine.last_seen_at = timezone.now() - timedelta(minutes=1)
        self.machine.save()
        self.actor = get_user_model().objects.create_user('diagnostic-staff', is_staff=True)
        self.computer = {'hostname':'FIXTURE','fqdn':self.machine.fqdn,
            'distinguished_name':'CN=FIXTURE,DC=example,DC=local','sid':'S-1-5-21-1-2-3-1001'}
        self.checks = {name: {'status':'PASS'} for name in (
            'TARGET','DNS','REMOTE_TRANSPORT','AUTHENTICATION','TARGET_IDENTITY','ADMIN_PRIVILEGE')}
        self.preflight = {'checks':self.checks, 'target':{'selected_ip':'10.0.0.10',
            'winrm_transport':'HTTPS','winrm_port':5986,
            'endpoint_attempts':[{'ip':'10.0.0.10','tcp_status':'OPEN'}]}}
        self.stack = mock.patch.multiple('dashboard.agent_recovery', _ad_target=mock.DEFAULT,
            _matching_endpoint=mock.DEFAULT, run_remote_install_preflight=mock.DEFAULT,
            _transport_selection=mock.DEFAULT, start_remote_install=mock.DEFAULT)
        self.mocks = self.stack.start()
        self.addCleanup(self.stack.stop)
        self.mocks['_ad_target'].return_value = self.computer
        self.mocks['_matching_endpoint'].return_value = self.machine
        self.mocks['run_remote_install_preflight'].return_value = self.preflight
        self.mocks['_transport_selection'].return_value = {'label':'HTTPS','port':5986}

    def payload(self):
        return {
            'hostname':'FIXTURE', 'windows_name':'Windows 11 Pro', 'build':26200,
            'architecture':'x64', 'powershell_major':5, 'admin':True,
            'part_of_domain':True, 'domain':'example.local', 'computer_sid':self.computer['sid'],
            'expected_machine_id':self.machine.machine_id, 'agent_version':'0.1.1.0-rc45',
            'services':[{'name':'NightOwlAgentDotNet','present':True,'state':'Stopped','pid':0,
                'start_mode':'Auto','exit_code':1067,'service_exit_code':0}],
            'updater_service_model':'on_demand_process', 'updater_processes':[],
            'tray_task':{'present':True,'state':'Ready'},
            'binaries':{'agent':{'present':True,'product_version':'0.1.1.0-rc45','file_version':'1.0',
                'sha256':'a'*64,'signature_status':'Valid'},'updater':{'present':True,'product_version':'0.1',
                'sha256':'b'*64,'signature_status':'Valid'}},
            'configuration':{'present':True,'valid':True,'machine_id_matches':True,'token_present':True,
                'backend_host_matches':True,'identity_present':True,'identity_valid':True,
                'identity_machine_id_matches':True,'config_location':'legacy_install_dir'},
            'backend':{'host':'nightowl.example','dns':'RESOLVED','https':'REACHABLE','tls':'VALID','http_status':200},
            'scm_events':[{'log':'System','provider':'Service Control Manager','id':7031,
                'time':'2026-12-16T12:00:00Z','message':'Service stopped; "password":"top secret phrase"'}],
            'dotnet_events':[], 'logs':{'agent':{'present':True,'entries':[
                {'timestamp':'2026-12-16T12:00:00Z','event':'heartbeat.failed','level':'error',
                 'error_code':'HEARTBEAT_TIMEOUT','message':'Bearer token-secret'}]},
                'updater':{'present':False,'entries':[]}},
        }

    def test_diagnostic_script_is_read_only_fixed_scope_and_never_emits_secrets(self):
        script = build_diagnostic_script(self.machine.machine_id)
        self.assertIn('Get-WinEvent', script)
        self.assertIn('Get-AuthenticodeSignature', script)
        self.assertIn("Get-ScheduledTask -TaskName 'NightOwl Agent Tray'", script)
        self.assertIn("updater_service_model='on_demand_process'", script)
        self.assertIn('ConvertFrom-Json', script)
        self.assertIn('cfg.agentToken', script)
        self.assertIn("NightOwl\\Config\\agent.config.json", script)
        self.assertIn("$legacyConfigPath = Join-Path $agentRoot 'agent.config.json'", script)
        self.assertIn("agent.version.json", script)
        self.assertIn('[System.Net.HttpWebRequest]::Create([uri]$backendUrl)', script)
        self.assertIn('$request.AllowAutoRedirect = $false', script)
        self.assertNotIn('Invoke-WebRequest -Uri $backendUrl', script)
        self.assertIn('BACKEND_PROBE_INVALID_OPERATION', script)
        self.assertNotIn('token_value=', script)
        self.assertNotIn('Start-Service', script)
        self.assertNotIn('Restart-Service', script)
        self.assertNotIn('Invoke-Expression', script)

    def test_sanitizer_preserves_partial_collection_status_without_untrusted_fields(self):
        payload = self.payload()
        payload['_remote_execution'] = {'exit_code':0, 'error_category':'POWERSHELL_RUNTIME',
            'stderr':'warning; NIGHTOWL_AGENT_TOKEN=runtime-secret'}
        payload['collection_status'] = [
            {'category':'agent_configuration','status':'failed','error_code':'CONFIG_QUERY_FAILED',
             'stderr':'password=must-not-pass'},
            {'category':'backend_connectivity','status':'partial','error_code':'BACKEND_CONNECTIVITY_INCOMPLETE'},
            {'category':'invalid name','status':'complete'},
        ]
        result = sanitize_diagnostics(payload, expected_machine_id=self.machine.machine_id)
        self.assertEqual(result['collection_status'], [
            {'category':'agent_configuration','status':'failed','error_code':'CONFIG_QUERY_FAILED'},
            {'category':'backend_connectivity','status':'partial','error_code':'BACKEND_CONNECTIVITY_INCOMPLETE'},
        ])
        self.assertNotIn('must-not-pass', str(result))
        self.assertNotIn('runtime-secret', str(result))
        self.assertEqual(result['execution']['exit_code'], 0)
        self.assertIn('[redacted]', result['execution']['stderr'])

    @skipUnless(os.name == 'nt' and shutil.which('powershell.exe'), 'Requires real Windows PowerShell')
    @override_settings(NIGHTOWL_AGENT_PUBLIC_SERVER_URL='https://127.0.0.1:1')
    def test_generated_diagnostic_parses_and_executes_in_real_powershell_with_partial_data(self):
        script = build_diagnostic_script(self.machine.machine_id)
        parsed = subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-Command','-'],
            input=script, text=True, capture_output=True, timeout=20)
        self.assertEqual(parsed.returncode, 0, parsed.stderr[:500])
        with tempfile.NamedTemporaryFile('w', suffix='.ps1', encoding='utf-8-sig', delete=False) as handle:
            handle.write(script)
            path = handle.name
        try:
            executed = subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-File',path],
                text=True, capture_output=True, timeout=45)
        finally:
            os.unlink(path)
        self.assertEqual(executed.returncode, 0, executed.stderr[:500])
        result = json.loads(executed.stdout)
        self.assertEqual(result['expected_machine_id'], self.machine.machine_id)
        self.assertTrue(result['collection_status'])
        self.assertIn('agent_configuration', {item['category'] for item in result['collection_status']})
        self.assertNotIn('agentToken', executed.stdout)
        self.assertIn(result['backend']['error_code'], ('BACKEND_CONNECT_FAILED','BACKEND_TIMEOUT'))
        self.assertEqual(result['backend']['tls'], 'UNKNOWN')

    def test_backend_probe_details_are_whitelisted_and_sanitized(self):
        payload = self.payload()
        payload['backend'].update({
            'redirected': True,
            'redirect_target_scheme': 'https',
            'redirect_target_host': 'canonical.example.test',
            'error_code': 'BACKEND_HTTP_REDIRECT',
            'exception_type': 'InvalidOperationException',
            'raw_exception': 'Bearer very-secret',
        })
        result = sanitize_diagnostics(payload, expected_machine_id=self.machine.machine_id)
        self.assertEqual(result['backend']['redirected'], True)
        self.assertEqual(result['backend']['redirect_target_host'], 'canonical.example.test')
        self.assertEqual(result['backend']['error_code'], 'BACKEND_HTTP_REDIRECT')
        self.assertEqual(result['backend']['exception_type'], 'InvalidOperationException')
        self.assertNotIn('raw_exception', str(result))
        self.assertNotIn('very-secret', str(result))

    def test_sanitization_redacts_sensitive_text_and_limits_to_whitelisted_fields(self):
        result = sanitize_diagnostics(self.payload(), expected_machine_id=self.machine.machine_id)
        serialized = str(result)
        self.assertNotIn('topsecret', serialized)
        self.assertNotIn('top secret phrase', serialized)
        self.assertNotIn('token-secret', serialized)
        self.assertEqual(result['services'][0]['exit_code'], 1067)
        self.assertEqual(result['updater_service_model'], 'on_demand_process')
        self.assertEqual(result['tray_task'][0]['state'], 'Ready')
        self.assertEqual(result['configuration']['token_present'], True)
        self.assertEqual(result['configuration']['config_location'], 'legacy_install_dir')
        self.assertNotIn('agentToken', serialized)
        self.assertIn('agent_service_stopped', result['facts'])
        self.assertIn('review_service_exit_codes_and_recent_events', result['recommendations'])
        self.assertEqual(result['scm_events'][0]['time'], '2026-12-16T12:00:00Z')

    def test_free_text_sanitizer_covers_common_credential_encodings(self):
        payload = self.payload()
        payload['scm_events'][0]['message'] = (
            'Bearer bearer-secret Basic basic-secret "password":"phrase secret" '
            'NIGHTOWL_AGENT_TOKEN=env-secret --password cli-secret '
            'pwd=short-secret; api_key=api-secret '
            'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.signature-secret '
            'https://user:url-secret@host/path'
        )
        serialized = str(sanitize_diagnostics(payload, expected_machine_id=self.machine.machine_id))
        for secret in ('bearer-secret', 'basic-secret', 'phrase secret', 'env-secret', 'cli-secret',
                       'short-secret', 'api-secret',
                       'eyJhbGciOiJIUzI1NiJ9', 'signature-secret', 'url-secret'):
            self.assertNotIn(secret, serialized)

    def test_missing_configuration_and_identity_are_not_misreported_as_corrupt(self):
        payload = self.payload()
        payload['configuration'] = {'present':False, 'valid':False, 'identity_present':False,
            'identity_valid':False, 'machine_id_matches':False, 'identity_machine_id_matches':False}
        result = sanitize_diagnostics(payload, expected_machine_id=self.machine.machine_id)
        self.assertIn('agent_configuration_missing', result['facts'])
        self.assertNotIn('agent_configuration_invalid', result['facts'])
        self.assertIn('local_identity_file_missing', result['facts'])
        self.assertNotIn('local_identity_file_invalid_or_mismatched', result['facts'])

    def test_payload_for_other_machine_is_rejected(self):
        payload = self.payload()
        payload['expected_machine_id'] = 'different-machine'
        with self.assertRaisesMessage(ValueError, 'diagnostic_identity_mismatch'):
            sanitize_diagnostics(payload, expected_machine_id=self.machine.machine_id)

    def test_diagnostic_can_be_queued_when_agent_is_online(self):
        result = diagnose_agent(self.machine, self.actor, 'fixture-admin', 'fixture-password')
        self.assertEqual(result['status'], 'QUEUED')
        self.mocks['start_remote_install'].assert_called_once()
        job = RemoteInstallJob.objects.get(pk=result['job_id'])
        self.assertEqual(job.diagnostics['operation'], 'agent_diagnostic')
        self.assertNotIn('fixture-password', str(job.diagnostics))

    def test_worker_persists_only_structured_sanitized_result(self):
        queued = diagnose_agent(self.machine, self.actor, 'fixture-admin', 'fixture-password')
        with mock.patch('dashboard.remote_install_preflight._winrm_probe', return_value=self.payload()) as probe:
            run_agent_diagnostic(queued['job_id'], 'fixture-admin', 'fixture-password')
        job = RemoteInstallJob.objects.get(pk=queued['job_id'])
        self.assertEqual(job.status, 'COMPLETED', (job.status, job.error_code, job.diagnostics))
        self.assertEqual(job.diagnostics['diagnostic']['services'][0]['state'], 'Stopped')
        self.assertEqual(probe.call_args.kwargs['expected_computer'], self.computer)
        self.assertNotIn('fixture-password', str(job.diagnostics))
        self.assertNotIn('topsecret', str(job.diagnostics))
        self.assertNotIn('token-secret', str(job.diagnostics))

    def test_worker_preserves_safe_winrm_probe_failure_code(self):
        from dashboard.remote_install_preflight import ProbeFailure
        queued = diagnose_agent(self.machine, self.actor, 'fixture-admin', 'fixture-password')
        with mock.patch('dashboard.remote_install_preflight._winrm_probe', side_effect=ProbeFailure('TLS_VALIDATION_FAILED')):
            run_agent_diagnostic(queued['job_id'], 'fixture-admin', 'fixture-password')
        job = RemoteInstallJob.objects.get(pk=queued['job_id'])
        self.assertEqual(job.status, 'FAILED')
        self.assertEqual(job.error_code, 'TLS_VALIDATION_FAILED')
        self.assertNotIn('fixture-password', str(job.diagnostics))

    def test_worker_and_status_api_preserve_sanitized_remote_failure_context(self):
        from dashboard.remote_install_preflight import ProbeFailure
        queued = diagnose_agent(self.machine, self.actor, 'fixture-admin', 'fixture-password')
        failure = ProbeFailure('REMOTE_POWERSHELL_SYNTAX_ERROR', stage='REMOTE_PARSE', exception='RuntimeError',
            remote_exit_code=1, remote_error_category='POWERSHELL_SYNTAX',
            remote_stderr='ParserError; NIGHTOWL_AGENT_TOKEN=must-not-persist')
        with mock.patch('dashboard.remote_install_preflight._winrm_probe', side_effect=failure):
            run_agent_diagnostic(queued['job_id'], 'fixture-admin', 'fixture-password')
        job = RemoteInstallJob.objects.get(pk=queued['job_id'])
        persisted_failure = job.diagnostics['failure']
        self.assertEqual(persisted_failure['stage'], 'REMOTE_PARSE')
        self.assertEqual(persisted_failure['category'], 'POWERSHELL_SYNTAX')
        self.assertEqual(persisted_failure['remote_exit_code'], 1)
        self.assertEqual(persisted_failure['exception_type'], 'RuntimeError')
        self.assertNotIn('must-not-persist', str(job.diagnostics))
        client = Client()
        client.force_login(self.actor)
        response = client.get(reverse('agent-recovery-status', args=[self.machine.pk]), secure=True)
        self.assertEqual(response.json()['latest_diagnostic']['failure']['stage'], 'REMOTE_PARSE')
        self.assertEqual(response.json()['latest_diagnostic']['failure']['remote_exit_code'], 1)
        self.assertEqual(response.json()['latest_diagnostic']['failure']['exception_type'], 'RuntimeError')
        self.assertNotIn('must-not-persist', response.content.decode())

    def test_http_diagnostic_is_staff_https_and_does_not_wait_for_remote_job(self):
        client = Client()
        client.force_login(self.actor)
        url = reverse('agent-offline-diagnose', args=[self.machine.pk])
        body = {'username':'fixture-admin','password':'fixture-password'}
        self.assertEqual(client.post(url, body, content_type='application/json').status_code, 403)
        response = client.post(url, body, content_type='application/json', secure=True)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()['status'], 'QUEUED')
        self.assertNotIn('fixture-password', response.content.decode())

    def test_status_api_exposes_structured_diagnostic_for_endpoint(self):
        job = RemoteInstallJob.objects.create(target_hostname=self.machine.hostname,
            target_fqdn=self.machine.fqdn, requested_by=self.actor, endpoint=self.machine,
            status='COMPLETED', stage='COMPLETED', finished_at=timezone.now(),
            diagnostics={'operation':'agent_diagnostic','diagnostic':sanitize_diagnostics(
                self.payload(), expected_machine_id=self.machine.machine_id)})
        client = Client()
        client.force_login(self.actor)
        response = client.get(reverse('agent-recovery-status', args=[self.machine.pk]), secure=True)
        self.assertEqual(response.json()['latest_diagnostic']['id'], str(job.pk))
        self.assertEqual(response.json()['latest_diagnostic']['diagnostic']['agent_version'], '0.1.1.0-rc45')
        self.assertNotContains(response, 'topsecret')
