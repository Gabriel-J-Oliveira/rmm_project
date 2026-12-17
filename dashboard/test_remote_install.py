import io
import json
import os
import subprocess
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.middleware.csrf import _get_new_csrf_string
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone
from django.conf import settings

from agents.models import AgentMachine, AgentDeploymentToken, AgentRelease, InventorySnapshot
from dashboard.models import RemoteInstallJob
from dashboard import remote_install
from dashboard.remote_install_preflight import ProbeFailure


SENTINEL = 'SUPER_SECRET_REMOTE_INSTALL_91827'
COMPUTER = {
    'hostname': 'lab-01', 'fqdn': 'lab-01.control.local',
    'sid': 'S-1-5-21-1-2-3-1001',
    'distinguished_name': 'CN=lab-01,OU=Lab,DC=control,DC=local',
}
ENDPOINT_IP = '192.168.104.20'
READY = {'status': 'READY', 'checks': {}, 'target': {
    'selected_ip': ENDPOINT_IP, 'ipv4_addresses': [ENDPOINT_IP],
    'endpoint_attempts': [{'ip': ENDPOINT_IP, 'tcp_status': 'OPEN', 'status': 'SELECTED'}],
    'winrm_transport': 'HTTPS_TLS_VALIDATED', 'winrm_port': 5986,
}}
CONTRACT = {
    'release_id': '49deaa29-b916-4691-99db-732e477e80f7',
    'version': '0.1.1.0-rc44', 'channel': 'development', 'package_sha256': 'c' * 64,
    'git_commit': 'a' * 40, 'build_id': 'd' * 32, 'installer_sha256': 'b' * 64,
    'installer_contract_valid': True, 'release_validated': True,
    'installer_source': 'https://nightowl.controlsul.com.br/downloads/nightowl-agent/releases/0.1.1.0-rc44/Install-NightOwlAgentDotNet.ps1',
    'package_url': 'https://nightowl.controlsul.com.br/downloads/nightowl-agent/releases/0.1.1.0-rc44/NightOwl.Agent.Windows.zip',
    'signing_key_id': 'synthetic', 'trusted_public_keys': {'keys': []},
}


def recorded_outputs(outputs, endpoint=None):
    values = iter(outputs)
    def command(*args, **kwargs):
        code = next(values)
        if kwargs.get('on_event'):
            if endpoint is not None:
                deployment = AgentDeploymentToken.objects.get(metadata__remote_install_job_id=str(kwargs['lease_job_id']))
                deployment.mark_enrolled(endpoint)
                endpoint.machine_id = endpoint.machine_id or str(uuid.uuid4())
                endpoint.agent_version = CONTRACT['version']
                endpoint.last_seen_at = timezone.now() + timedelta(seconds=1)
                endpoint.save()
                InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname,
                    collected_at=timezone.now(), raw_payload={'snapshot_source': 'heartbeat',
                    'machine_id': endpoint.machine_id, 'agent_version': CONTRACT['version']})
            kwargs['on_event']('STARTED', None)
            kwargs['on_event']('FINISHED', code)
        return code
    return command


class RemoteInstallJobTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('install-admin', password='synthetic', is_staff=True)
        AgentRelease.objects.create(id=CONTRACT['release_id'], version=CONTRACT['version'], channel=CONTRACT['channel'], package_url=CONTRACT['package_url'], sha256=CONTRACT['package_sha256'])
        def selected_contract():
            base = settings.NIGHTOWL_AGENT_PUBLIC_SERVER_URL.rstrip('/')
            return {**CONTRACT, 'installer_source': base + '/downloads/nightowl-agent/releases/0.1.1.0-rc44/Install-NightOwlAgentDotNet.ps1',
                    'package_url': base + '/downloads/nightowl-agent/releases/0.1.1.0-rc44/NightOwl.Agent.Windows.zip'}
        contract = mock.patch.object(remote_install, 'validate_install_release', side_effect=selected_contract)
        contract.start()
        self.addCleanup(contract.stop)

    def job(self, **changes):
        fields = dict(target_hostname='lab-01', target_fqdn=COMPUTER['fqdn'],
                      target_ad_dn=COMPUTER['distinguished_name'], requested_by=self.user,
                      active_slot='global', runner_heartbeat_at=timezone.now())
        fields.update(changes)
        return RemoteInstallJob.objects.create(**fields)

    def test_global_single_active_job_and_stale_reconciliation(self):
        with mock.patch.object(remote_install, '_ad_target', side_effect=lambda fqdn: {
                **COMPUTER, 'fqdn': fqdn}):
            first = remote_install.create_remote_install_job(COMPUTER['fqdn'], self.user)
            with self.assertRaisesMessage(remote_install.InstallFailure, 'INSTALL_ALREADY_RUNNING'):
                remote_install.create_remote_install_job(COMPUTER['fqdn'], self.user)
            RemoteInstallJob.objects.filter(pk=first.pk).update(
                runner_heartbeat_at=timezone.now() - timedelta(minutes=2))
            remote_install.reconcile_stale_jobs()
            first.refresh_from_db()
            self.assertEqual(first.status, 'INTERRUPTED')
            self.assertIsNone(first.active_slot)
            second = remote_install.create_remote_install_job(COMPUTER['fqdn'], self.user)
            self.assertNotEqual(first.pk, second.pk)

    def test_stale_install_outcome_blocks_reinstallation(self):
        job = self.job(stage='INSTALLING', status='RUNNING',
                       runner_heartbeat_at=timezone.now() - timedelta(minutes=2))
        remote_install.reconcile_stale_jobs()
        job.refresh_from_db()
        self.assertEqual(job.status, 'OUTCOME_UNKNOWN')
        self.assertEqual(job.active_slot, 'global')
        with mock.patch.object(remote_install, '_ad_target', side_effect=lambda fqdn: {
                **COMPUTER, 'fqdn': fqdn}):
            with self.assertRaisesMessage(remote_install.InstallFailure, 'INSTALL_RECONCILIATION_REQUIRED'):
                remote_install.create_remote_install_job(COMPUTER['fqdn'], self.user)
            with self.assertRaisesMessage(remote_install.InstallFailure, 'INSTALL_ALREADY_RUNNING'):
                remote_install.create_remote_install_job('another.control.local', self.user)
        RemoteInstallJob.objects.filter(pk=job.pk).update(
            created_at=timezone.now() - remote_install.UNKNOWN_SLOT_HOLD - timedelta(minutes=1))
        remote_install.reconcile_stale_jobs()
        job.refresh_from_db()
        self.assertIsNone(job.active_slot)

    def test_interrupted_offline_recovery_releases_slot_but_keeps_unknown_outcome(self):
        job = self.job(stage='CONNECTING', status='RUNNING',
            runner_heartbeat_at=timezone.now() - timedelta(minutes=2),
            diagnostics={'operation':'offline_recovery','safe_to_retry':'NO',
                         'dispatch_started_at':timezone.now().isoformat(),
                         'command_executed':'UNKNOWN'})
        remote_install.reconcile_stale_jobs()
        job.refresh_from_db()
        self.assertEqual(job.status, 'OUTCOME_UNKNOWN')
        self.assertEqual(job.error_code, 'RUNNER_INTERRUPTED')
        self.assertIsNone(job.active_slot)
        self.assertFalse(remote_install.job_is_retry_safe(job))

    def test_credential_pipe_only_and_no_secret_in_job_argv_or_env(self):
        job = self.job()
        class CapturePipe(io.BytesIO):
            def close(self):
                self.captured = self.getvalue()
                super().close()

        proc = SimpleNamespace(stdin=CapturePipe())
        with mock.patch.object(remote_install.subprocess, 'Popen', return_value=proc) as spawn:
            remote_install.start_remote_install(job, 'CONTROL\\Admin', SENTINEL)
        self.assertIn(SENTINEL.encode(), proc.stdin.captured)
        self.assertNotIn(SENTINEL, repr(spawn.call_args))
        self.assertNotIn(SENTINEL, json.dumps(list(RemoteInstallJob.objects.values()), default=str))
        self.assertNotIn('password', [field.name for field in RemoteInstallJob._meta.fields])

    def test_runner_spawn_failure_releases_slot(self):
        job = self.job()
        with mock.patch.object(remote_install.subprocess, 'Popen', side_effect=OSError(SENTINEL)):
            with self.assertRaisesMessage(remote_install.InstallFailure, 'RUNNER_START_FAILED'):
                remote_install.start_remote_install(job, 'admin', SENTINEL)
        job.refresh_from_db()
        self.assertEqual(job.status, 'INTERRUPTED')
        self.assertIsNone(job.active_slot)

    def test_runner_revalidates_pinned_sid_after_preflight_before_installer(self):
        job = self.job(diagnostics={'target_ad_sid': COMPUTER['sid']})
        changed = {**COMPUTER, 'sid': 'S-1-5-21-1-2-3-999'}
        with mock.patch.object(remote_install.threading, 'Thread'), \
                mock.patch.object(remote_install, '_ad_target', side_effect=[COMPUTER, changed]), \
                mock.patch.object(remote_install, 'run_remote_install_preflight', return_value=READY), \
                mock.patch.object(remote_install, '_remote_script') as execute, \
                mock.patch.object(remote_install, '_prepare_deployment') as enrollment:
            remote_install.run_remote_install(job.pk, 'admin', SENTINEL)
        execute.assert_not_called()
        enrollment.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.error_code, 'TARGET_CHANGED')
        self.assertFalse(job.diagnostics.get('invocation_attempted'))

    def test_remote_command_uses_only_static_script_in_argv(self):
        protocol = mock.Mock()
        protocol.open_shell.return_value = 'synthetic-shell'
        protocol.run_command.return_value = 'synthetic-command'
        protocol.get_command_output_raw.return_value = (b'synthetic-output', b'synthetic-error', 0, True)
        with mock.patch.object(remote_install, '_new_winrm_protocol', return_value=protocol), \
                mock.patch.object(remote_install, '_verify_remote_identity_session'):
            code = remote_install._remote_script(COMPUTER['fqdn'], 'admin', SENTINEL, 'exit 0', 3,
                endpoint_ip=ENDPOINT_IP, expected_computer=COMPUTER)
        self.assertEqual(code, 0)
        self.assertNotIn(SENTINEL, repr(protocol.run_command.call_args))
        protocol.cleanup_command.assert_called_once()
        protocol.close_shell.assert_called_once()

    def test_remote_command_uses_transport_selected_by_preflight(self):
        protocol = mock.Mock()
        protocol.open_shell.return_value = 'synthetic-shell'
        protocol.run_command.return_value = 'synthetic-command'
        protocol.get_command_output_raw.return_value = (b'', b'', 0, True)
        selected = {'scheme': 'http', 'port': 5985,
                    'message_encryption': 'always', 'label': 'HTTP_NTLM_ENCRYPTED'}
        with mock.patch.object(remote_install, '_new_winrm_protocol', return_value=protocol) as create, \
                mock.patch.object(remote_install, '_verify_remote_identity_session'):
            remote_install._remote_script(COMPUTER['fqdn'], 'admin', SENTINEL, 'exit 0', 3,
                endpoint_ip=ENDPOINT_IP, expected_computer=COMPUTER, winrm_transport=selected)
        self.assertEqual(create.call_args.kwargs['transport'], selected)
        for code in ('WINRM_REDIRECT_BLOCKED', 'WINRM_CA_TRUST_INVALID'):
            with self.subTest(code=code), mock.patch.object(
                    remote_install, '_new_winrm_protocol', side_effect=ProbeFailure(code)):
                with self.assertRaisesMessage(remote_install.InstallFailure, code):
                    remote_install._remote_script(COMPUTER['fqdn'], 'admin', SENTINEL, 'exit 0', 3,
                        endpoint_ip=ENDPOINT_IP, expected_computer=COMPUTER)

    def test_remote_identity_is_verified_on_pinned_session_before_installer_command(self):
        protocol = mock.Mock()
        protocol.open_shell.return_value = 'synthetic-shell'
        with mock.patch.object(remote_install, '_new_winrm_protocol', return_value=protocol) as create, \
                mock.patch.object(remote_install, '_verify_remote_identity_session',
                                  side_effect=ProbeFailure('REMOTE_IDENTITY_MISMATCH')):
            with self.assertRaisesMessage(remote_install.InstallFailure, 'REMOTE_IDENTITY_MISMATCH'):
                remote_install._remote_script(COMPUTER['fqdn'], 'admin', SENTINEL, 'exit 0', 3,
                    endpoint_ip=ENDPOINT_IP, expected_computer=COMPUTER)
        self.assertEqual(create.call_args.kwargs['pinned_address'], ENDPOINT_IP)
        protocol.run_command.assert_not_called()
        protocol.send_command_input.assert_not_called()
        protocol.close_shell.assert_called_once_with('synthetic-shell')

    def test_ntlm_challenge_failure_is_not_reported_as_transport_or_dispatched(self):
        protocol = mock.Mock()
        protocol.open_shell.side_effect = PermissionError(
            'Access denied: Server did not respond with NTLM challenge token ' + SENTINEL)
        with mock.patch.object(remote_install, '_new_winrm_protocol', return_value=protocol):
            with self.assertRaisesMessage(remote_install.InstallFailure, 'AUTH_NEGOTIATION_FAILED') as raised:
                remote_install._remote_script(COMPUTER['fqdn'], 'admin', SENTINEL, 'exit 0', 3,
                    endpoint_ip=ENDPOINT_IP, expected_computer=COMPUTER)
        self.assertFalse(raised.exception.command_attempted)
        self.assertNotIn(SENTINEL, str(raised.exception))
        protocol.run_command.assert_not_called()
        protocol.send_command_input.assert_not_called()

    def test_unrelated_permission_error_remains_sanitized_transport_failure(self):
        protocol = mock.Mock()
        protocol.open_shell.side_effect = PermissionError('local access denied ' + SENTINEL)
        with mock.patch.object(remote_install, '_new_winrm_protocol', return_value=protocol):
            with self.assertRaisesMessage(remote_install.InstallFailure, 'WINRM_PROTOCOL_ERROR') as raised:
                remote_install._remote_script(COMPUTER['fqdn'], 'admin', SENTINEL, 'exit 0', 3,
                    endpoint_ip=ENDPOINT_IP, expected_computer=COMPUTER)
        self.assertFalse(raised.exception.command_attempted)
        self.assertNotIn(SENTINEL, str(raised.exception))

    def test_failed_revalidation_never_invokes_installer(self):
        job = self.job()
        failed = {'status': 'NOT_READY', 'checks': {'AUTHENTICATION': {'status': 'FAIL', 'code': 'AUTHENTICATION_FAILED'}}}
        with mock.patch.object(remote_install.threading, 'Thread'), \
                mock.patch.object(remote_install, '_ad_target', return_value=COMPUTER), \
                mock.patch.object(remote_install, 'run_remote_install_preflight', return_value=failed), \
                mock.patch.object(remote_install, '_remote_script') as command:
            remote_install.run_remote_install(job.pk, 'admin', SENTINEL)
        command.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, 'FAILED')
        self.assertEqual(job.error_code, 'AUTHENTICATION_FAILED')

    def test_wrapper_code_25_proves_installer_not_started(self):
        job = self.job()
        def blocked(*args, **kwargs):
            kwargs['on_event']('NOT_STARTED', 25)
            return 25
        with mock.patch.object(remote_install.threading, 'Thread'), \
                mock.patch.object(remote_install, '_ad_target', return_value=COMPUTER), \
                mock.patch.object(remote_install, 'run_remote_install_preflight', return_value=READY), \
                mock.patch.object(remote_install, '_matching_endpoint', return_value=None), \
                mock.patch.object(remote_install, '_remote_script', side_effect=blocked) as command:
            remote_install.run_remote_install(job.pk, 'admin', SENTINEL)
        self.assertEqual(command.call_count, 1)
        job.refresh_from_db()
        self.assertEqual(job.status, 'FAILED')
        self.assertEqual(job.error_code, 'NIGHTOWL_INSTALLATION_DETECTED')
        self.assertFalse(job.diagnostics['invocation_attempted'])
        self.assertIsNone(job.diagnostics['installer_started_at'])
        self.assertIsNone(job.diagnostics['installer_finished_at'])
        self.assertIsNone(job.diagnostics['installer_exit_code'])
        self.assertEqual(job.diagnostics['safe_to_retry'], 'NO')

    def test_target_and_preflight_gates_never_invoke_installer(self):
        failures = ('AD_COMPUTER_DISABLED', 'TARGET_MANAGED_OR_CONFLICT',
                    'UNSAFE_TARGET_ADDRESS', 'ADMIN_REQUIRED', 'NIGHTOWL_INSTALLATION_DETECTED')
        for code in failures:
            with self.subTest(code=code):
                job = self.job()
                target_failure = code in ('AD_COMPUTER_DISABLED', 'TARGET_MANAGED_OR_CONFLICT')
                preflight = {'status': 'NOT_READY', 'checks': {
                    'GATE': {'status': 'FAIL', 'code': code}}}
                with mock.patch.object(remote_install.threading, 'Thread'), \
                        mock.patch.object(remote_install, '_ad_target',
                                          side_effect=ProbeFailure(code) if target_failure else None,
                                          return_value=None if target_failure else COMPUTER), \
                        mock.patch.object(remote_install, 'run_remote_install_preflight', return_value=preflight), \
                        mock.patch.object(remote_install, '_remote_script') as command:
                    remote_install.run_remote_install(job.pk, 'admin', SENTINEL)
                command.assert_not_called()
                job.refresh_from_db()
                self.assertEqual(job.status, 'FAILED')
                self.assertEqual(job.error_code, code)
                job.delete()

    def test_ad_identity_change_after_preflight_blocks_install(self):
        job = self.job()
        changed = {**COMPUTER, 'distinguished_name': 'CN=lab-01,OU=Other,DC=control,DC=local'}
        with mock.patch.object(remote_install.threading, 'Thread'), \
                mock.patch.object(remote_install, '_ad_target', side_effect=[COMPUTER, changed]), \
                mock.patch.object(remote_install, 'run_remote_install_preflight', return_value=READY), \
                mock.patch.object(remote_install, '_remote_script') as command:
            remote_install.run_remote_install(job.pk, 'admin', SENTINEL)
        command.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, 'FAILED')
        self.assertEqual(job.error_code, 'TARGET_CHANGED')

    @override_settings(NIGHTOWL_AGENT_PUBLIC_SERVER_URL='https://nightowl.example.test',
                       NIGHTOWL_AGENT_INSTALLER_URL='https://nightowl.example.test/downloads/nightowl-agent/Install-NightOwlAgentDotNet.ps1')
    def test_success_requires_service_enrollment_and_heartbeat(self):
        job = self.job()
        machine = AgentMachine.objects.create(
            hostname='lab-01', fqdn=COMPUTER['fqdn'], domain='control.local',
            agent_token_hash='synthetic-install-result', status='online',
            last_seen_at=timezone.now() + timedelta(seconds=2))
        with mock.patch.object(remote_install.threading, 'Thread'), \
                mock.patch.object(remote_install, '_ad_target', return_value=COMPUTER), \
                mock.patch.object(remote_install, 'run_remote_install_preflight', return_value=READY), \
                mock.patch.object(remote_install, '_matching_endpoint', side_effect=[None, machine, machine]), \
                mock.patch.object(remote_install, '_remote_script', side_effect=recorded_outputs([0, 0], machine)) as command:
            remote_install.run_remote_install(job.pk, 'admin', SENTINEL)
        job.refresh_from_db()
        self.assertEqual(job.status, 'COMPLETED')
        self.assertEqual(job.endpoint_id, machine.pk)
        self.assertIsNone(job.active_slot)
        self.assertEqual(command.call_count, 2)
        self.assertNotIn(SENTINEL, command.call_args_list[0].args[3])

    @override_settings(NIGHTOWL_AGENT_PUBLIC_SERVER_URL='https://nightowl.example.test',
                       NIGHTOWL_AGENT_INSTALLER_URL='https://nightowl.example.test/downloads/nightowl-agent/Install-NightOwlAgentDotNet.ps1')
    def test_installer_failure_and_installed_unverified(self):
        for outputs, expected in [([1], 'OUTCOME_UNKNOWN'), ([0, 1], 'INSTALLED_UNVERIFIED')]:
            job = self.job()
            with mock.patch.object(remote_install.threading, 'Thread'), \
                    mock.patch.object(remote_install, '_ad_target', return_value=COMPUTER), \
                    mock.patch.object(remote_install, 'run_remote_install_preflight', return_value=READY), \
                    mock.patch.object(remote_install, '_matching_endpoint', return_value=None), \
                    mock.patch.object(remote_install, '_remote_script', side_effect=recorded_outputs(outputs)):
                remote_install.run_remote_install(job.pk, 'admin', SENTINEL)
            job.refresh_from_db()
            self.assertEqual(job.status, expected)
            self.assertEqual(job.active_slot, 'global' if expected == 'OUTCOME_UNKNOWN' else None)
            job.delete()

    @override_settings(NIGHTOWL_AGENT_PUBLIC_SERVER_URL='https://nightowl.example.test',
                       NIGHTOWL_AGENT_INSTALLER_URL='https://nightowl.example.test/downloads/nightowl-agent/Install-NightOwlAgentDotNet.ps1')
    def test_enrollment_timeout_remains_unverified(self):
        job = self.job()
        with mock.patch.object(remote_install.threading, 'Thread'), \
                mock.patch.object(remote_install, '_ad_target', return_value=COMPUTER), \
                mock.patch.object(remote_install, 'run_remote_install_preflight', return_value=READY), \
                mock.patch.object(remote_install, '_matching_endpoint', return_value=None), \
                mock.patch.object(remote_install, '_remote_script', side_effect=recorded_outputs([0, 0])), \
                mock.patch.object(remote_install, 'ENROLLMENT_TIMEOUT', 0):
            remote_install.run_remote_install(job.pk, 'admin', SENTINEL)
        job.refresh_from_db()
        self.assertEqual(job.status, 'INSTALLED_UNVERIFIED')
        self.assertEqual(job.error_code, 'ENROLLMENT_TIMEOUT')

    @override_settings(NIGHTOWL_AGENT_PUBLIC_SERVER_URL='https://nightowl.example.test',
                       NIGHTOWL_AGENT_INSTALLER_URL='https://nightowl.example.test/downloads/nightowl-agent/Install-NightOwlAgentDotNet.ps1')
    def test_heartbeat_timeout_remains_unverified(self):
        job = self.job()
        machine = AgentMachine.objects.create(hostname='lab-01', agent_token_hash='synthetic-heartbeat')
        with mock.patch.object(remote_install.threading, 'Thread'), \
                mock.patch.object(remote_install, '_ad_target', return_value=COMPUTER), \
                mock.patch.object(remote_install, 'run_remote_install_preflight', return_value=READY), \
                mock.patch.object(remote_install, '_matching_endpoint', side_effect=[None, machine]), \
                mock.patch.object(remote_install, '_remote_script', side_effect=recorded_outputs([0, 0], machine)), \
                mock.patch.object(remote_install, 'FIRST_HEARTBEAT_TIMEOUT', 0):
            remote_install.run_remote_install(job.pk, 'admin', SENTINEL)
        job.refresh_from_db()
        self.assertEqual(job.status, 'INSTALLED_UNVERIFIED')
        self.assertEqual(job.error_code, 'HEARTBEAT_TIMEOUT')


@override_settings(NIGHTOWL_AGENT_PUBLIC_SERVER_URL='https://nightowl.controlsul.com.br')
class InstallerGuardTests(SimpleTestCase):
    def test_guard_uses_canonical_directory_before_any_mutation(self):
        script = remote_install._installer_script(CONTRACT)
        self.assertIn("$nightOwlRoot = Join-Path $env:ProgramData 'NightOwl'", script)
        self.assertIn("$agentInstall = Join-Path $nightOwlRoot 'AgentDotNet'", script)
        self.assertIn("$agentExe = Join-Path $agentInstall 'NightOwl.Agent.Windows.exe'", script)
        self.assertIn('(Test-Path -LiteralPath $agentExe -PathType Leaf)) { Stop-BeforeInstaller 25 }', script)
        self.assertNotIn('Test-Path -LiteralPath $agentInstall)', script)
        self.assertNotIn("Test-Path -LiteralPath (Join-Path $env:ProgramData 'NightOwl')", script)
        self.assertLess(script.index('Stop-BeforeInstaller 25'), script.index('New-Item'))
        self.assertLess(script.index('Stop-BeforeInstaller 25'), script.index('$process.Start()'))
        self.assertIn("NIGHTOWL_INSTALL:NOT_STARTED:", script)
        for check in ('-MaximumRedirection 0', 'Get-FileHash', 'ParseFile', '$ast.ParamBlock',
                      '-TrustedPublicKeysPath', '-ExpectedVersion', '-ExpectedChannel',
                      '-ExpectedPackageSha256', '-ExpectedGitCommit',
                      'NIGHTOWL_INSTALL:STARTED', 'NIGHTOWL_INSTALL:FINISHED:'):
            self.assertIn(check, script)
        for check in ('Get-FileHash', 'ParseFile', '$names -notcontains'):
            self.assertLess(script.index(check), script.index('$process.Start()'))

    @skipUnless(os.name == 'nt', 'Isolated PowerShell guard runs on the Windows build host')
    def test_real_guard_with_synthetic_bootstrap_directory_and_service(self):
        # Execute only the generated read-only guard, never the wrapper's installer body.
        guard = remote_install._installer_script(CONTRACT).split('$dir =', 1)[0]
        for service, agent_directory, expected in ((False, False, 0), (False, True, 25), (True, False, 25)):
            with self.subTest(service=service, agent_directory=agent_directory):
                mocks = r'''
$env:ProgramData = 'C:\SyntheticProgramData'
$script:ExistingPaths = @('C:\SyntheticProgramData\NightOwl',
    'C:\SyntheticProgramData\NightOwl\AgentDotNet',
    'C:\SyntheticProgramData\NightOwl\Bootstrap', 'C:\SyntheticProgramData\NightOwl\Logs',
    'C:\SyntheticProgramData\NightOwl\Config', 'C:\SyntheticProgramData\NightOwl\Identity',
    'C:\SyntheticProgramData\NightOwl\State', 'C:\SyntheticProgramData\NightOwl\Trust',
    'C:\SyntheticProgramData\NightOwl\Diagnostics', 'C:\SyntheticProgramData\NightOwl\Updates')
function Get-Service {
    param($Name, $ErrorAction)
    if ($Name -ne 'NightOwlAgentDotNet') { throw 'Unexpected service query' }
    if ($script:ServicePresent) { [pscustomobject]@{Name=$Name} }
}
function Test-Path {
    param($LiteralPath, $PathType)
    if ($LiteralPath -ne 'C:\SyntheticProgramData\NightOwl\AgentDotNet\NightOwl.Agent.Windows.exe' -or $PathType -ne 'Leaf') { throw 'Unexpected executable query' }
    return $script:ExistingPaths -contains $LiteralPath
}
'''
                mocks += '\n$script:ServicePresent = $' + str(service).lower() + '\n'
                if agent_directory:
                    mocks += "$script:ExistingPaths += 'C:\\SyntheticProgramData\\NightOwl\\AgentDotNet\\NightOwl.Agent.Windows.exe'\n"
                command = mocks + guard + "\n[Console]::WriteLine('GUARD_PASSED'); exit 0\n"
                result = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command',
                                         '[ScriptBlock]::Create([Console]::In.ReadToEnd()).Invoke()'],
                                        input=command, text=True, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertIn('GUARD_PASSED' if expected == 0 else 'NIGHTOWL_INSTALL:NOT_STARTED:25',
                              result.stdout)
                self.assertNotIn('NIGHTOWL_INSTALL:STARTED', result.stdout)


class RemoteInstallRouteTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('route-admin', password='synthetic', is_staff=True)
        self.client.force_login(self.user)
        self.url = reverse('agent-install-ad-install')
        self.data = {'csrfmiddlewaretoken': 'synthetic-csrf', 'fqdn': COMPUTER['fqdn'],
                     'username': 'admin', 'password': SENTINEL}

    def csrf_client(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        token = _get_new_csrf_string()
        client.cookies['csrftoken'] = token
        return client, {**self.data, 'csrfmiddlewaretoken': token}

    @override_settings(ALLOWED_HOSTS=['testserver'], CSRF_TRUSTED_ORIGINS=['https://testserver'])
    def test_real_multipart_csrf_creates_job_and_returns_json_without_secret(self):
        client, data = self.csrf_client()
        with mock.patch('dashboard.remote_install._ad_target', return_value=COMPUTER), \
                mock.patch('dashboard.ad_install_views.start_remote_install') as runner, \
                mock.patch.object(cache, 'set') as cache_set, self.assertNoLogs(level='ERROR'):
            response = client.post(self.url, data, secure=True, HTTP_ORIGIN='https://testserver')
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.wsgi_request.content_type, 'multipart/form-data')
        # Accessing body here would still fail: success proves the view did not re-read it.
        from django.http.request import RawPostDataException
        with self.assertRaises(RawPostDataException):
            _ = response.wsgi_request.body
        job = RemoteInstallJob.objects.get()
        runner.assert_called_once_with(job, 'admin', SENTINEL)
        self.assertEqual(response.json()['job_id'], str(job.pk))
        self.assertEqual(response.json()['status_url'], reverse('agent-install-job-status', args=[job.pk]))
        self.assertNotIn(SENTINEL, response.content.decode())
        self.assertNotIn(SENTINEL, json.dumps(dict(client.session)))
        self.assertNotIn(SENTINEL, json.dumps(list(RemoteInstallJob.objects.values()), default=str))
        cache_set.assert_not_called()

    @override_settings(ALLOWED_HOSTS=['testserver'], CSRF_TRUSTED_ORIGINS=['https://testserver'])
    def test_invalid_multipart_fields_return_json_4xx_without_job(self):
        client, data = self.csrf_client()
        variants = [
            {k: v for k, v in data.items() if k != 'username'},
            {**data, 'fqdn': '127.0.0.1'}, {**data, 'fqdn': 'x' * 254},
            {**data, 'password': ''}, {**data, 'password': 'x' * 513},
            {**data, 'username': 'x' * 257}, {**data, 'extra': 'x' * 5000},
            {**data, 'username': ['admin', 'another']},
            {**data, 'file': SimpleUploadedFile('unexpected.txt', b'synthetic')},
        ]
        with mock.patch('dashboard.ad_install_views.create_remote_install_job') as create, \
                mock.patch('dashboard.ad_install_views.start_remote_install') as runner:
            for body in variants:
                with self.subTest(fields=tuple(body)):
                    response = client.post(self.url, body, secure=True, HTTP_ORIGIN='https://testserver')
                    self.assertEqual(response.status_code, 400)
                    self.assertIsInstance(response.json(), dict)
                    self.assertNotIn(SENTINEL, response.content.decode())
            create.assert_not_called()
            runner.assert_not_called()
        self.assertEqual(RemoteInstallJob.objects.count(), 0)

    def test_content_length_is_defensive_and_field_limits_are_independent(self):
        from django.test import RequestFactory
        from dashboard.ad_install_views import install_ad_computer
        for length in ('', '-1', 'abc', '4097', '0', '9' * 100):
            request = RequestFactory().post(self.url, self.data, secure=True)
            request.user = self.user
            request._dont_enforce_csrf_checks = True
            request.META['CONTENT_LENGTH'] = length
            with mock.patch('dashboard.ad_install_views.create_remote_install_job') as create:
                response = install_ad_computer(request)
            self.assertEqual(response.status_code, 400)
            self.assertNotIn(SENTINEL, response.content.decode())
            create.assert_not_called()
        request = RequestFactory().post(self.url, {**self.data, 'password': 'x' * 513}, secure=True)
        # Simulate already-parsed data with a forged short header; field limits still reject it.
        _ = request.POST
        request.META['CONTENT_LENGTH'] = '1'
        request.user = self.user
        request._dont_enforce_csrf_checks = True
        with mock.patch('dashboard.ad_install_views.create_remote_install_job') as create:
            self.assertEqual(install_ad_computer(request).status_code, 400)
        create.assert_not_called()

    def test_internal_error_is_sanitized_json(self):
        with mock.patch('dashboard.ad_install_views.create_remote_install_job', side_effect=RuntimeError(SENTINEL)):
            response = self.client.post(self.url, self.data, secure=True)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {'error_code': 'INSTALL_UNAVAILABLE'})
        self.assertNotIn(SENTINEL, response.content.decode())

    def test_authorization_csrf_method_and_no_batch(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        outsider = get_user_model().objects.create_user('outsider', password='synthetic')
        self.client.force_login(outsider)
        self.assertIn(self.client.post(self.url, self.data, secure=True).status_code, (302, 403))
        self.client.force_login(self.user)
        guarded = Client(enforce_csrf_checks=True)
        guarded.force_login(self.user)
        self.assertEqual(guarded.post(self.url, self.data, secure=True).status_code, 403)
        self.assertEqual(self.client.post(self.url, self.data).status_code, 403)
        self.assertEqual(self.client.post(self.url, {**self.data, 'ip': '127.0.0.1'}, secure=True).status_code, 400)
        self.assertEqual(RemoteInstallJob.objects.count(), 0)

    def test_target_failure_and_duplicate_request_are_safe(self):
        with mock.patch('dashboard.remote_install._ad_target', side_effect=ProbeFailure('TARGET_MANAGED_OR_CONFLICT')):
            result = self.client.post(self.url, self.data, secure=True)
        self.assertEqual(result.status_code, 409)
        self.assertEqual(RemoteInstallJob.objects.count(), 0)
        with mock.patch('dashboard.remote_install._ad_target', return_value=COMPUTER), \
                mock.patch('dashboard.ad_install_views.start_remote_install'):
            first = self.client.post(self.url, self.data, secure=True)
            second = self.client.post(self.url, self.data, secure=True)
        self.assertEqual(first.status_code, 202)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(RemoteInstallJob.objects.count(), 1)
        self.assertNotIn(SENTINEL, first.content.decode())
        self.assertNotIn(SENTINEL, second.content.decode())
        self.assertNotIn(SENTINEL, json.dumps(dict(self.client.session)))

    def test_status_endpoint_only_exposes_safe_fields(self):
        job = RemoteInstallJob.objects.create(
            target_hostname='lab-01', target_fqdn=COMPUTER['fqdn'],
            target_ad_dn=COMPUTER['distinguished_name'], requested_by=self.user,
            active_slot='global', runner_heartbeat_at=timezone.now())
        url = reverse('agent-install-job-status', args=[job.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertNotIn(SENTINEL, response.content.decode())
        self.assertNotIn('password', response.json())
        outsider = get_user_model().objects.create_user('status-outsider', password='synthetic')
        self.client.force_login(outsider)
        self.assertIn(self.client.get(url).status_code, (302, 403))
