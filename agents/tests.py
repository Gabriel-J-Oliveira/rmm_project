import uuid
import csv
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from unittest import mock, skipUnless
from pathlib import Path
from io import StringIO
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import AuditEvent, AgentDeploymentToken, AgentEnrollmentLog, AgentJob, AgentJobResultReceipt, AgentJobResultReceiptProgression, AgentLocalUninstallAuthorization, AgentMachine, AgentOperationalStatus, AgentRelease, AgentReleaseAudit, AgentReleaseGroup, AgentReleaseRootKey, AgentReleaseSigningKey, AgentReleaseTrustBundle, AgentUninstallRequest, InventorySnapshot, hash_enrollment_token
from .job_progress import job_progress_message, job_progress_percentage, job_stage, job_stale_info, sanitize_job_value
from .lifecycle_jobs import agent_job_parameters
from .services import agent_release_artifact_channel, build_repair_agent_job_payload, build_update_agent_job_payload, deterministic_rollout_bucket, evaluate_agent_update_policy, find_repair_agent_release, update_agent_requires_bootstrap
from .services import change_agent_release_rollout, promote_agent_release, publish_agent_release, revoke_agent_release, supersede_agent_release
from .versioning import compare_versions, normalize_agent_version, parse_semver, sort_versions
from .management.commands.security_preflight import Command as SecurityPreflightCommand, INSECURE_SECRET_KEY_FALLBACK


class SecurityPreflightCommandTests(SimpleTestCase):
    def run_preflight(self, *args):
        output = StringIO()
        call_command('security_preflight', *args, stdout=output)
        return output.getvalue()

    def load_https_settings(self, extra_env, remove_env=None):
        env = os.environ.copy()
        for name in remove_env or []:
            env.pop(name, None)
        env.update(extra_env)
        completed = subprocess.run(
            [
                sys.executable,
                '-c',
                """
import json
import environ
from unittest import mock

with mock.patch.object(environ.Env, "read_env", return_value=None):
    import config.settings as s
    print(json.dumps({
        "session": s.SESSION_COOKIE_SECURE,
        "csrf": s.CSRF_COOKIE_SECURE,
        "redirect": s.SECURE_SSL_REDIRECT,
        "proxy": s.SECURE_PROXY_SSL_HEADER,
        "hsts": s.SECURE_HSTS_SECONDS,
        "hsts_subdomains": s.SECURE_HSTS_INCLUDE_SUBDOMAINS,
        "hsts_preload": s.SECURE_HSTS_PRELOAD,
    }))
""",
            ],
            cwd=settings.BASE_DIR,
            env=env,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        return json.loads(completed.stdout)

    def test_https_cookie_and_redirect_defaults_are_secure_when_debug_false(self):
        values = self.load_https_settings(
            {'DJANGO_DEBUG': 'False', 'DJANGO_SECRET_KEY': 'test-secret'},
            remove_env=[
                'DJANGO_SESSION_COOKIE_SECURE',
                'DJANGO_CSRF_COOKIE_SECURE',
                'DJANGO_SECURE_SSL_REDIRECT',
                'DJANGO_SECURE_HSTS_SECONDS',
                'DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS',
                'DJANGO_SECURE_HSTS_PRELOAD',
            ],
        )

        self.assertTrue(values['session'])
        self.assertTrue(values['csrf'])
        self.assertTrue(values['redirect'])
        self.assertEqual(values['proxy'], ['HTTP_X_FORWARDED_PROTO', 'https'])
        self.assertEqual(values['hsts'], 0)
        self.assertFalse(values['hsts_subdomains'])
        self.assertFalse(values['hsts_preload'])

    def test_https_cookie_and_redirect_can_be_disabled_explicitly_for_development(self):
        values = self.load_https_settings({
            'DJANGO_DEBUG': 'True',
            'DJANGO_SECRET_KEY': 'test-secret',
            'DJANGO_SESSION_COOKIE_SECURE': 'False',
            'DJANGO_CSRF_COOKIE_SECURE': 'False',
            'DJANGO_SECURE_SSL_REDIRECT': 'False',
            'DJANGO_SECURE_HSTS_SECONDS': '0',
            'DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS': 'False',
            'DJANGO_SECURE_HSTS_PRELOAD': 'False',
        })

        self.assertFalse(values['session'])
        self.assertFalse(values['csrf'])
        self.assertFalse(values['redirect'])

    def test_hsts_can_be_configured_by_environment(self):
        values = self.load_https_settings({
            'DJANGO_DEBUG': 'False',
            'DJANGO_SECRET_KEY': 'test-secret',
            'DJANGO_SECURE_HSTS_SECONDS': '31536000',
            'DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS': 'True',
            'DJANGO_SECURE_HSTS_PRELOAD': 'False',
        })

        self.assertEqual(values['hsts'], 31536000)
        self.assertTrue(values['hsts_subdomains'])
        self.assertFalse(values['hsts_preload'])

    def test_settings_test_disables_ssl_redirect_from_runtime_environment(self):
        env = os.environ.copy()
        env['DJANGO_SETTINGS_MODULE'] = 'config.settings_test'
        env['DJANGO_SECURE_SSL_REDIRECT'] = 'True'
        completed = subprocess.run(
            [
                sys.executable,
                '-c',
                """
import json
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings_test")
from django.conf import settings

print(json.dumps({"redirect": settings.SECURE_SSL_REDIRECT}))
""",
            ],
            cwd=settings.BASE_DIR,
            env=env,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        values = json.loads(completed.stdout)
        self.assertFalse(values['redirect'])

    @override_settings(
        DEBUG=False,
        SECRET_KEY='production-secret-value-not-printed',
        ALLOWED_HOSTS=['nightowl.test'],
        CSRF_TRUSTED_ORIGINS=['https://nightowl.test'],
        SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
        SESSION_COOKIE_SECURE=True,
        CSRF_COOKIE_SECURE=True,
        SECURE_SSL_REDIRECT=True,
        SECURE_HSTS_SECONDS=31536000,
        DATABASES={'default': {'ENGINE': 'django.db.backends.postgresql', 'NAME': 'nightowl'}},
        NIGHTOWL_PUBLIC_URL='https://nightowl.test',
        NIGHTOWL_AGENT_PUBLIC_SERVER_URL='https://nightowl.test',
        NIGHTOWL_AGENT_INSTALLER_URL='https://nightowl.test/downloads/nightowl-agent/Install-NightOwlAgentDotNet.ps1',
        NIGHTOWL_AGENT_HEARTBEAT_URL='https://nightowl.test/api/agent/heartbeat/',
        AD_AUTH_CONFIG={
            'ENABLED': True,
            'SERVER_URI': 'ldaps://ad.example.local',
            'BIND_DN': 'CN=NightOwl,OU=Service,DC=example,DC=local',
            'BIND_PASSWORD': 'ad-secret-value-not-printed',
            'REQUIRE_TLS': True,
        },
        EMAIL_HOST='smtp.example.local',
        EMAIL_HOST_PASSWORD='smtp-secret-value-not-printed',
        EMAIL_USE_TLS=True,
        EMAIL_USE_SSL=False,
    )
    def test_security_preflight_does_not_print_secret_values(self):
        output = self.run_preflight()

        self.assertNotIn('production-secret-value-not-printed', output)
        self.assertNotIn('ad-secret-value-not-printed', output)
        self.assertNotIn('smtp-secret-value-not-printed', output)
        self.assertNotIn('CN=NightOwl', output)
        self.assertIn('[PASS] DATABASE engine=postgresql', output)

    @override_settings(DEBUG=True)
    def test_security_preflight_detects_debug(self):
        output = self.run_preflight()

        self.assertIn('[WARN] DEBUG=true', output)

    @override_settings(SECRET_KEY=INSECURE_SECRET_KEY_FALLBACK)
    def test_security_preflight_detects_fallback_secret_key(self):
        output = self.run_preflight()

        self.assertIn('[FAIL] SECRET_KEY fallback in use', output)

    @override_settings(ALLOWED_HOSTS=['*'])
    def test_security_preflight_detects_wildcard_allowed_hosts(self):
        output = self.run_preflight()

        self.assertIn('[WARN] ALLOWED_HOSTS wildcard enabled', output)

    @override_settings(DEBUG=False, DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}})
    def test_security_preflight_detects_sqlite_in_production(self):
        output = self.run_preflight()

        self.assertIn('[WARN] DATABASE engine=sqlite with DEBUG=false', output)

    @override_settings(DATABASES={'default': {'ENGINE': 'django.db.backends.postgresql', 'NAME': 'nightowl'}})
    def test_security_preflight_recognizes_postgresql(self):
        output = self.run_preflight()

        self.assertIn('[PASS] DATABASE engine=postgresql', output)

    @override_settings(AD_AUTH_CONFIG={'ENABLED': True, 'SERVER_URI': 'ldap://ad.example.local', 'BIND_DN': 'hidden', 'BIND_PASSWORD': 'hidden', 'REQUIRE_TLS': False})
    def test_security_preflight_warns_when_ad_tls_is_not_required(self):
        output = self.run_preflight()

        self.assertIn('[WARN] AD TLS not required', output)
        self.assertIn('[WARN] AD transport not protected', output)

    @override_settings(
        DEBUG=False,
        SECRET_KEY='production-secret',
        ALLOWED_HOSTS=['nightowl.test'],
        CSRF_TRUSTED_ORIGINS=['https://nightowl.test'],
        SESSION_COOKIE_SECURE=True,
        CSRF_COOKIE_SECURE=True,
        SECURE_SSL_REDIRECT=True,
        SECURE_HSTS_SECONDS=0,
        DATABASES={'default': {'ENGINE': 'django.db.backends.postgresql', 'NAME': 'nightowl'}},
        NIGHTOWL_PUBLIC_URL='https://nightowl.test',
        NIGHTOWL_AGENT_PUBLIC_SERVER_URL='https://nightowl.test',
        NIGHTOWL_AGENT_INSTALLER_URL='https://nightowl.test/downloads/nightowl-agent/Install-NightOwlAgentDotNet.ps1',
        NIGHTOWL_AGENT_HEARTBEAT_URL='https://nightowl.test/api/agent/heartbeat/',
        AD_AUTH_CONFIG={'ENABLED': False},
        EMAIL_HOST='smtp.example.local',
        EMAIL_HOST_PASSWORD='smtp-secret-value-not-printed',
        EMAIL_USE_TLS=True,
    )
    def test_security_preflight_strict_fails_when_production_hsts_is_zero(self):
        output = StringIO()

        with self.assertRaises(CommandError):
            call_command('security_preflight', '--strict', stdout=output)

        self.assertIn('[FAIL] SECURE_HSTS_SECONDS=0', output.getvalue())

    @override_settings(AD_AUTH_CONFIG={'ENABLED': True, 'SERVER_URI': 'ldap://ad.example.local', 'BIND_DN': 'hidden', 'BIND_PASSWORD': 'hidden', 'REQUIRE_TLS': False})
    def test_security_preflight_strict_fails_when_ad_transport_is_unprotected(self):
        output = StringIO()

        with self.assertRaises(CommandError):
            call_command('security_preflight', '--strict', stdout=output)

        self.assertIn('[FAIL] AD TLS not required', output.getvalue())
        self.assertIn('[FAIL] AD transport not protected', output.getvalue())

    def secure_strict_settings(self, ad_config):
        return override_settings(
            DEBUG=False,
            SECRET_KEY='production-secret',
            ALLOWED_HOSTS=['nightowl.test'],
            CSRF_TRUSTED_ORIGINS=['https://nightowl.test'],
            SESSION_COOKIE_SECURE=True,
            CSRF_COOKIE_SECURE=True,
            SECURE_SSL_REDIRECT=True,
            SECURE_HSTS_SECONDS=31536000,
            DATABASES={'default': {'ENGINE': 'django.db.backends.postgresql', 'NAME': 'nightowl'}},
            NIGHTOWL_PUBLIC_URL='https://nightowl.test',
            NIGHTOWL_AGENT_PUBLIC_SERVER_URL='https://nightowl.test',
            NIGHTOWL_AGENT_INSTALLER_URL='https://nightowl.test/downloads/nightowl-agent/Install-NightOwlAgentDotNet.ps1',
            NIGHTOWL_AGENT_HEARTBEAT_URL='https://nightowl.test/api/agent/heartbeat/',
            AD_AUTH_CONFIG=ad_config,
            EMAIL_HOST='smtp.example.local',
            EMAIL_USE_TLS=True,
            **{'EMAIL_HOST_PASSWORD': ''},
        )

    def test_security_preflight_strict_passes_for_ldaps(self):
        ad_config = {'ENABLED': True, 'SERVER_URI': 'ldaps://ad.example.local', 'BIND_DN': 'hidden', 'BIND_PASSWORD': 'hidden', 'REQUIRE_TLS': False}
        with self.secure_strict_settings(ad_config):
            output = self.run_preflight('--strict')

        self.assertIn('[PASS] AD TLS provided by LDAPS', output)
        self.assertIn('[PASS] AD transport protected', output)
        self.assertNotIn('hidden', output)

    def test_security_preflight_strict_passes_for_ldap_starttls(self):
        ad_config = {'ENABLED': True, 'SERVER_URI': 'ldap://ad.example.local', 'BIND_DN': 'hidden', 'BIND_PASSWORD': 'hidden', 'REQUIRE_TLS': True}
        with self.secure_strict_settings(ad_config):
            output = self.run_preflight('--strict')

        self.assertIn('[PASS] AD TLS required', output)
        self.assertIn('[PASS] AD transport protected', output)
        self.assertNotIn('hidden', output)

    def test_security_preflight_strict_fails_for_invalid_ad_uri(self):
        ad_config = {'ENABLED': True, 'SERVER_URI': 'ldap://', 'BIND_DN': 'hidden', 'BIND_PASSWORD': 'hidden', 'REQUIRE_TLS': True}
        output = StringIO()
        with self.secure_strict_settings(ad_config):
            with self.assertRaises(CommandError):
                call_command('security_preflight', '--strict', stdout=output)

        text = output.getvalue()
        self.assertIn('[FAIL] AD server URI invalid', text)
        self.assertIn('[FAIL] AD transport not protected', text)
        self.assertNotIn('hidden', text)

    @override_settings(
        DEBUG=False,
        NIGHTOWL_PUBLIC_URL='http://nightowl.test',
        NIGHTOWL_AGENT_PUBLIC_SERVER_URL='http://nightowl.test',
        NIGHTOWL_AGENT_INSTALLER_URL='http://nightowl.test/downloads/nightowl-agent/Install-NightOwlAgentDotNet.ps1',
        NIGHTOWL_AGENT_HEARTBEAT_URL='http://nightowl.test/api/agent/heartbeat/',
    )
    def test_security_preflight_strict_fails_for_production_http_urls(self):
        output = StringIO()

        with self.assertRaises(CommandError):
            call_command('security_preflight', '--strict', stdout=output)

        text = output.getvalue()
        self.assertIn('[FAIL] NIGHTOWL_PUBLIC_URL is not HTTPS', text)
        self.assertIn('[FAIL] NIGHTOWL_AGENT_PUBLIC_SERVER_URL is not HTTPS', text)
        self.assertIn('[FAIL] NIGHTOWL_AGENT_INSTALLER_URL is not HTTPS', text)
        self.assertIn('[FAIL] NIGHTOWL_AGENT_HEARTBEAT_URL is not HTTPS', text)

    @override_settings(
        DEBUG=True,
        NIGHTOWL_PUBLIC_URL='http://localhost:8000',
        NIGHTOWL_AGENT_PUBLIC_SERVER_URL='http://127.0.0.1:8000',
        NIGHTOWL_AGENT_INSTALLER_URL='http://localhost:8000/downloads/nightowl-agent/Install-NightOwlAgentDotNet.ps1',
        NIGHTOWL_AGENT_HEARTBEAT_URL='http://localhost:8000/api/agent/heartbeat/',
    )
    def test_security_preflight_allows_localhost_http_in_debug(self):
        output = self.run_preflight()

        self.assertIn('[PASS] NIGHTOWL_PUBLIC_URL uses DEBUG localhost HTTP', output)
        self.assertIn('[PASS] NIGHTOWL_AGENT_HEARTBEAT_URL uses DEBUG localhost HTTP', output)

    def test_runtime_secret_file_mode_policy(self):
        self.assertTrue(SecurityPreflightCommand._runtime_secret_file_mode_is_safe(0o600))
        self.assertTrue(SecurityPreflightCommand._runtime_secret_file_mode_is_safe(0o640))
        self.assertFalse(SecurityPreflightCommand._runtime_secret_file_mode_is_safe(0o644))
        self.assertFalse(SecurityPreflightCommand._runtime_secret_file_mode_is_safe(0o620))
        self.assertFalse(SecurityPreflightCommand._runtime_secret_file_mode_is_safe(0o606))

    def run_runtime_env_file_preflight(self, root, *args, mode=None, file_type=stat.S_IFREG, expect_error=False):
        output = StringIO()

        def fake_lstat(path):
            if Path(path).name == '.env' and mode is not None:
                return os.stat_result((file_type | mode, 0, 0, 0, 0, 0, 0, 0, 0, 0))
            return original_lstat(path)

        original_lstat = Path.lstat
        with mock.patch.object(SecurityPreflightCommand, '_runtime_secret_file_posix_checks_supported', return_value=True):
            with override_settings(BASE_DIR=Path(root)):
                with mock.patch.object(Path, 'lstat', fake_lstat):
                    if expect_error:
                        with self.assertRaises(CommandError):
                            call_command('security_preflight', *args, stdout=output)
                    else:
                        call_command('security_preflight', *args, stdout=output)
        return output.getvalue()

    def test_security_preflight_missing_env_file_does_not_fail(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output = self.run_runtime_env_file_preflight(temp_dir)

        self.assertIn('[PASS] .env not present; environment/systemd supported', output)

    def test_security_preflight_env_file_0600_passes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            env_path = Path(temp_dir) / '.env'
            env_path.write_text('DJANGO_SECRET_KEY=super-secret-value', encoding='utf-8')
            output = self.run_runtime_env_file_preflight(temp_dir, mode=0o600)

        self.assertIn('[PASS] .env permissions restricted', output)
        self.assertIn('mode=0600', output)
        self.assertNotIn('super-secret-value', output)

    def test_security_preflight_env_file_0640_passes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            env_path = Path(temp_dir) / '.env'
            env_path.write_text('DJANGO_SECRET_KEY=super-secret-value', encoding='utf-8')
            output = self.run_runtime_env_file_preflight(temp_dir, mode=0o640)

        self.assertIn('[PASS] .env permissions restricted', output)
        self.assertIn('mode=0640', output)
        self.assertNotIn('super-secret-value', output)

    def test_security_preflight_env_file_0644_warns_without_secret_content(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            env_path = Path(temp_dir) / '.env'
            env_path.write_text('DJANGO_SECRET_KEY=super-secret-value', encoding='utf-8')
            output = self.run_runtime_env_file_preflight(temp_dir, mode=0o644)

        self.assertIn('[WARN] .env permissions too broad', output)
        self.assertIn('mode=0644', output)
        self.assertNotIn('super-secret-value', output)

    def test_security_preflight_env_file_0644_fails_in_strict_mode(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            env_path = Path(temp_dir) / '.env'
            env_path.write_text('DJANGO_SECRET_KEY=super-secret-value', encoding='utf-8')
            output = self.run_runtime_env_file_preflight(temp_dir, '--strict', mode=0o644, expect_error=True)

        self.assertIn('[FAIL] .env permissions too broad', output)
        self.assertNotIn('super-secret-value', output)

    def test_security_preflight_rejects_env_symlink(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            env_path = Path(temp_dir) / '.env'
            env_path.write_text('DJANGO_SECRET_KEY=super-secret-value', encoding='utf-8')
            output = self.run_runtime_env_file_preflight(temp_dir, mode=0o777, file_type=stat.S_IFLNK)

        self.assertIn('[WARN] .env is symbolic link', output)
        self.assertNotIn('super-secret-value', output)

    @override_settings(DEBUG=True)
    def test_security_preflight_strict_returns_nonzero_for_fail(self):
        output = StringIO()

        with self.assertRaises(CommandError):
            call_command('security_preflight', '--strict', stdout=output)

        self.assertIn('[FAIL] DEBUG=true', output.getvalue())

    def test_security_preflight_git_hygiene_detects_tracked_dotenv_without_values(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            subprocess.run(['git', 'init'], cwd=temp_dir, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            dotenv = Path(temp_dir) / '.env'
            dotenv.write_text('DJANGO_SECRET_KEY=must-not-print\n', encoding='utf-8')
            subprocess.run(['git', 'add', '.env'], cwd=temp_dir, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            with override_settings(BASE_DIR=Path(temp_dir)):
                output = self.run_preflight()

        self.assertIn('[FAIL] .env tracked', output)
        self.assertNotIn('must-not-print', output)

    def test_security_preflight_secret_path_diagnostics_excludes_itself_and_redacts_values(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            command_path = root / 'agents' / 'management' / 'commands'
            command_path.mkdir(parents=True)
            (command_path / 'security_preflight.py').write_text("PATTERN = r'<D>self-match-not-a-real-secret</D>'\n", encoding='utf-8')
            scripts_path = root / 'scripts'
            scripts_path.mkdir()
            (scripts_path / 'fixture.py').write_text("TOKEN = 'deploy_ABC123456789ABC123456789'\n", encoding='utf-8')
            subprocess.run(['git', 'init'], cwd=root, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            subprocess.run(['git', 'add', '.'], cwd=root, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            with override_settings(BASE_DIR=root):
                output = self.run_preflight('--show-secret-paths')

        self.assertIn('tracked token/private key patterns found count=1', output)
        self.assertIn('path=scripts/fixture.py; category=TOKEN_DEPLOY', output)
        self.assertNotIn('deploy_ABC123456789ABC123456789', output)
        self.assertNotIn('self-match-not-a-real-secret', output)
        self.assertNotIn('security_preflight.py; category=', output)

    def test_heartbeat_script_requires_environment_token(self):
        script = (settings.BASE_DIR / 'test_heartbeat.ps1').read_text(encoding='utf-8-sig')

        self.assertIn('$env:NIGHTOWL_AGENT_TOKEN', script)
        self.assertIn('NIGHTOWL_AGENT_TOKEN is required', script)
        self.assertNotRegex(script, r'rmm_live_[A-Za-z0-9_\-]{8,}')

    def test_sensitive_deploy_csv_is_not_tracked_and_gitignore_covers_it(self):
        tracked = subprocess.run(
            ['git', 'ls-files', '--error-unmatch', 'deploy_agents.csv'],
            cwd=settings.BASE_DIR,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        gitignore = (settings.BASE_DIR / '.gitignore').read_text(encoding='utf-8')

        self.assertNotEqual(tracked.returncode, 0)
        self.assertIn('deploy_agents.csv', gitignore)
        self.assertIn('deploy_agents_*.csv', gitignore)


class AgentSecretRemediationTests(TestCase):
    def test_prepare_agent_deploy_blocks_plaintext_tokens_by_default(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            input_path = Path(temp_dir) / 'hosts.txt'
            output_path = Path(temp_dir) / 'deploy_agents.csv'
            input_path.write_text('CS-NEW-001\n', encoding='utf-8')
            stdout = StringIO()

            call_command(
                'prepare_agent_deploy',
                '--input',
                str(input_path),
                '--output',
                str(output_path),
                '--domain',
                'control.local',
                '--server-url',
                'https://nightowl.test',
                stdout=stdout,
            )
            rows = list(csv.DictReader(output_path.open('r', encoding='utf-8')))

        self.assertEqual(rows[0]['agent_token'], '')
        self.assertNotIn('rmm_live_', stdout.getvalue())
        self.assertIn('Plaintext agent token export blocked by default', stdout.getvalue())

    def test_prepare_agent_deploy_requires_explicit_flag_for_plaintext_export(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            input_path = Path(temp_dir) / 'hosts.txt'
            output_path = Path(temp_dir) / 'deploy_agents.csv'
            input_path.write_text('CS-LEGACY-001\n', encoding='utf-8')
            stdout = StringIO()

            call_command(
                'prepare_agent_deploy',
                '--input',
                str(input_path),
                '--output',
                str(output_path),
                '--domain',
                'control.local',
                '--server-url',
                'https://nightowl.test',
                '--allow-plaintext-agent-token-export',
                stdout=stdout,
            )
            rows = list(csv.DictReader(output_path.open('r', encoding='utf-8')))

        self.assertRegex(rows[0]['agent_token'], r'^rmm_live_')
        self.assertNotIn(rows[0]['agent_token'], stdout.getvalue())
        self.assertIn('SECURITY WARNING', stdout.getvalue())

    def test_rotate_compromised_agent_tokens_rotates_only_matching_hashes(self):
        compromised_token = AgentMachine.generate_token()
        unrelated_token = AgentMachine.generate_token()
        compromised = AgentMachine(hostname='CS-COMPROMISED', domain='control.local')
        compromised.set_agent_token(compromised_token)
        compromised.save()
        unrelated = AgentMachine(hostname='CS-UNRELATED', domain='control.local')
        unrelated.set_agent_token(unrelated_token)
        unrelated.save()
        old_hash = compromised.agent_token_hash
        unrelated_hash = unrelated.agent_token_hash

        with tempfile.TemporaryDirectory() as temp_dir:
            csv_path = Path(temp_dir) / 'deploy_agents.csv'
            csv_path.write_text(f'hostname,agent_token\nCS-COMPROMISED,{compromised_token}\n', encoding='utf-8')
            stdout = StringIO()
            call_command('rotate_compromised_agent_tokens', '--token-csv', str(csv_path), '--apply', stdout=stdout)

        compromised.refresh_from_db()
        unrelated.refresh_from_db()
        output = stdout.getvalue()

        self.assertNotEqual(compromised.agent_token_hash, old_hash)
        self.assertEqual(unrelated.agent_token_hash, unrelated_hash)
        self.assertNotIn(compromised_token, output)
        self.assertNotIn(unrelated_token, output)
        self.assertIn(f'endpoint_id={compromised.id}; hostname=CS-COMPROMISED; matched=true; rotated=true', output)

        response = Client(HTTP_AUTHORIZATION=f'Bearer {compromised_token}').post(
            '/api/agent/heartbeat/',
            data={'machine_id': str(compromised.id), 'hostname': 'CS-COMPROMISED'},
            content_type='application/json',
        )
        self.assertIn(response.status_code, {401, 403})


class AgentOperationalDiagnosticsTests(TestCase):
    def setUp(self):
        self.token = 'rmm_live_test_token'
        self.machine = AgentMachine(
            machine_id='machine-001',
            hostname='CS-TEST-001',
            domain='CONTROL',
            agent_token_hash='',
        )
        self.machine.set_agent_token(self.token)
        self.machine.save()
        self.client = Client(HTTP_AUTHORIZATION=f'Bearer {self.token}')

    def test_legacy_heartbeat_still_accepted(self):
        response = self.client.post(
            '/api/agent/heartbeat/',
            data={
                'machine_id': 'machine-001',
                'hostname': 'CS-TEST-001',
                'agent_version': '0.1.0.8',
                'timestamp': timezone.now().isoformat(),
            },
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.machine.refresh_from_db()
        self.assertEqual(self.machine.agent_version, '0.1.0.8')

    def test_heartbeat_accepts_prerelease_agent_versions(self):
        response = self.client.post(
            '/api/agent/heartbeat/',
            data={
                'machine_id': 'machine-001',
                'hostname': 'CS-TEST-001',
                'agent_version': '0.1.1.0-rc2',
                'tray_version': '0.1.1.0-rc2',
                'updater_version': '0.1.1.0-rc2',
                'timestamp': timezone.now().isoformat(),
            },
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.machine.refresh_from_db()
        self.assertEqual(self.machine.agent_version, '0.1.1.0-rc2')

    def test_purged_heartbeat_cannot_reactivate_endpoint(self):
        self.machine.status = AgentMachine.STATUS_UNINSTALLED
        self.machine.agent_lifecycle_status = 'purged'
        self.machine.save(update_fields=['status', 'agent_lifecycle_status', 'updated_at'])

        response = self.client.post(
            '/api/agent/heartbeat/',
            data={
                'machine_id': 'machine-001',
                'hostname': 'CS-TEST-001',
                'agent_version': '0.1.1.0-rc36',
                'timestamp': timezone.now().isoformat(),
            },
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)

        call_command('mark_offline_agents', threshold_minutes=15, stdout=StringIO())
        self.machine.refresh_from_db()
        self.assertEqual(self.machine.agent_lifecycle_status, 'purged')
        self.assertEqual(self.machine.status, AgentMachine.STATUS_UNINSTALLED)

    def test_uninstalled_heartbeat_cannot_reactivate_endpoint(self):
        self.machine.status = AgentMachine.STATUS_UNINSTALLED
        self.machine.agent_lifecycle_status = AgentMachine.STATUS_UNINSTALLED
        self.machine.save(update_fields=['status', 'agent_lifecycle_status', 'updated_at'])

        response = self.client.post(
            '/api/agent/heartbeat/',
            data={
                'machine_id': 'machine-001',
                'hostname': 'CS-TEST-001',
                'agent_version': '0.1.1.0-rc36',
                'timestamp': timezone.now().isoformat(),
            },
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)

        call_command('mark_offline_agents', threshold_minutes=15, stdout=StringIO())
        self.machine.refresh_from_db()
        self.assertEqual(self.machine.agent_lifecycle_status, AgentMachine.STATUS_UNINSTALLED)
        self.assertEqual(self.machine.status, AgentMachine.STATUS_UNINSTALLED)

    def test_terminal_lifecycle_operational_status_does_not_become_healthy(self):
        self.machine.status = AgentMachine.STATUS_UNINSTALLED
        self.machine.agent_lifecycle_status = 'purged'
        self.machine.save(update_fields=['status', 'agent_lifecycle_status', 'updated_at'])

        response = self.client.post(
            '/api/agent/status/',
            data={
                'machine_id': 'machine-001',
                'agent': {
                    'installed_version': '0.1.1.0-rc36',
                    'service_status': 'Running',
                },
            },
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.machine.refresh_from_db()
        status = AgentOperationalStatus.objects.get(endpoint=self.machine)
        self.assertEqual(self.machine.status, AgentMachine.STATUS_UNINSTALLED)
        self.assertEqual(self.machine.agent_lifecycle_status, 'purged')
        self.assertEqual(status.health_indicator, AgentOperationalStatus.HEALTH_OFFLINE)

    def test_heartbeat_normalizes_long_product_versions(self):
        product_version = '0.1.1.0-rc2+4cede41a96bc45baa85d3a30a17d44b1.36c72a1e5ed17b7cbfbb4515a6f9b549cfe1b2f8'
        response = self.client.post(
            '/api/agent/heartbeat/',
            data={
                'machine_id': 'machine-001',
                'hostname': 'CS-TEST-001',
                'agent_version': product_version,
                'tray_version': product_version,
                'updater_version': product_version,
                'agent': {
                    'version': product_version,
                    'tray_version': product_version,
                    'updater_version': product_version,
                    'informational_version': product_version,
                    'build_id': '4cede41a96bc45baa85d3a30a17d44b1',
                    'git_commit': '36c72a1e5ed17b7cbfbb4515a6f9b549cfe1b2f8',
                },
                'timestamp': timezone.now().isoformat(),
            },
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.machine.refresh_from_db()
        self.assertEqual(self.machine.agent_version, '0.1.1.0-rc2')

    def test_invalid_version_shape_does_not_update_agent_version(self):
        response = self.client.post(
            '/api/agent/heartbeat/',
            data={
                'machine_id': 'machine-001',
                'hostname': 'CS-TEST-001',
                'agent_version': 'not-a-version',
                'timestamp': timezone.now().isoformat(),
            },
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.machine.refresh_from_db()
        self.assertEqual(self.machine.agent_version, '')

    def test_status_endpoint_records_diagnostics(self):
        response = self.client.post(
            '/api/agent/status/',
            data={
                'machine_id': 'machine-001',
                'agent': {
                    'installed_version': '0.1.0.8',
                    'available_version': '0.1.0.9',
                    'service_status': 'Running',
                    'running_job_count': 1,
                },
                'updater': {
                    'update_id': str(uuid.uuid4()),
                    'job_id': str(uuid.uuid4()),
                    'from_version': '0.1.0.7',
                    'target_version': '0.1.0.8',
                    'current_stage': 'completed',
                    'status': 'completed',
                    'health_check_confirmed': True,
                },
                'result_queue': {
                    'pending_count': 2,
                    'retrying_count': 1,
                    'quarantined_count': 0,
                    'queue_full': False,
                },
            },
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        status = AgentOperationalStatus.objects.get(endpoint=self.machine)
        self.assertEqual(status.installed_version, '0.1.0.8')
        self.assertEqual(status.available_version, '0.1.0.9')
        self.assertEqual(status.result_pending_count, 2)
        self.assertEqual(status.health_indicator, AgentOperationalStatus.HEALTH_ATTENTION)

    def test_status_rejects_machine_id_mismatch(self):
        response = self.client.post(
            '/api/agent/status/',
            data={'machine_id': 'other-machine', 'agent': {'installed_version': '0.1.0.8'}},
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(AgentOperationalStatus.objects.filter(endpoint=self.machine).exists())

    def test_job_result_idempotency(self):
        job = AgentJob.objects.create(endpoint=self.machine, job_type=AgentJob.TYPE_PING)
        result_id = str(uuid.uuid4())
        payload = {
            'job_id': str(job.id),
            'status': 'completed',
            'result': {'type': 'ping', 'success': True},
            'duration_seconds': 1,
        }

        first = self.client.post('/api/agent/jobs/result/', data=payload, content_type='application/json', HTTP_IDEMPOTENCY_KEY=result_id)
        second = self.client.post('/api/agent/jobs/result/', data=payload, content_type='application/json', HTTP_IDEMPOTENCY_KEY=result_id)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.json()['duplicate'])
        self.assertEqual(AgentJobResultReceipt.objects.filter(result_id=result_id).count(), 1)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
        self.assertEqual(job.result_id, result_id)

    def test_job_result_persistence_redacts_secret_like_output(self):
        job = AgentJob.objects.create(endpoint=self.machine, job_type=AgentJob.TYPE_PING)
        result_id = str(uuid.uuid4())
        fake_bearer = 'FAKE_BEARER_SECRET_VALUE_1234567890'
        fake_token = 'SYNTHETIC_TOKEN_VALUE_1234567890'
        fake_password = 'CorrectHorseBatteryStapleSynthetic!'
        payload = {
            'job_id': str(job.id),
            'status': 'failed',
            'exit_code': 1,
            'stdout': f'Authorization: Bearer {fake_bearer}',
            'stderr': f'https://nightowl.test/api?token={fake_token}',
            'error_message': f'password={fake_password}',
            'result': {
                'type': 'ping',
                'success': False,
                'agent_token': fake_token,
                'details': {
                    'message': f'Bearer {fake_bearer}',
                    'url': f'https://nightowl.test/download?token={fake_token}',
                },
            },
        }

        response = self.client.post('/api/agent/jobs/result/', data=payload, content_type='application/json', HTTP_IDEMPOTENCY_KEY=result_id)

        self.assertEqual(response.status_code, 200)
        job.refresh_from_db()
        receipt = AgentJobResultReceipt.objects.get(result_id=result_id)
        persisted = json.dumps({
            'stdout': job.stdout,
            'stderr': job.stderr,
            'error_message': job.error_message,
            'result': job.result,
            'receipt': receipt.first_payload,
            'audit': list(AuditEvent.objects.filter(endpoint=self.machine).values_list('metadata', flat=True)),
        })
        self.assertIn('[REDACTED]', persisted)
        self.assertNotIn(fake_bearer, persisted)
        self.assertNotIn(fake_token, persisted)
        self.assertNotIn(fake_password, persisted)

    def test_repair_agent_failed_result_remains_failed_in_backend_and_serializer(self):
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_REPAIR_AGENT,
            status=AgentJob.STATUS_RUNNING,
            payload={'operation': 'repair', 'target_version': '0.1.1.0-rc20'},
        )
        result_id = str(uuid.uuid4())
        payload = {
            'job_id': str(job.id),
            'status': 'failed',
            'exit_code': 1,
            'error_code': 'JOB_EXECUTION_FAILED',
            'error_message': 'Instalador do agente nao encontrado no endpoint.',
            'result': {
                'type': 'repair_agent',
                'error_code': 'JOB_EXECUTION_FAILED',
                'error_message': 'Instalador do agente nao encontrado no endpoint.',
            },
        }

        response = self.client.post('/api/agent/jobs/result/', data=payload, content_type='application/json', HTTP_IDEMPOTENCY_KEY=result_id)

        self.assertEqual(response.status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_FAILED)
        self.assertEqual(job.error_code, 'JOB_EXECUTION_FAILED')
        self.assertEqual(job.error_message, 'Instalador do agente nao encontrado no endpoint.')
        self.assertEqual(job.result_id, result_id)
        self.assertEqual(AgentJobResultReceipt.objects.get(result_id=result_id).conflict_count, 0)
        from dashboard.views import serialize_agent_job
        serialized = serialize_agent_job(job)
        self.assertEqual(serialized['status'], 'failed')
        self.assertEqual(serialized['rawStatus'], AgentJob.STATUS_FAILED)
        self.assertEqual(serialized['progressMessage'], 'Instalador do agente nao encontrado no endpoint.')
        self.assertEqual(serialized['errorMessage'], 'Instalador do agente nao encontrado no endpoint.')

    def test_job_result_idempotency_conflict(self):
        job = AgentJob.objects.create(endpoint=self.machine, job_type=AgentJob.TYPE_PING)
        result_id = str(uuid.uuid4())
        first_payload = {'job_id': str(job.id), 'status': 'completed', 'result': {'type': 'ping', 'success': True}}
        second_payload = {'job_id': str(job.id), 'status': 'failed', 'result': {'type': 'ping', 'success': False}}

        self.client.post('/api/agent/jobs/result/', data=first_payload, content_type='application/json', HTTP_IDEMPOTENCY_KEY=result_id)
        response = self.client.post('/api/agent/jobs/result/', data=second_payload, content_type='application/json', HTTP_IDEMPOTENCY_KEY=result_id)

        self.assertEqual(response.status_code, 409)
        receipt = AgentJobResultReceipt.objects.get(result_id=result_id)
        self.assertEqual(receipt.conflict_count, 1)

    def test_uninstall_agent_purge_result_preserves_endpoint_history(self):
        self.machine.agent_version = '0.1.0.8'
        self.machine.save(update_fields=['agent_version', 'updated_at'])
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UNINSTALL_AGENT,
            status=AgentJob.STATUS_RUNNING,
            payload={'mode': 'purge', 'source': 'panel', 'purge_authorized': True, 'timeout_seconds': 900},
        )
        result_id = str(uuid.uuid4())
        payload = {
            'job_id': str(job.id),
            'status': 'completed',
            'exit_code': 0,
            'result': {
                'type': 'uninstall_agent',
                'mode': 'purge',
                'uninstall_status': 'completed',
            },
        }

        response = self.client.post('/api/agent/jobs/result/', data=payload, content_type='application/json', HTTP_IDEMPOTENCY_KEY=result_id)

        self.assertEqual(response.status_code, 200)
        job.refresh_from_db()
        self.machine.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
        self.assertTrue(self.machine.is_active)
        self.assertEqual(self.machine.status, AgentMachine.STATUS_UNINSTALLED)
        self.assertEqual(self.machine.agent_lifecycle_status, 'purged')
        self.assertEqual(self.machine.last_installed_agent_version, '0.1.0.8')
        self.assertTrue(AuditEvent.objects.filter(event_type='agent.purge.confirmed', endpoint=self.machine).exists())


class AgentAdministrativeUninstallTests(TestCase):
    def setUp(self):
        self.agent_token = 'agent-uninstall-token'
        self.machine = AgentMachine.objects.create(
            machine_id='machine-uninstall-001',
            hostname='CS-UNINSTALL-001',
            domain='CONTROL',
            agent_version='0.1.1.0-rc24',
            status=AgentMachine.STATUS_OFFLINE,
        )
        self.machine.set_agent_token(self.agent_token)
        self.machine.save(update_fields=['agent_token_hash'])
        self.operator = get_user_model().objects.create_user(
            username='uninstall-admin',
            password='CorrectHorseBatteryStaple1!',
            is_staff=True,
        )
        self.operator.user_permissions.add(Permission.objects.get(codename='uninstall_agent'))
        self.purge_operator = get_user_model().objects.create_user(
            username='purge-admin',
            password='CorrectHorseBatteryStaple2!',
            is_staff=True,
        )
        self.purge_operator.user_permissions.add(Permission.objects.get(codename='purge_agent'))
        self.portal = Client()
        self.portal.force_login(self.operator)
        self.agent = Client(HTTP_AUTHORIZATION=f'Bearer {self.agent_token}')

    def test_panel_uninstall_reauth_creates_offline_queued_job_without_password(self):
        response = self.portal.post(
            reverse('api-endpoint-uninstall', kwargs={'pk': str(self.machine.id)}),
            {
                'username': 'uninstall-admin',
                'password': 'CorrectHorseBatteryStaple1!',
            },
        )

        self.assertEqual(response.status_code, 201)
        uninstall_request = AgentUninstallRequest.objects.get(endpoint=self.machine)
        job = uninstall_request.agent_job
        self.assertIsNotNone(job)
        self.assertEqual(uninstall_request.status, AgentUninstallRequest.STATUS_WAITING_FOR_AGENT)
        self.assertEqual(job.job_type, AgentJob.TYPE_UNINSTALL_AGENT)
        self.assertEqual(job.status, AgentJob.STATUS_QUEUED)
        self.assertEqual(job.payload, {'mode': 'uninstall', 'source': 'panel', 'timeout_seconds': 900})
        self.assertEqual(uninstall_request.agent_job_id, job.id)
        serialized = json.dumps(job.payload)
        self.assertNotIn('uninstall_request_id', serialized)
        self.assertNotIn('CorrectHorseBatteryStaple1!', serialized)
        self.assertFalse(AuditEvent.objects.filter(metadata__icontains='CorrectHorseBatteryStaple1!').exists())

    def test_offline_uninstall_dispatches_once_before_expiry(self):
        response = self.portal.post(
            reverse('api-endpoint-uninstall', kwargs={'pk': str(self.machine.id)}),
            {
                'username': 'uninstall-admin',
                'password': 'CorrectHorseBatteryStaple1!',
            },
        )
        self.assertEqual(response.status_code, 201)
        uninstall_request = AgentUninstallRequest.objects.get(endpoint=self.machine)
        job = uninstall_request.agent_job

        pull = self.agent.get('/api/agent/jobs/pull/')
        self.assertEqual(pull.status_code, 200)
        jobs = pull.json()['jobs']
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]['id'], str(job.id))
        self.assertEqual(jobs[0]['payload'], {'mode': 'uninstall', 'source': 'panel', 'timeout_seconds': 900})
        uninstall_request.refresh_from_db()
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_SENT)
        self.assertEqual(uninstall_request.status, AgentUninstallRequest.STATUS_DISPATCHED)

        second_pull = self.agent.get('/api/agent/jobs/pull/')
        self.assertEqual(second_pull.status_code, 200)
        self.assertEqual(second_pull.json()['jobs'], [])

    def test_panel_cancel_before_dispatch_requires_uninstall_permission(self):
        response = self.portal.post(
            reverse('api-endpoint-uninstall', kwargs={'pk': str(self.machine.id)}),
            {'username': 'uninstall-admin', 'password': 'CorrectHorseBatteryStaple1!'},
        )
        self.assertEqual(response.status_code, 201)
        request_id = response.json()['uninstall_request']['id']

        denied_user = get_user_model().objects.create_user(username='staff-only', password='pw', is_staff=True)
        denied = Client()
        denied.force_login(denied_user)
        denied_response = denied.post(reverse('api-endpoint-uninstall-cancel', kwargs={'pk': str(self.machine.id), 'request_id': request_id}))
        self.assertEqual(denied_response.status_code, 403)

        cancel = self.portal.post(reverse('api-endpoint-uninstall-cancel', kwargs={'pk': str(self.machine.id), 'request_id': request_id}))
        self.assertEqual(cancel.status_code, 200)
        uninstall_request = AgentUninstallRequest.objects.get(id=request_id)
        self.assertEqual(uninstall_request.status, AgentUninstallRequest.STATUS_CANCELLED)
        self.assertEqual(uninstall_request.agent_job.status, AgentJob.STATUS_CANCELLED)
        self.assertIsNotNone(uninstall_request.agent_job.finished_at)
        self.assertTrue(AuditEvent.objects.filter(event_type='agent.uninstall.cancelled', endpoint=self.machine).exists())

        double_cancel = self.portal.post(reverse('api-endpoint-uninstall-cancel', kwargs={'pk': str(self.machine.id), 'request_id': request_id}))
        self.assertEqual(double_cancel.status_code, 200)

    def test_cancelled_uninstall_is_never_dispatched(self):
        response = self.portal.post(
            reverse('api-endpoint-uninstall', kwargs={'pk': str(self.machine.id)}),
            {'username': 'uninstall-admin', 'password': 'CorrectHorseBatteryStaple1!'},
        )
        self.assertEqual(response.status_code, 201)
        request_id = response.json()['uninstall_request']['id']
        cancel = self.portal.post(reverse('api-endpoint-uninstall-cancel', kwargs={'pk': str(self.machine.id), 'request_id': request_id}))
        self.assertEqual(cancel.status_code, 200)

        pull = self.agent.get('/api/agent/jobs/pull/')
        self.assertEqual(pull.status_code, 200)
        self.assertEqual(pull.json()['jobs'], [])

    def test_cancel_after_dispatch_returns_conflict_without_mutating_job(self):
        response = self.portal.post(
            reverse('api-endpoint-uninstall', kwargs={'pk': str(self.machine.id)}),
            {'username': 'uninstall-admin', 'password': 'CorrectHorseBatteryStaple1!'},
        )
        self.assertEqual(response.status_code, 201)
        request_id = response.json()['uninstall_request']['id']
        job = AgentUninstallRequest.objects.get(id=request_id).agent_job
        self.agent.get('/api/agent/jobs/pull/')
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_SENT)

        cancel = self.portal.post(reverse('api-endpoint-uninstall-cancel', kwargs={'pk': str(self.machine.id), 'request_id': request_id}))
        self.assertEqual(cancel.status_code, 409)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_SENT)

    def test_tray_authorization_is_hash_only_single_use_and_creates_real_job(self):
        response = Client().post(
            reverse('agent-self-uninstall-authorize'),
            data=json.dumps({
                'machine_id': self.machine.machine_id,
                'username': 'uninstall-admin',
                'password': 'CorrectHorseBatteryStaple1!',
            }),
            content_type='application/json',
            secure=True,
        )

        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertIn('authorization_token', body)
        self.assertIn('job_id', body)
        token = body['authorization_token']
        authorization = AgentLocalUninstallAuthorization.objects.get(id=body['authorization_id'])
        self.assertEqual(authorization.token_hash, hash_enrollment_token(token))
        self.assertNotEqual(authorization.token_hash, token)
        job = AgentJob.objects.get(id=body['job_id'])
        self.assertEqual(job.status, AgentJob.STATUS_RUNNING)
        self.assertEqual(job.job_type, AgentJob.TYPE_UNINSTALL_AGENT)
        self.assertEqual(job.payload, {'mode': 'uninstall', 'source': 'tray', 'timeout_seconds': 900})
        self.assertEqual(AgentUninstallRequest.objects.get(agent_job=job).id, authorization.uninstall_request_id)
        self.assertNotIn(token, json.dumps(job.payload))
        self.assertNotIn('uninstall_request_id', json.dumps(job.payload))
        self.assertNotIn('CorrectHorseBatteryStaple1!', json.dumps(job.payload))

        consume = Client().post(
            reverse('agent-self-uninstall-consume'),
            data=json.dumps({'machine_id': self.machine.machine_id, 'authorization_token': token}),
            content_type='application/json',
        )
        self.assertEqual(consume.status_code, 200)
        replay = Client().post(
            reverse('agent-self-uninstall-consume'),
            data=json.dumps({'machine_id': self.machine.machine_id, 'authorization_token': token}),
            content_type='application/json',
        )
        self.assertEqual(replay.status_code, 403)

    def test_uninstall_completed_preserves_endpoint_history_and_marks_lifecycle(self):
        uninstall_request = AgentUninstallRequest.objects.create(
            endpoint=self.machine,
            mode=AgentUninstallRequest.MODE_UNINSTALL,
            source=AgentUninstallRequest.SOURCE_PANEL,
            status=AgentUninstallRequest.STATUS_DISPATCHED,
            requested_by='uninstall-admin',
            authorized_by='uninstall-admin',
            expires_at=timezone.now() + timedelta(hours=1),
        )
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UNINSTALL_AGENT,
            status=AgentJob.STATUS_RUNNING,
            payload={'mode': 'uninstall', 'source': 'panel', 'timeout_seconds': 900},
        )
        uninstall_request.agent_job = job
        uninstall_request.save(update_fields=['agent_job', 'updated_at'])
        result_id = str(uuid.uuid4())

        response = self.agent.post(
            '/api/agent/jobs/result/',
            data={
                'job_id': str(job.id),
                'status': 'completed',
                'exit_code': 0,
                'result': {
                    'type': 'uninstall_agent',
                    'mode': 'uninstall',
                    'binary_removed': True,
                    'persistent_data_preserved': True,
                },
            },
            content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=result_id,
        )

        self.assertEqual(response.status_code, 200)
        self.machine.refresh_from_db()
        uninstall_request.refresh_from_db()
        self.assertEqual(uninstall_request.status, AgentUninstallRequest.STATUS_COMPLETED)
        self.assertEqual(self.machine.status, AgentMachine.STATUS_UNINSTALLED)
        self.assertEqual(self.machine.agent_lifecycle_status, AgentMachine.STATUS_UNINSTALLED)
        self.assertEqual(self.machine.last_installed_agent_version, '0.1.1.0-rc24')
        self.assertTrue(AgentJobResultReceipt.objects.filter(result_id=result_id, job=job).exists())

    def test_uninstall_failed_result_marks_request_by_agent_job_relation(self):
        uninstall_request = AgentUninstallRequest.objects.create(
            endpoint=self.machine,
            mode=AgentUninstallRequest.MODE_UNINSTALL,
            source=AgentUninstallRequest.SOURCE_PANEL,
            status=AgentUninstallRequest.STATUS_RUNNING,
            requested_by='uninstall-admin',
            authorized_by='uninstall-admin',
            expires_at=timezone.now() + timedelta(hours=1),
        )
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UNINSTALL_AGENT,
            status=AgentJob.STATUS_RUNNING,
            payload={'mode': 'uninstall', 'source': 'panel', 'timeout_seconds': 900},
        )
        uninstall_request.agent_job = job
        uninstall_request.save(update_fields=['agent_job', 'updated_at'])
        result_id = str(uuid.uuid4())

        response = self.agent.post(
            '/api/agent/jobs/result/',
            data={
                'job_id': str(job.id),
                'status': 'failed',
                'exit_code': 1,
                'error_code': 'UNINSTALL_BINARY_REMOVE_FAILED',
                'error_message': 'Access to the path is denied.',
                'result': {
                    'type': 'uninstall_agent',
                    'mode': 'uninstall',
                    'binary_removed': False,
                    'persistent_data_preserved': True,
                },
            },
            content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=result_id,
        )

        self.assertEqual(response.status_code, 200)
        uninstall_request.refresh_from_db()
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_FAILED)
        self.assertEqual(uninstall_request.status, AgentUninstallRequest.STATUS_FAILED)
        self.assertEqual(uninstall_request.error_code, 'UNINSTALL_BINARY_REMOVE_FAILED')
        self.assertEqual(uninstall_request.error_message, 'Access to the path is denied.')
        self.assertTrue(AgentJobResultReceipt.objects.filter(result_id=result_id, job=job).exists())

    def test_queued_uninstall_expiry_marks_request_expired(self):
        uninstall_request = AgentUninstallRequest.objects.create(
            endpoint=self.machine,
            mode=AgentUninstallRequest.MODE_UNINSTALL,
            source=AgentUninstallRequest.SOURCE_PANEL,
            status=AgentUninstallRequest.STATUS_WAITING_FOR_AGENT,
            requested_by='uninstall-admin',
            authorized_by='uninstall-admin',
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UNINSTALL_AGENT,
            status=AgentJob.STATUS_QUEUED,
            payload={'mode': 'uninstall', 'source': 'panel'},
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        uninstall_request.agent_job = job
        uninstall_request.save(update_fields=['agent_job', 'updated_at'])

        response = self.agent.get('/api/agent/jobs/pull/')

        self.assertEqual(response.status_code, 200)
        uninstall_request.refresh_from_db()
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_EXPIRED)
        self.assertEqual(uninstall_request.status, AgentUninstallRequest.STATUS_EXPIRED)
        self.assertTrue(AuditEvent.objects.filter(event_type='agent.uninstall.expired', endpoint=self.machine).exists())

        second_pull = self.agent.get('/api/agent/jobs/pull/')
        self.assertEqual(second_pull.status_code, 200)
        self.assertEqual(second_pull.json()['jobs'], [])

    def test_panel_purge_requires_specific_permission(self):
        response = self.portal.post(
            reverse('api-endpoint-uninstall', kwargs={'pk': str(self.machine.id)}),
            {
                'mode': 'purge',
                'username': 'uninstall-admin',
                'password': 'CorrectHorseBatteryStaple1!',
                'hostname_confirmation': self.machine.hostname,
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(AgentUninstallRequest.objects.filter(endpoint=self.machine, mode=AgentUninstallRequest.MODE_PURGE).exists())

    def test_panel_purge_requires_hostname_confirmation(self):
        self.portal.force_login(self.purge_operator)
        response = self.portal.post(
            reverse('api-endpoint-uninstall', kwargs={'pk': str(self.machine.id)}),
            {
                'mode': 'purge',
                'username': 'purge-admin',
                'password': 'CorrectHorseBatteryStaple2!',
                'hostname_confirmation': 'wrong-host',
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(AgentUninstallRequest.objects.filter(endpoint=self.machine, mode=AgentUninstallRequest.MODE_PURGE).exists())

    def test_panel_purge_creates_safe_payload_and_preserves_canonical_relation(self):
        from .models import AgentRemovalAudit

        self.portal.force_login(self.purge_operator)
        response = self.portal.post(
            reverse('api-endpoint-uninstall', kwargs={'pk': str(self.machine.id)}),
            {
                'mode': 'purge',
                'username': 'purge-admin',
                'password': 'CorrectHorseBatteryStaple2!',
                'hostname_confirmation': self.machine.hostname,
            },
        )
        self.assertEqual(response.status_code, 201)
        uninstall_request = AgentUninstallRequest.objects.get(endpoint=self.machine, mode=AgentUninstallRequest.MODE_PURGE)
        job = uninstall_request.agent_job
        self.assertEqual(uninstall_request.status, AgentUninstallRequest.STATUS_WAITING_FOR_AGENT)
        self.assertEqual(uninstall_request.source, AgentUninstallRequest.SOURCE_PANEL)
        self.assertEqual(job.payload, {'mode': 'purge', 'source': 'panel', 'timeout_seconds': 900, 'purge_authorized': True})
        self.assertNotIn('CorrectHorseBatteryStaple2!', json.dumps(job.payload))
        self.assertNotIn('uninstall_request_id', json.dumps(job.payload))
        self.assertEqual(AgentUninstallRequest.objects.get(agent_job=job).id, uninstall_request.id)
        self.assertFalse(AuditEvent.objects.filter(metadata__icontains='CorrectHorseBatteryStaple2!').exists())
        audit = AgentRemovalAudit.objects.get(request_id=uninstall_request.pk)
        self.assertEqual(audit.authorized_by, 'purge-admin')
        self.assertEqual(audit.endpoint_id, self.machine.pk)
        self.assertEqual(audit.machine_id, self.machine.machine_id)
        self.assertEqual(audit.outcome, 'pending')

    def test_purge_completed_marks_lifecycle_without_deleting_endpoint_history(self):
        from .agent_removal import record_purge_request
        from .models import AgentRemovalAudit

        uninstall_request = AgentUninstallRequest.objects.create(
            endpoint=self.machine,
            mode=AgentUninstallRequest.MODE_PURGE,
            source=AgentUninstallRequest.SOURCE_PANEL,
            status=AgentUninstallRequest.STATUS_RUNNING,
            requested_by='purge-admin',
            authorized_by='purge-admin',
            expires_at=timezone.now() + timedelta(hours=1),
        )
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UNINSTALL_AGENT,
            status=AgentJob.STATUS_RUNNING,
            payload={'mode': 'purge', 'source': 'panel', 'timeout_seconds': 900, 'purge_authorized': True},
        )
        uninstall_request.agent_job = job
        uninstall_request.save(update_fields=['agent_job', 'updated_at'])
        audit = record_purge_request(self.machine, uninstall_request, job)
        result_id = str(uuid.uuid4())

        response = self.agent.post(
            '/api/agent/jobs/result/',
            data={
                'job_id': str(job.id),
                'status': 'completed',
                'exit_code': 0,
                'result': {
                    'type': 'uninstall_agent',
                    'mode': 'purge',
                    'binary_removed': True,
                    'persistent_data_preserved': False,
                },
            },
            content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=result_id,
        )

        self.assertEqual(response.status_code, 200)
        self.machine.refresh_from_db()
        uninstall_request.refresh_from_db()
        self.assertTrue(self.machine.is_active)
        self.assertEqual(self.machine.status, AgentMachine.STATUS_UNINSTALLED)
        self.assertEqual(self.machine.agent_lifecycle_status, 'purged')
        self.assertEqual(self.machine.agent_uninstalled_by, 'purge-admin')
        self.assertEqual(self.machine.agent_uninstall_source, AgentUninstallRequest.SOURCE_PANEL)
        self.assertEqual(self.machine.last_installed_agent_version, '0.1.1.0-rc24')
        self.assertEqual(uninstall_request.status, AgentUninstallRequest.STATUS_COMPLETED)
        self.assertTrue(AgentJobResultReceipt.objects.filter(result_id=result_id, job=job).exists())
        audit.refresh_from_db()
        self.assertEqual(audit.outcome, 'cleanup_unverified')
        self.assertTrue(audit.binary_removed)
        self.assertFalse(audit.persistent_data_preserved)
        self.assertEqual(audit.result_id, result_id)
        self.machine.delete()
        self.assertTrue(AgentRemovalAudit.objects.filter(request_id=audit.pk, outcome='cleanup_unverified').exists())


class AgentOperationalJobProgressTests(TestCase):
    def setUp(self):
        self.token = 'rmm_live_test_token'
        self.machine = AgentMachine(
            machine_id='machine-001',
            hostname='CS-TEST-001',
            domain='CONTROL',
            agent_token_hash='',
        )
        self.machine.set_agent_token(self.token)
        self.machine.save()
        self.client = Client(HTTP_AUTHORIZATION=f'Bearer {self.token}')

    def test_late_update_rollback_supersedes_completed_only_for_same_execution(self):
        update_id = str(uuid.uuid4())
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_RUNNING,
            payload={'target_version': '0.1.1.0-rc42'},
        )
        first_time = timezone.now() - timedelta(minutes=3)
        completed = {
            'job_id': str(job.id), 'status': 'completed', 'exit_code': 0,
            'finished_at': first_time.isoformat(),
            'result': {
                'update_id': update_id, 'target_version': '0.1.1.0-rc42',
                'previous_version': '0.1.1.0-rc41', 'installed_version': '0.1.1.0-rc42',
                'health_check_confirmed': True,
            },
        }
        result_id = str(uuid.uuid4())
        first = self.client.post('/api/agent/jobs/result/', data=completed, content_type='application/json', HTTP_IDEMPOTENCY_KEY=result_id)
        self.assertEqual(first.status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
        original_receipt = AgentJobResultReceipt.objects.get(result_id=result_id)
        original_hash = original_receipt.payload_sha256

        rollback = {
            'job_id': str(job.id), 'status': 'rolled_back', 'exit_code': 23,
            'finished_at': (first_time + timedelta(minutes=2)).isoformat(),
            'error_code': 'UPDATE_HEALTHCHECK_TIMEOUT',
            'result': {
                'update_id': update_id, 'target_version': '0.1.1.0-rc42',
                'previous_version': '0.1.1.0-rc41', 'installed_version': '0.1.1.0-rc41',
                'rollback_performed': True, 'rollback_confirmed': True,
            },
        }
        second = self.client.post('/api/agent/jobs/result/', data=rollback, content_type='application/json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(second.status_code, 200)
        job.refresh_from_db()
        self.machine.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_ROLLED_BACK)
        self.assertEqual(job.error_code, 'UPDATE_HEALTHCHECK_TIMEOUT')
        self.assertEqual(self.machine.agent_version, '0.1.1.0-rc41')
        self.assertEqual(AgentJobResultReceipt.objects.get(result_id=result_id).payload_sha256, original_hash)
        self.assertTrue(AuditEvent.objects.filter(endpoint=self.machine, event_type='agent.update.late_rollback_reconciled').exists())

        late_completed = self.client.post('/api/agent/jobs/result/', data=completed, content_type='application/json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertTrue(late_completed.json()['ignored'])
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_ROLLED_BACK)

    def test_late_update_rollback_rejects_other_update_and_old_receipt(self):
        job = AgentJob.objects.create(
            endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_COMPLETED,
            finished_at=timezone.now(),
            result={'update_id': 'correct-id', 'target_version': '0.1.1.0-rc42', 'previous_version': '0.1.1.0-rc41'},
        )
        for update_id, finished_at in [
            ('other-id', timezone.now() + timedelta(minutes=1)),
            ('correct-id', timezone.now() - timedelta(minutes=1)),
        ]:
            with self.subTest(update_id=update_id):
                response = self.client.post('/api/agent/jobs/result/', data={
                    'job_id': str(job.id), 'status': 'rolled_back',
                    'finished_at': finished_at.isoformat(),
                    'result': {
                        'update_id': update_id, 'target_version': '0.1.1.0-rc42',
                        'previous_version': '0.1.1.0-rc41', 'installed_version': '0.1.1.0-rc41',
                        'rollback_performed': True, 'rollback_confirmed': True,
                    },
                }, content_type='application/json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.json()['ignored'])
                job.refresh_from_db()
                self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)

    def test_late_rollback_failed_and_duplicate_completion(self):
        update_id = str(uuid.uuid4())
        job = AgentJob.objects.create(
            endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_RUNNING,
        )
        completed = {
            'job_id': str(job.id), 'status': 'completed',
            'finished_at': (timezone.now() - timedelta(minutes=2)).isoformat(),
            'result': {'update_id': update_id, 'installed_version': '0.1.1.0-rc42'},
        }
        result_id = str(uuid.uuid4())
        self.client.post('/api/agent/jobs/result/', data=completed, content_type='application/json', HTTP_IDEMPOTENCY_KEY=result_id)
        duplicate = self.client.post('/api/agent/jobs/result/', data=completed, content_type='application/json', HTTP_IDEMPOTENCY_KEY=result_id)
        self.assertTrue(duplicate.json()['duplicate'])
        failed = self.client.post('/api/agent/jobs/result/', data={
            'job_id': str(job.id), 'status': 'failed',
            'finished_at': timezone.now().isoformat(), 'error_code': 'ROLLBACK_FAILED',
            'result': {
                'update_id': update_id, 'update_status': 'rollback_failed',
                'rollback_error_code': 'ROLLBACK_FAILED',
            },
        }, content_type='application/json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(failed.status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_ROLLBACK_FAILED)

    def test_late_rollback_reuses_result_id_without_conflict(self):
        update_id = str(uuid.uuid4())
        job = AgentJob.objects.create(
            endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_RUNNING,
        )
        result_id = str(uuid.uuid4())
        finished_at = timezone.now() - timedelta(minutes=2)
        partial = {
            'job_id': str(job.id), 'status': 'running',
            'result': {'update_id': update_id, 'update_status': 'runner_started'},
        }
        self.assertEqual(self.client.post(
            '/api/agent/jobs/result/', data=partial, content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=result_id,
        ).status_code, 200)
        first_hash = AgentJobResultReceipt.objects.get(result_id=result_id).payload_sha256
        completed = {
            'job_id': str(job.id), 'status': 'completed',
            'finished_at': finished_at.isoformat(),
            'result': {
                'update_id': update_id, 'target_version': '0.1.1.0-rc42',
                'previous_version': '0.1.1.0-rc41', 'installed_version': '0.1.1.0-rc42',
            },
        }
        self.assertEqual(self.client.post(
            '/api/agent/jobs/result/', data=completed, content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=result_id,
        ).status_code, 200)
        self.assertEqual(AgentJobResultReceiptProgression.objects.filter(receipt__result_id=result_id).count(), 1)
        rollback = {
            'job_id': str(job.id), 'status': 'rolled_back',
            'finished_at': timezone.now().isoformat(),
            'result': {
                'update_id': update_id, 'target_version': '0.1.1.0-rc42',
                'previous_version': '0.1.1.0-rc41', 'installed_version': '0.1.1.0-rc41',
                'rollback_performed': True, 'rollback_confirmed': True,
            },
        }
        from agents.views import _is_late_update_rollback_resolution
        job.refresh_from_db()
        self.assertTrue(_is_late_update_rollback_resolution(job, AgentJob.STATUS_ROLLED_BACK, rollback))
        response = self.client.post(
            '/api/agent/jobs/result/', data=rollback, content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=result_id,
        )
        self.assertEqual(response.status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_ROLLED_BACK)
        self.assertEqual(AgentJobResultReceipt.objects.get(result_id=result_id).conflict_count, 0)
        self.assertEqual(AgentJobResultReceipt.objects.get(result_id=result_id).payload_sha256, first_hash)
        self.assertEqual(AgentJobResultReceipt.objects.filter(job=job).count(), 1)
        self.assertEqual(AgentJobResultReceiptProgression.objects.filter(receipt__result_id=result_id).count(), 2)
        replay = self.client.post(
            '/api/agent/jobs/result/', data=rollback, content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=result_id,
        )
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.json()['duplicate'])
        self.assertEqual(AgentJobResultReceiptProgression.objects.filter(receipt__result_id=result_id).count(), 2)
        self.assertEqual(AuditEvent.objects.filter(endpoint=self.machine,
            event_type='agent.update.late_rollback_reconciled').count(), 1)

    def test_late_rollback_without_update_id_cannot_supersede_completed(self):
        job = AgentJob.objects.create(
            endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_COMPLETED, finished_at=timezone.now() - timedelta(minutes=2),
            result={'target_version': '0.1.1.0-rc42', 'previous_version': '0.1.1.0-rc41'},
        )
        response = self.client.post('/api/agent/jobs/result/', data={
            'job_id': str(job.id), 'status': 'rolled_back',
            'finished_at': timezone.now().isoformat(),
            'result': {
                'target_version': '0.1.1.0-rc42', 'previous_version': '0.1.1.0-rc41',
                'installed_version': '0.1.1.0-rc41', 'rollback_performed': True,
                'rollback_confirmed': True,
            },
        }, content_type='application/json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ignored'])
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
        self.assertEqual(AuditEvent.objects.filter(endpoint=self.machine,
            event_type='agent.update.late_rollback_reconciled').count(), 0)

    def test_rollback_failed_cannot_be_superseded_by_completed(self):
        job = AgentJob.objects.create(
            endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_ROLLBACK_FAILED, finished_at=timezone.now() - timedelta(minutes=2),
            result={'update_id': 'same-update', 'update_status': 'rollback_failed'},
        )
        response = self.client.post('/api/agent/jobs/result/', data={
            'job_id': str(job.id), 'status': 'completed',
            'finished_at': timezone.now().isoformat(),
            'result': {'update_id': 'same-update', 'installed_version': '0.1.1.0-rc42',
                       'health_check_confirmed': True},
        }, content_type='application/json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ignored'])
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_ROLLBACK_FAILED)

    def test_update_job_stage_maps_to_progress_and_message(self):
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_RUNNING,
            payload={'target_version': '0.1.1.0-rc6'},
            result={'update_status': 'downloading', 'target_version': '0.1.1.0-rc6'},
        )

        self.assertEqual(job_progress_percentage(job), 35)
        self.assertIn('Baixando pacote', job_progress_message(job))
        self.assertIn('0.1.1.0-rc6', job_progress_message(job))

    def test_update_target_not_installed_message_never_claims_updated(self):
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_FAILED,
            error_code='UPDATE_TARGET_NOT_INSTALLED',
            payload={'release_id': str(uuid.uuid4()), 'target_version': '0.1.1.0-rc28'},
            result={
                'update_status': 'failed',
                'target_version': '0.1.1.0-rc28',
                'installed_version': '0.1.0.7',
                'original_reason': 'already_current',
            },
        )

        message = job_progress_message(job)

        self.assertIn('Atualizacao nao aplicada', message)
        self.assertNotIn('Atualizado para', message)

    def test_cancelled_job_has_cancelled_stage_and_message(self):
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UNINSTALL_AGENT,
            status=AgentJob.STATUS_CANCELLED,
        )

        self.assertEqual(job_stage(job), 'cancelled')
        self.assertEqual(job_progress_percentage(job), 100)
        self.assertEqual(job_progress_message(job), 'Job cancelado.')

    def test_expired_and_timed_out_jobs_use_timeout_stage(self):
        for status_value in [AgentJob.STATUS_EXPIRED, AgentJob.STATUS_TIMED_OUT]:
            job = AgentJob.objects.create(
                endpoint=self.machine,
                job_type=AgentJob.TYPE_UNINSTALL_AGENT,
                status=status_value,
            )
            with self.subTest(status=status_value):
                self.assertEqual(job_stage(job), 'timed_out')
                self.assertEqual(job_progress_percentage(job), 100)
                self.assertEqual(job_progress_message(job), 'Job expirou ou excedeu o tempo limite.')

    def test_failed_model_statuses_keep_failed_stage(self):
        failed_statuses = [
            AgentJob.STATUS_FAILED,
            AgentJob.STATUS_UNSUPPORTED,
            AgentJob.STATUS_INVALID_PARAMETERS,
            AgentJob.STATUS_INTERRUPTED,
        ]
        for status_value in failed_statuses:
            job = AgentJob.objects.create(
                endpoint=self.machine,
                job_type=AgentJob.TYPE_UNINSTALL_AGENT,
                status=status_value,
            )
            with self.subTest(status=status_value):
                self.assertEqual(job_stage(job), 'failed')

    def test_endpoint_detail_js_guards_update_target_not_installed_label(self):
        js_path = settings.BASE_DIR / 'static' / 'js' / 'endpoint_detail.js'
        text = js_path.read_text(encoding='utf-8')

        self.assertIn('UPDATE_TARGET_NOT_INSTALLED', text)
        self.assertIn('Atualizacao nao aplicada', text)
        self.assertIn('targetVersion && installedVersion && targetVersion !== installedVersion', text)

    def test_endpoint_detail_exposes_restart_action_and_confirmed_gpupdate_result(self):
        js_path = settings.BASE_DIR / 'static' / 'js' / 'endpoint_detail.js'
        text = js_path.read_text(encoding='utf-8')
        self.assertIn("item.id === 'windows_restart'", text)
        self.assertIn('lifecycleButtons.concat(restartButtons)', text)
        self.assertIn('processing_confirmed === true && policyOutput.scope === "computer"', text)

    def test_waiting_health_check_stale_after_five_minutes(self):
        now = timezone.now()
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_RUNNING,
            started_at=now - timedelta(minutes=10),
            result_received_at=now - timedelta(minutes=6),
            result={'update_status': 'waiting_health_check'},
        )

        stale = job_stale_info(job, now=now)
        self.assertTrue(stale['is_stale'])
        self.assertEqual(stale['stale_reason'], 'waiting_health_check_too_long')

    def test_sanitized_job_details_redact_secrets(self):
        sanitized = sanitize_job_value({
            'agent_token': 'secret-token',
            'nested': {'Authorization': 'Bearer secret-value'},
            'message': 'download failed Authorization: Bearer secret-value',
        })

        self.assertEqual(sanitized['agent_token'], '[REDACTED]')
        self.assertEqual(sanitized['nested']['Authorization'], '[REDACTED]')
        self.assertIn('[REDACTED]', sanitized['message'])
        self.assertNotIn('secret-value', json.dumps(sanitized))

    def test_sanitizer_keeps_default_list_bound_and_accepts_action_specific_limit(self):
        values = [{'index': index} for index in range(138)]
        self.assertEqual(len(sanitize_job_value(values)), 100)
        self.assertEqual(len(sanitize_job_value(values, max_list_items=200)), 138)

    def test_partial_result_keeps_running_and_final_result_completes_same_result_id(self):
        job = AgentJob.objects.create(endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT)
        result_id = str(uuid.uuid4())
        partial = {
            'job_id': str(job.id),
            'status': 'running',
            'result': {'update_status': 'runner_started', 'target_version': '0.1.1.0-rc6'},
        }
        final = {
            'job_id': str(job.id),
            'status': 'completed',
            'result': {'update_status': 'completed', 'target_version': '0.1.1.0-rc6'},
            'duration_seconds': 45,
        }

        first = self.client.post('/api/agent/jobs/result/', data=partial, content_type='application/json', HTTP_IDEMPOTENCY_KEY=result_id)
        original = AgentJobResultReceipt.objects.get(result_id=result_id)
        original_hash = original.payload_sha256
        original_payload = original.first_payload
        second = self.client.post('/api/agent/jobs/result/', data=final, content_type='application/json', HTTP_IDEMPOTENCY_KEY=result_id)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
        self.assertEqual(job.duration_seconds, 45)
        self.assertEqual(AgentJobResultReceipt.objects.get(result_id=result_id).conflict_count, 0)
        original.refresh_from_db()
        self.assertEqual((original.payload_sha256, original.first_payload), (original_hash, original_payload))
        progression = AgentJobResultReceiptProgression.objects.get(receipt=original)
        self.assertEqual(progression.job_status, AgentJob.STATUS_COMPLETED)
        self.assertEqual(progression.payload.get('status'), 'completed')
        duplicate = self.client.post('/api/agent/jobs/result/', data=final, content_type='application/json', HTTP_IDEMPOTENCY_KEY=result_id)
        self.assertTrue(duplicate.json()['duplicate'])
        self.assertEqual(original.progressions.count(), 1)

    def test_interrupted_update_can_be_resolved_by_final_completed_result(self):
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_INTERRUPTED,
            result={'update_status': 'runner_started'},
            payload={'target_version': '0.1.1.0-rc6'},
        )
        response = self.client.post(
            '/api/agent/jobs/result/',
            data={
                'job_id': str(job.id),
                'status': 'completed',
                'result': {
                    'update_status': 'completed',
                    'target_version': '0.1.1.0-rc6',
                    'installed_version': '0.1.1.0-rc6',
                    'health_check_confirmed': True,
                },
            },
            content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )

        self.assertEqual(response.status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)

    def test_explicit_update_completed_without_target_installed_becomes_failed(self):
        self.machine.agent_version = '0.1.0.7'
        self.machine.save(update_fields=['agent_version'])
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_RUNNING,
            payload={
                'release_id': str(uuid.uuid4()),
                'target_version': '0.1.1.0-rc28',
            },
        )

        response = self.client.post(
            '/api/agent/jobs/result/',
            data={
                'job_id': str(job.id),
                'status': 'completed',
                'exit_code': 0,
                'stdout': 'Agent already up to date.',
                'result': {
                    'type': 'update_agent',
                    'target_version': '0.1.1.0-rc28',
                    'installed_version': '0.1.0.7',
                    'details': {
                        'reason': 'already_current',
                        'updated': False,
                        'availableVersion': '0.1.0.7',
                    },
                },
            },
            content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )

        self.assertEqual(response.status_code, 200)
        job.refresh_from_db()
        self.machine.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_FAILED)
        self.assertEqual(job.error_code, 'UPDATE_TARGET_NOT_INSTALLED')
        self.assertEqual(job.exit_code, 0)
        self.assertEqual(job.result['target_version'], '0.1.1.0-rc28')
        self.assertEqual(job.result['installed_version'], '0.1.0.7')
        self.assertEqual(job.result['original_reason'], 'already_current')
        self.assertEqual(job.result['available_version'], '0.1.0.7')
        self.assertEqual(self.machine.agent_version, '0.1.0.7')
        self.assertTrue(AuditEvent.objects.filter(endpoint=self.machine, event_type='update.target_not_installed').exists())

    def test_explicit_update_completed_with_target_installed_is_accepted(self):
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_RUNNING,
            payload={
                'release_id': str(uuid.uuid4()),
                'target_version': '0.1.1.0-rc28',
            },
        )

        response = self.client.post(
            '/api/agent/jobs/result/',
            data={
                'job_id': str(job.id),
                'status': 'completed',
                'exit_code': 0,
                'result': {
                    'type': 'update_agent',
                    'target_version': '0.1.1.0-rc28',
                    'installed_version': '0.1.1.0-rc28',
                    'health_check_confirmed': True,
                },
            },
            content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )

        self.assertEqual(response.status_code, 200)
        job.refresh_from_db()
        self.machine.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
        self.assertEqual(job.error_code, '')
        self.assertEqual(self.machine.agent_version, '0.1.1.0-rc28')

    def test_update_restart_interruption_waits_for_reconciliation_then_completes(self):
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_RUNNING,
            payload={'target_version': '0.1.1.0-rc6'},
            result={'update_status': 'runner_started', 'target_version': '0.1.1.0-rc6'},
            timeout_seconds=900,
        )

        restart = self.client.post(
            '/api/agent/jobs/result/',
            data={
                'job_id': str(job.id),
                'status': 'failed',
                'error_code': 'JOB_INTERRUPTED',
                'error_message': 'Job was interrupted by agent restart.',
                'result': {'update_status': 'runner_started', 'target_version': '0.1.1.0-rc6'},
            },
            content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )

        self.assertEqual(restart.status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_RUNNING)
        self.assertEqual(job.result['update_status'], 'awaiting_reconciliation')
        self.assertEqual(job_progress_message(job), 'Agente reiniciando / aguardando confirmacao.')

        final = self.client.post(
            '/api/agent/jobs/result/',
            data={
                'job_id': str(job.id),
                'status': 'completed',
                'result': {
                    'update_status': 'completed',
                    'target_version': '0.1.1.0-rc6',
                    'installed_version': '0.1.1.0-rc6',
                    'health_check_confirmed': True,
                },
            },
            content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )

        self.assertEqual(final.status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
        self.assertTrue(AuditEvent.objects.filter(endpoint=self.machine, event_type='update.reconciled').exists())

    def _timed_out_update_completion(self, *, health=True):
        target = '0.1.1.0-rc49.10'
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_TIMED_OUT,
            error_code='JOB_RUNNING_TIMEOUT',
            payload={'target_version': target, 'release_id': str(uuid.uuid4())},
            result={'update_status': 'runner_started', 'target_version': target},
            started_at=timezone.now() - timedelta(hours=2),
            dispatched_at=timezone.now() - timedelta(hours=2),
            finished_at=timezone.now() - timedelta(hours=1),
        )
        result_id = str(uuid.uuid4())
        payload = {
            'job_id': str(job.id),
            'status': 'completed',
            'exit_code': 0,
            'result': {
                'type': 'update_agent',
                'update_status': 'success',
                'updated': True,
                'target_version': target,
                'installed_version': target,
                'health_check_confirmed': health,
                'service_started': True,
                'machine_id_preserved': True,
            },
        }
        return job, result_id, payload

    def test_timed_out_update_accepts_late_completion_with_version_and_health_proof(self):
        job, result_id, payload = self._timed_out_update_completion()

        response = self.client.post(
            '/api/agent/jobs/result/', data=payload, content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=result_id,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['job_status'], AgentJob.STATUS_COMPLETED)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
        self.assertEqual(job.result_id, result_id)
        audit = AuditEvent.objects.get(endpoint=self.machine, event_type='update.reconciled')
        self.assertEqual(audit.metadata['previous_status'], AgentJob.STATUS_TIMED_OUT)
        self.assertEqual(audit.metadata['previous_error_code'], 'JOB_RUNNING_TIMEOUT')
        self.assertIsNotNone(audit.metadata['previous_finished_at'])
        self.assertEqual(audit.metadata['reconciliation_source'], 'authenticated_late_result')
        self.assertTrue(AgentJobResultReceipt.objects.filter(job=job, result_id=result_id, conflict_count=0).exists())

    def test_timed_out_update_without_health_proof_remains_timed_out(self):
        job, result_id, payload = self._timed_out_update_completion(health=False)

        response = self.client.post(
            '/api/agent/jobs/result/', data=payload, content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=result_id,
        )

        self.assertTrue(response.json()['ignored'])
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_TIMED_OUT)
        self.assertFalse(AuditEvent.objects.filter(endpoint=self.machine, event_type='update.reconciled').exists())

    def test_timed_out_update_with_wrong_installed_version_remains_timed_out(self):
        job, result_id, payload = self._timed_out_update_completion()
        payload['result']['installed_version'] = '0.1.1.0-rc49.9'

        response = self.client.post(
            '/api/agent/jobs/result/', data=payload, content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=result_id,
        )

        self.assertTrue(response.json()['ignored'])
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_TIMED_OUT)

    def test_timed_out_update_can_reconcile_previously_received_identical_receipt(self):
        from .views import _payload_sha256

        job, result_id, payload = self._timed_out_update_completion()
        AgentJobResultReceipt.objects.create(
            result_id=result_id,
            job=job,
            endpoint=self.machine,
            payload_sha256=_payload_sha256(payload),
            first_payload=payload,
        )

        response = self.client.post(
            '/api/agent/jobs/result/', data=payload, content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=result_id,
        )

        self.assertEqual(response.status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
        self.assertEqual(AgentJobResultReceipt.objects.get(result_id=result_id).conflict_count, 0)

    def test_conflicted_timed_out_update_receipt_cannot_reconcile(self):
        from .views import _payload_sha256

        job, result_id, payload = self._timed_out_update_completion()
        AgentJobResultReceipt.objects.create(
            result_id=result_id,
            job=job,
            endpoint=self.machine,
            payload_sha256=_payload_sha256(payload),
            first_payload=payload,
            conflict_count=1,
            last_conflict_at=timezone.now(),
        )

        response = self.client.post(
            '/api/agent/jobs/result/', data=payload, content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=result_id,
        )

        self.assertTrue(response.json()['duplicate'])
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_TIMED_OUT)

    def test_late_job_interrupted_cannot_overwrite_confirmed_update_success(self):
        job, success_result_id, success_payload = self._timed_out_update_completion()
        success = self.client.post(
            '/api/agent/jobs/result/', data=success_payload, content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=success_result_id,
        )
        self.assertEqual(success.status_code, 200)

        interrupted = self.client.post(
            '/api/agent/jobs/result/',
            data={
                'job_id': str(job.id),
                'status': 'failed',
                'error_code': 'JOB_INTERRUPTED',
                'result': {'update_status': 'runner_started', 'target_version': '0.1.1.0-rc49.10'},
            },
            content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )

        self.assertEqual(interrupted.status_code, 200)
        self.assertTrue(interrupted.json()['ignored'])
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
        self.assertEqual(job.error_code, '')
        self.assertTrue(AuditEvent.objects.filter(endpoint=self.machine, event_type='update.reconciled').exists())

    def test_stored_success_receipt_command_reconciles_once_and_preserves_timeout_audit(self):
        job, result_id, payload = self._timed_out_update_completion()
        self.machine.agent_version = '0.1.1.0-rc49.10'
        self.machine.save(update_fields=['agent_version', 'updated_at'])
        AgentJobResultReceipt.objects.create(
            result_id=result_id,
            job=job,
            endpoint=self.machine,
            payload_sha256='a' * 64,
            first_payload=payload,
        )
        AuditEvent.objects.create(
            endpoint=self.machine,
            event_type='job.admin_timeout',
            title='Running job timed out administratively',
            metadata={'job_id': str(job.id), 'status': AgentJob.STATUS_TIMED_OUT},
        )

        call_command(
            'reconcile_timed_out_update_receipt', '--job-id', str(job.id),
            '--result-id', result_id, '--actor', 'gabriel.oliveira', '--reason', 'late result proven', stdout=StringIO(),
        )
        call_command(
            'reconcile_timed_out_update_receipt', '--job-id', str(job.id),
            '--result-id', result_id, '--actor', 'gabriel.oliveira', '--reason', 'late result proven', stdout=StringIO(),
        )

        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
        self.assertEqual(job.result_id, result_id)
        self.assertTrue(AuditEvent.objects.filter(endpoint=self.machine, event_type='job.admin_timeout').exists())
        audit = AuditEvent.objects.get(endpoint=self.machine, event_type='update.reconciled')
        self.assertEqual(audit.metadata['previous_error_code'], 'JOB_RUNNING_TIMEOUT')
        self.assertEqual(audit.metadata['reconciliation_source'], 'authenticated_stored_receipt')
        self.assertEqual(AuditEvent.objects.filter(endpoint=self.machine, event_type='update.reconciled').count(), 1)

    def test_stored_success_receipt_command_rejects_conflicts(self):
        job, result_id, payload = self._timed_out_update_completion()
        self.machine.agent_version = '0.1.1.0-rc49.10'
        self.machine.save(update_fields=['agent_version', 'updated_at'])
        AgentJobResultReceipt.objects.create(
            result_id=result_id,
            job=job,
            endpoint=self.machine,
            payload_sha256='b' * 64,
            first_payload=payload,
            conflict_count=1,
            last_conflict_at=timezone.now(),
        )

        with self.assertRaises(CommandError):
            call_command(
                'reconcile_timed_out_update_receipt', '--job-id', str(job.id),
                '--result-id', result_id, '--actor', 'gabriel.oliveira', '--reason', 'late result proven', stdout=StringIO(),
            )
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_TIMED_OUT)

    def test_update_restart_interruption_can_reconcile_to_rollback(self):
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_RUNNING,
            payload={'target_version': '0.1.1.0-rc6'},
            result={'update_status': 'runner_started', 'target_version': '0.1.1.0-rc6'},
            timeout_seconds=900,
        )

        self.client.post(
            '/api/agent/jobs/result/',
            data={
                'job_id': str(job.id),
                'status': 'interrupted',
                'error_code': 'JOB_INTERRUPTED',
                'result': {'update_status': 'runner_started', 'target_version': '0.1.1.0-rc6'},
            },
            content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        rollback = self.client.post(
            '/api/agent/jobs/result/',
            data={
                'job_id': str(job.id),
                'status': 'rolled_back',
                'error_code': 'UPDATE_SERVICE_START_FAILED',
                'result': {
                    'update_status': 'rolled_back',
                    'target_version': '0.1.1.0-rc6',
                    'installed_version': '0.1.1.0-rc5',
                    'rollback_confirmed': True,
                },
            },
            content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )

        self.assertEqual(rollback.status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_ROLLED_BACK)
        self.assertTrue(AuditEvent.objects.filter(endpoint=self.machine, event_type='update.reconciled').exists())

    def test_common_job_interrupted_remains_interrupted(self):
        job = AgentJob.objects.create(endpoint=self.machine, job_type=AgentJob.TYPE_PING, status=AgentJob.STATUS_RUNNING)

        response = self.client.post(
            '/api/agent/jobs/result/',
            data={
                'job_id': str(job.id),
                'status': 'failed',
                'error_code': 'JOB_INTERRUPTED',
                'error_message': 'Job was interrupted by agent restart.',
                'result': {'type': 'ping'},
            },
            content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )

        self.assertEqual(response.status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_FAILED)
        self.assertEqual(job.error_code, 'JOB_INTERRUPTED')

    def test_duplicate_final_update_result_is_idempotent_after_reconciliation(self):
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_RUNNING,
            payload={'target_version': '0.1.1.0-rc6'},
            result={'update_status': 'awaiting_reconciliation'},
        )
        result_id = str(uuid.uuid4())
        payload = {
            'job_id': str(job.id),
            'status': 'completed',
            'result': {
                'update_status': 'completed',
                'target_version': '0.1.1.0-rc6',
                'installed_version': '0.1.1.0-rc6',
                'health_check_confirmed': True,
            },
        }

        first = self.client.post('/api/agent/jobs/result/', data=payload, content_type='application/json', HTTP_IDEMPOTENCY_KEY=result_id)
        second = self.client.post('/api/agent/jobs/result/', data=payload, content_type='application/json', HTTP_IDEMPOTENCY_KEY=result_id)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.json()['duplicate'])
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)

    def test_failed_job_interrupted_update_can_be_corrected_to_completed(self):
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_FAILED,
            error_code='JOB_INTERRUPTED',
            payload={'target_version': '0.1.1.0-rc6'},
            result={'update_status': 'runner_started'},
        )

        response = self.client.post(
            '/api/agent/jobs/result/',
            data={
                'job_id': str(job.id),
                'status': 'completed',
                'result': {
                    'update_status': 'completed',
                    'target_version': '0.1.1.0-rc6',
                    'installed_version': '0.1.1.0-rc6',
                    'health_check_confirmed': True,
                },
            },
            content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )

        self.assertEqual(response.status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
        self.assertTrue(AuditEvent.objects.filter(endpoint=self.machine, event_type='update.reconciled').exists())

    def test_final_job_ignores_late_running_result(self):
        job = AgentJob.objects.create(endpoint=self.machine, job_type=AgentJob.TYPE_PING, status=AgentJob.STATUS_COMPLETED)

        response = self.client.post(
            '/api/agent/jobs/result/',
            data={'job_id': str(job.id), 'status': 'running', 'result': {'stage': 'late'}},
            content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ignored'])
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)

    def test_mark_job_failed_requires_permission_and_updates_job(self):
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_RUNNING,
            started_at=timezone.now() - timedelta(minutes=20),
        )
        user_model = get_user_model()
        basic_user = user_model.objects.create_user(username='job-basic', password='pass')
        forbidden_client = Client()
        forbidden_client.force_login(basic_user)
        forbidden = forbidden_client.post(reverse('api-endpoint-job-mark-failed', kwargs={'pk': str(self.machine.id), 'job_id': job.id}))
        self.assertIn(forbidden.status_code, (302, 403))
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_RUNNING)

        user = user_model.objects.create_user(username='job-admin', password='pass', is_staff=True)
        portal = Client()
        portal.force_login(user)
        response = portal.post(
            reverse('api-endpoint-job-mark-failed', kwargs={'pk': str(self.machine.id), 'job_id': job.id}),
            {'reason': 'Sem atualizacao ha muito tempo.'},
        )

        self.assertEqual(response.status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_FAILED)
        self.assertEqual(job.error_code, 'JOB_MANUALLY_MARKED_FAILED')

    def test_rollback_failed_is_critical(self):
        response = self.client.post(
            '/api/agent/status/',
            data={
                'machine_id': 'machine-001',
                'agent': {'installed_version': '0.1.0.8', 'service_status': 'Running'},
                'updater': {
                    'current_stage': 'rollback_failed',
                    'status': 'rollback_failed',
                    'rollback_status': 'rollback_failed',
                    'rollback_error_code': 'ROLLBACK_FAILED',
                    'rollback_error_message': 'restore failed',
                },
            },
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        status = AgentOperationalStatus.objects.get(endpoint=self.machine)
        self.assertEqual(status.health_indicator, AgentOperationalStatus.HEALTH_CRITICAL)

    def test_endpoint_detail_diagnostic_rbac(self):
        AgentOperationalStatus.objects.create(
            endpoint=self.machine,
            installed_version='0.1.0.8',
            available_version='0.1.0.8',
            last_error_code='RESULT_SEND_FAILED',
            last_error_message='backend unavailable',
        )
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech', password='pass', is_staff=True)
        portal = Client()
        portal.force_login(user)
        response = portal.get(reverse('api-endpoint-detail', kwargs={'pk': str(self.machine.id)}))

        self.assertEqual(response.status_code, 200)
        diagnostic = response.json()['agent_diagnostic']
        self.assertTrue(diagnostic['visible'])
        self.assertEqual(diagnostic['last_error']['code'], 'RESULT_SEND_FAILED')

# Create your tests here.


@override_settings(NIGHTOWL_PUBLIC_URL='https://nightowl.test')
class AgentDeploymentTokenTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username='deployer', password='pass', is_staff=True)
        self.client.login(username='deployer', password='pass')
        AgentReleaseSigningKey.objects.create(
            key_id='nightowl-release-2026-02',
            algorithm='RSA-PSS-SHA256',
            status=AgentReleaseSigningKey.STATUS_ACTIVE,
            public_key_xml='<RSAKeyValue><Modulus>AA==</Modulus><Exponent>AQAB</Exponent></RSAKeyValue>',
        )
        self.release = AgentRelease.objects.create(
            version='0.1.1.0-rc18',
            channel=AgentRelease.CHANNEL_DEVELOPMENT,
            status=AgentRelease.STATUS_PAUSED,
            package_url='https://nightowl.test/downloads/nightowl-agent/releases/0.1.1.0-rc18/NightOwl.Agent.Windows.zip',
            checksum_url='https://nightowl.test/downloads/nightowl-agent/releases/0.1.1.0-rc18/checksums.json',
            sha256='a' * 64,
            size=1234,
            manifest_url='https://nightowl.test/downloads/nightowl-agent/releases/0.1.1.0-rc18/release-manifest.json',
            manifest_sha256='b' * 64,
            signature_url='https://nightowl.test/downloads/nightowl-agent/releases/0.1.1.0-rc18/release-manifest.sig',
            signature_sha256='c' * 64,
            signature_key_id='nightowl-release-2026-02',
            signature_valid=True,
            legacy_unsigned=False,
            rollout_percentage=0,
            rollout_paused=True,
        )
        self.trust_bundle = AgentReleaseTrustBundle.objects.create(
            bundle_version=1,
            status=AgentReleaseTrustBundle.STATUS_PUBLISHED,
            schema_version=1,
            root_key_id='nightowl-trust-root-lab-2026-01',
            bundle_url='https://nightowl.test/downloads/nightowl-agent/trust/release-public-keys.json',
            signature_url='https://nightowl.test/downloads/nightowl-agent/trust/release-public-keys.sig',
            metadata_url='https://nightowl.test/downloads/nightowl-agent/trust/release-public-keys.meta.json',
            bundle_sha256='d' * 64,
            signature_sha256='e' * 64,
            generated_at=timezone.now(),
            published_at=timezone.now(),
            valid_from=timezone.now(),
            valid_until=timezone.now() + timedelta(days=30),
            active_key_ids=['nightowl-release-2026-02'],
            revoked_key_ids=[],
        )

    def create_deployment(self, release=None, **extra):
        release = release or self.release
        data = {
            'platform': 'windows',
            'channel': release.channel,
            'release_id': str(release.id),
            'ttl_minutes': '30',
        }
        data.update(extra)
        response = self.client.post(reverse('api-deployment-create'), data)
        self.assertEqual(response.status_code, 201, response.content)
        payload = response.json()['deployment']
        deployment = AgentDeploymentToken.objects.get(pk=payload['id'])
        command = payload['command']
        token = command.split("$env:NIGHTOWL_DEPLOYMENT_TOKEN='", 1)[1].split("'", 1)[0]
        return deployment, token, payload

    def create_enrolled_deployment(self, machine_id='machine-complete-001', hostname='CS-COMPLETE-001'):
        deployment, token, _ = self.create_deployment()
        enroll = Client().post(
            reverse('agent-enroll'),
            data=json.dumps({
                'enrollment_token': token,
                'machine_id': machine_id,
                'hostname': hostname,
                'domain': 'CONTROL',
                'os_name': 'Windows 11',
                'agent_version': self.release.version,
                'agent_mode': 'service',
                'install_path': r'C:\ProgramData\NightOwl\AgentDotNet',
                'task_name': 'NightOwlAgentDotNet',
            }),
            content_type='application/json',
        )
        self.assertEqual(enroll.status_code, 200, enroll.content)
        endpoint = AgentMachine.objects.get(machine_id=machine_id)
        return deployment, endpoint, enroll.json()['agent_token']

    def test_deployment_created_with_hashed_single_use_token(self):
        deployment, token, payload = self.create_deployment()

        self.assertTrue(token.startswith('deploy_'))
        self.assertEqual(deployment.token_hash, hash_enrollment_token(token))
        self.assertNotIn(token, deployment.token_hash)
        self.assertEqual(deployment.release_id, self.release.id)
        self.assertEqual(deployment.status, AgentDeploymentToken.STATUS_WAITING)
        self.assertTrue(payload['token_single_use'])
        self.assertNotIn('agent_token', payload['command'].lower())
        audit = AuditEvent.objects.get(event_type='agent.deployment.created')
        self.assertNotIn(token, json.dumps(audit.metadata))

    def test_manual_deployment_has_fixed_thirty_minute_lifetime(self):
        deployment, _, _ = self.create_deployment(ttl_minutes='240')
        self.assertLessEqual(deployment.expires_at - deployment.created_at, timedelta(minutes=30, seconds=2))
        self.assertGreaterEqual(deployment.expires_at - deployment.created_at, timedelta(minutes=29, seconds=58))

    def test_deployment_history_is_authorized_and_never_returns_command_or_token(self):
        deployment, token, _ = self.create_deployment()
        response = self.client.get(reverse('api-deployment-history'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store, no-cache, must-revalidate, max-age=0')
        serialized = json.dumps(response.json())
        self.assertNotIn(token, serialized)
        self.assertNotIn('command', response.json()['deployments'][0])
        self.assertNotIn(deployment.prefix, serialized)

        user_model = get_user_model()
        ordinary_user = user_model.objects.create_user(username='viewer', password='pass')
        self.client.force_login(ordinary_user)
        self.assertIn(self.client.get(reverse('api-deployment-history')).status_code, {302, 403})
        self.assertIn(self.client.get(reverse('api-deployment-status', kwargs={'pk': deployment.pk})).status_code, {302, 403})

    def test_deployment_status_requires_matching_heartbeat_after_enrollment(self):
        deployment, endpoint, _ = self.create_enrolled_deployment()
        deployment.refresh_from_db()
        enrollment_at = deployment.used_at
        deployment.mark_completed(endpoint)
        self.assertEqual(deployment.used_at, enrollment_at)

        status_url = reverse('api-deployment-status', kwargs={'pk': deployment.pk})
        pending = self.client.get(status_url)
        self.assertEqual(pending.status_code, 200)
        self.assertEqual(pending.json()['deployment']['ui_status'], 'confirmation_pending')
        self.assertFalse(pending.json()['deployment']['heartbeat_confirmed'])

        received = timezone.now()
        InventorySnapshot.objects.create(
            machine=endpoint,
            collected_at=received,
            received_at=received,
            hostname=endpoint.hostname,
            domain=endpoint.domain,
            raw_payload={
                'snapshot_source': 'heartbeat',
                'machine_id': endpoint.machine_id,
                'agent_version': deployment.release.version,
                'agent': {'service_status': 'Running'},
            },
        )
        endpoint.last_seen_at = received
        endpoint.save(update_fields=['last_seen_at'])
        confirmed = self.client.get(status_url).json()['deployment']
        self.assertEqual(confirmed['ui_status'], 'confirmed')
        self.assertTrue(confirmed['heartbeat_confirmed'])
        self.assertEqual(confirmed['endpoint']['machine_id'], endpoint.machine_id)
        self.assertEqual(confirmed['endpoint']['service_status'], 'Running')
        self.assertEqual(confirmed['endpoint']['agent_version'], deployment.release.version)
        self.assertNotIn('command', confirmed)

    def test_deployment_status_ignores_heartbeat_before_install_checkpoint(self):
        deployment, endpoint, _ = self.create_enrolled_deployment('boot02-old-heartbeat', 'BOOT02-OLD')
        now = timezone.now()
        deployment.used_at = now - timedelta(minutes=2)
        deployment.installing_at = now - timedelta(minutes=1)
        deployment.status = AgentDeploymentToken.STATUS_COMPLETED
        deployment.save(update_fields=['used_at', 'installing_at', 'status'])
        old = now - timedelta(seconds=90)
        InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname, collected_at=old, received_at=old,
            raw_payload={'snapshot_source':'heartbeat', 'machine_id':endpoint.machine_id,
                         'agent_version':deployment.release.version})
        result = self.client.get(reverse('api-deployment-status', kwargs={'pk': deployment.pk})).json()['deployment']
        self.assertEqual(result['ui_status'], 'confirmation_pending')
        self.assertFalse(result['heartbeat_confirmed'])

    def test_deployment_status_rejects_mismatched_heartbeat_and_sanitizes_failure(self):
        deployment, endpoint, _ = self.create_enrolled_deployment('machine-status-safe', 'CS-STATUS-SAFE')
        deployment.mark_completed(endpoint)
        now = timezone.now()
        InventorySnapshot.objects.create(
            machine=endpoint, collected_at=now, received_at=now, hostname=endpoint.hostname,
            domain=endpoint.domain, raw_payload={
                'snapshot_source': 'heartbeat', 'machine_id': 'different-machine',
                'agent_version': deployment.release.version,
            },
        )
        status_url = reverse('api-deployment-status', kwargs={'pk': deployment.pk})
        self.assertEqual(self.client.get(status_url).json()['deployment']['ui_status'], 'confirmation_pending')

        failed_deployment, failed_endpoint, agent_token = self.create_enrolled_deployment('machine-failure-safe', 'CS-FAILURE-SAFE')
        failure_response = Client(HTTP_AUTHORIZATION=f'Bearer {agent_token}').post(
            reverse('agent-deployment-complete'),
            data=json.dumps({
                'deployment_id': str(failed_deployment.pk), 'status': 'failed',
                'machine_id': failed_endpoint.machine_id, 'error_code': 'DEPLOY_SECRET_91827',
                'error_message': 'deploy_SECRET_SHOULD_NOT_PERSIST',
            }),
            content_type='application/json',
        )
        self.assertEqual(failure_response.status_code, 200)
        failed_deployment.refresh_from_db()
        self.assertEqual(failed_deployment.failure_code, 'BOOTSTRAP_FAILED')
        self.assertNotIn('deploy_SECRET_SHOULD_NOT_PERSIST', failed_deployment.failure_message)
        history_payload = self.client.get(reverse('api-deployment-history')).content.decode()
        self.assertNotIn('deploy_SECRET_SHOULD_NOT_PERSIST', history_payload)
        self.assertNotIn('DEPLOY_SECRET_91827', history_payload)

    def test_invalid_or_revoked_release_and_expired_trust_bundle_block_token_creation(self):
        AgentRelease.objects.filter(pk=self.release.pk).update(signature_valid=False)
        invalid = self.client.post(reverse('api-deployment-create'), {
            'platform': 'windows', 'channel': 'development', 'release_id': str(self.release.pk),
        })
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(AgentDeploymentToken.objects.count(), 0)

        AgentRelease.objects.filter(pk=self.release.pk).update(signature_valid=True)
        AgentReleaseTrustBundle.objects.filter(pk=self.trust_bundle.pk).update(valid_until=timezone.now() - timedelta(seconds=1))
        unavailable = self.client.post(reverse('api-deployment-create'), {
            'platform': 'windows', 'channel': 'development', 'release_id': str(self.release.pk),
        })
        self.assertEqual(unavailable.status_code, 409)
        self.assertEqual(unavailable.json()['error'], 'trust_bundle_unavailable')
        self.assertEqual(AgentDeploymentToken.objects.count(), 0)

    @override_settings(NIGHTOWL_PUBLIC_URL='https://nightowl.test')
    def test_generated_deployment_command_runs_without_parent_shell_expansion(self):
        _, token, payload = self.create_deployment()
        command = payload['command']

        self.assertFalse(command.lower().startswith('powershell '))
        self.assertFalse(command.lower().startswith('powershell.exe '))
        self.assertIn('https://nightowl.test', command)
        self.assertNotIn('AgentToken', command)

        powershell = shutil.which('powershell.exe') or shutil.which('pwsh')
        if powershell is None:
            self.skipTest('PowerShell nao disponivel para validar comando gerado.')

        harness = f"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'Continue'
$capturedHeader = ''
$capturedUri = ''
function Invoke-WebRequest {{
    param(
        [switch]$UseBasicParsing,
        [hashtable]$Headers,
        [string]$Uri
    )
    $script:capturedHeader = [string]$Headers['X-NightOwl-Deployment-Token']
    $script:capturedUri = $Uri
    if ($ProgressPreference -ne 'SilentlyContinue') {{ throw 'progresso nao foi suprimido' }}
    if ([string]::IsNullOrWhiteSpace($script:capturedHeader)) {{ throw 'deployment header vazio' }}
    if (-not $script:capturedUri.StartsWith('https://')) {{ throw 'bootstrap url insegura' }}
    [pscustomobject]@{{ Content = 'if ([string]::IsNullOrWhiteSpace($env:NIGHTOWL_DEPLOYMENT_TOKEN)) {{ throw ''token ausente no bootstrap'' }}' }}
}}
{command}
if (Test-Path Env:\\NIGHTOWL_DEPLOYMENT_TOKEN) {{ throw 'deployment token nao foi removido' }}
if ($ProgressPreference -ne 'Continue') {{ throw 'preferencia de progresso nao foi restaurada' }}
if ($capturedHeader -ne '{token}') {{ throw 'deployment header divergente' }}
if (-not $capturedUri.StartsWith('https://nightowl.test')) {{ throw 'bootstrap url divergente' }}
Write-Output 'DEPLOYMENT_COMMAND_OK'
"""
        completed = subprocess.run(
            [powershell, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', harness],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        self.assertIn('DEPLOYMENT_COMMAND_OK', completed.stdout)

    @override_settings(NIGHTOWL_PUBLIC_URL='https://nightowl.test')
    def test_generated_command_network_failure_is_short_and_keeps_host_alive(self):
        _, token, payload = self.create_deployment()
        powershells = list(dict.fromkeys(filter(None, (shutil.which('powershell.exe'), shutil.which('pwsh')))))
        if not powershells:
            self.skipTest('PowerShell indisponivel')
        harness = f"""
$ProgressPreference='Continue'
function Invoke-WebRequest {{ throw 'synthetic-secret-network-detail' }}
{payload['command']}
if ($global:NightOwlDeploymentBootstrapExitCode -ne 1) {{ throw 'codigo de falha ausente' }}
if (Test-Path Env:\\NIGHTOWL_DEPLOYMENT_TOKEN) {{ throw 'token nao foi removido' }}
if ($ProgressPreference -ne 'Continue') {{ throw 'progresso nao restaurado' }}
Write-Output 'HOST_ALIVE'
"""
        for powershell in powershells:
            with self.subTest(shell=Path(powershell).name):
                environment = os.environ.copy()
                environment.pop('TEMP', None)
                result = subprocess.run([powershell, '-NoProfile', '-NonInteractive', '-Command', harness],
                                        capture_output=True, text=True, timeout=30, env=environment)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('HOST_ALIVE', result.stdout)
                self.assertIn('Log, se existente:', result.stdout)
                self.assertNotIn('synthetic-secret-network-detail', result.stderr + result.stdout)
                self.assertNotIn(token, result.stderr + result.stdout)

    def test_generated_deployment_command_failure_keeps_host_alive(self):
        _, token, payload = self.create_deployment()
        command = payload['command']

        powershell = shutil.which('powershell.exe') or shutil.which('pwsh')
        if powershell is None:
            self.skipTest('PowerShell nao disponivel para validar comando gerado.')

        with tempfile.TemporaryDirectory() as temp_dir:
            safe_temp = temp_dir.replace("'", "''")
            harness = f"""
$ErrorActionPreference = 'Stop'
$env:TEMP = '{safe_temp}'
$capturedHeader = ''
function Invoke-WebRequest {{
    param([switch]$UseBasicParsing, [hashtable]$Headers, [string]$Uri)
    $script:capturedHeader = [string]$Headers['X-NightOwl-Deployment-Token']
    [pscustomobject]@{{ Content = @'
$Stage = 'install'
$TempRoot = Join-Path $env:TEMP 'NightOwlDeployment'
$BootstrapLogPath = Join-Path $TempRoot 'bootstrap.log'
function Write-NightOwlResult([string]$Status, [hashtable]$Fields) {{ Write-Host ('NightOwl installation ' + $Status) }}
function Write-NightOwlBootstrapLog([string]$Status, [hashtable]$Fields) {{
    New-Item -ItemType Directory -Force -Path $TempRoot | Out-Null
    [pscustomobject]@{{ status=$Status; stage=$Stage; error_code=$Fields.error_code; error_message=$Fields.error_message }} | ConvertTo-Json -Compress | Add-Content -Path $BootstrapLogPath -Encoding UTF8
}}
try {{
    throw 'BOOTSTRAP_SIMULATED_FAILURE'
}} catch {{
    Write-NightOwlResult 'failed' @{{ stage=$Stage; error_code='BOOTSTRAP_SIMULATED_FAILURE'; error_message=$_.Exception.Message }}
    Write-NightOwlBootstrapLog 'failed' @{{ error_code='BOOTSTRAP_SIMULATED_FAILURE'; error_message=$_.Exception.Message }}
    $global:NightOwlDeploymentBootstrapExitCode = 1
}} finally {{
    Remove-Item Env:\\NIGHTOWL_DEPLOYMENT_TOKEN -ErrorAction SilentlyContinue
}}
'@ }}
}}
{command}
Write-Output 'HOST_STILL_ALIVE'
if (Test-Path Env:\\NIGHTOWL_DEPLOYMENT_TOKEN) {{ throw 'deployment token nao foi removido' }}
if ($capturedHeader -ne '{token}') {{ throw 'deployment header divergente' }}
if ($global:NightOwlDeploymentBootstrapExitCode -ne 1) {{ throw 'exit code simulado divergente' }}
$log = Join-Path $env:TEMP 'NightOwlDeployment\\bootstrap.log'
if (-not (Test-Path $log)) {{ throw 'bootstrap.log ausente' }}
$logText = Get-Content -Raw -Path $log
if ($logText -match 'deploy_') {{ throw 'deployment token vazou no log' }}
Write-Output 'DEPLOYMENT_COMMAND_FAILURE_OK'
"""
            completed = subprocess.run(
                [powershell, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', harness],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        self.assertIn('HOST_STILL_ALIVE', completed.stdout)
        self.assertIn('DEPLOYMENT_COMMAND_FAILURE_OK', completed.stdout)

    @skipUnless(os.name == 'nt', 'Windows bootstrap requires Windows; covered by Windows CI')
    def test_bootstrap_failure_does_not_exit_host_and_writes_log(self):
        powershell = shutil.which('powershell.exe') or shutil.which('pwsh')
        if powershell is None:
            self.skipTest('PowerShell nao disponivel para validar bootstrap.')

        bootstrap_path = settings.BASE_DIR / 'agents' / 'bootstrap' / 'nightowl_deployment_bootstrap.ps1'
        bootstrap = bootstrap_path.read_text(encoding='utf-8')
        self.assertNotIn('exit 0', bootstrap)
        self.assertNotIn('exit 1', bootstrap)

        with tempfile.TemporaryDirectory() as temp_dir:
            safe_temp = temp_dir.replace("'", "''")
            safe_script = str(bootstrap_path).replace("'", "''")
            harness = f"""
$ErrorActionPreference = 'Stop'
$env:TEMP = '{safe_temp}'
Remove-Item Env:\\NIGHTOWL_DEPLOYMENT_TOKEN -ErrorAction SilentlyContinue
$script = (Get-Content -Raw -Path '{safe_script}').Replace('__NIGHTOWL_DEPLOYMENT_METADATA_URL__', 'https://nightowl.test/deployments/metadata/')
$script = $script.Replace("    Assert-Administrator", "    throw 'BOOTSTRAP_ADMIN_REQUIRED'")
Invoke-Expression $script
Write-Output 'HOST_STILL_ALIVE'
if (Test-Path Env:\\NIGHTOWL_DEPLOYMENT_TOKEN) {{ throw 'deployment token nao foi removido' }}
if ($global:NightOwlDeploymentBootstrapExitCode -ne 1) {{ throw 'bootstrap exit code divergente' }}
$log = Join-Path $env:TEMP 'NightOwlDeployment\\bootstrap.log'
if (-not (Test-Path $log)) {{ throw 'bootstrap.log ausente' }}
$logText = Get-Content -Raw -Path $log
if ($logText -notmatch 'BOOTSTRAP_ADMIN_REQUIRED') {{ throw 'erro esperado ausente do log' }}
if ($logText -match 'deploy_') {{ throw 'deployment token vazou no log' }}
Write-Output 'BOOTSTRAP_FAILURE_OK'
"""
            completed = subprocess.run(
                [powershell, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', harness],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        self.assertIn('HOST_STILL_ALIVE', completed.stdout)
        self.assertIn('BOOTSTRAP_FAILURE_OK', completed.stdout)

    @skipUnless(os.name == 'nt', 'Windows bootstrap requires Windows; covered by Windows CI')
    def test_bootstrap_accepts_metadata_without_optional_git_commit(self):
        powershell = shutil.which('powershell.exe') or shutil.which('pwsh')
        if powershell is None:
            self.skipTest('PowerShell nao disponivel para validar bootstrap.')

        bootstrap_path = settings.BASE_DIR / 'agents' / 'bootstrap' / 'nightowl_deployment_bootstrap.ps1'
        with tempfile.TemporaryDirectory() as temp_dir:
            safe_temp = temp_dir.replace("'", "''")
            safe_script = str(bootstrap_path).replace("'", "''")
            harness = f"""
$ErrorActionPreference = 'Stop'
$env:TEMP = '{safe_temp}'
$env:NIGHTOWL_DEPLOYMENT_TOKEN = 'deploy_optional_metadata_test'
$script = (Get-Content -Raw -Path '{safe_script}').Replace('__NIGHTOWL_DEPLOYMENT_METADATA_URL__', 'https://nightowl.test/deployments/metadata/')
$script = $script.Replace("    Assert-Administrator`r`n", "    # Assert-Administrator bypassed by regression test`r`n")
$script = $script.Replace("    Assert-Administrator`n", "    # Assert-Administrator bypassed by regression test`n")
$script = $script.Replace('& powershell.exe @installArgs *> $null', '$global:CapturedInstallArgs = $installArgs; $global:CapturedInstallerEnrollmentToken = $env:NIGHTOWL_INSTALLER_ENROLLMENT_TOKEN; $global:InstallerInvoked = $true; $global:LASTEXITCODE = 0')
$override = @'
function Invoke-JsonGet([string]$Url, [string]$DeploymentToken) {{
    return [pscustomobject]@{{
        deployment_id = 'deployment-test-id'
        server_url = 'https://nightowl.test'
        completion_url = 'https://nightowl.test/api/agent/deployments/complete/'
        release = [pscustomobject]@{{
            id = 'release-test-id'
            version = '0.1.1.0-rc19'
            channel = 'development'
            sha256 = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
            installer_url = 'https://nightowl.test/releases/0.1.1.0-rc19/Install-NightOwlAgentDotNet.ps1'
            package_url = 'https://nightowl.test/releases/0.1.1.0-rc19/NightOwl.Agent.Windows.zip'
        }}
        trusted_public_keys = [pscustomobject]@{{
            url = 'https://nightowl.test/trust/release-public-keys.json'
            sha256 = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        }}
    }}
}}
function Invoke-JsonPost([string]$Url, [hashtable]$Headers, [hashtable]$Body) {{
    throw 'simulated completion callback failure'
}}
function Invoke-WebRequest {{
    param([string]$Uri, [string]$OutFile, [switch]$UseBasicParsing)
    if (-not [string]::IsNullOrWhiteSpace($OutFile)) {{
        Set-Content -Path $OutFile -Value 'test-content'
    }}
    return [pscustomobject]@{{ Content = 'ok' }}
}}
function Get-Sha256([string]$Path) {{ return 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' }}
'@
$marker = "try {{" + "`r`n    `$Stage = `"preflight`""
$idx = $script.IndexOf($marker)
if ($idx -lt 0) {{
    $marker = "try {{" + "`n    `$Stage = `"preflight`""
    $idx = $script.IndexOf($marker)
}}
if ($idx -lt 0) {{ throw 'main try marker nao encontrado' }}
$script = $script.Substring(0, $idx) + $override + "`r`n" + $script.Substring($idx)
Invoke-Expression $script
if (-not $global:InstallerInvoked) {{ throw 'installer nao foi chamado' }}
if ($global:CapturedInstallArgs -contains '-EnrollmentToken') {{ throw 'EnrollmentToken nao deve ser enviado por argumento' }}
if ($global:CapturedInstallerEnrollmentToken -ne 'deploy_optional_metadata_test') {{ throw 'EnrollmentToken nao chegou por ambiente ao installer' }}
if ($global:CapturedInstallArgs -contains '-ExpectedGitCommit') {{ throw 'ExpectedGitCommit nao deveria ser enviado' }}
foreach ($required in @('-ExpectedVersion','0.1.1.0-rc19','-ExpectedChannel','development','-ExpectedPackageSha256','aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','-ExpectedReleaseId','release-test-id')) {{
    if (-not ($global:CapturedInstallArgs -contains $required)) {{ throw "argumento esperado ausente: $required" }}
}}
if ($global:NightOwlDeploymentBootstrapExitCode -ne 2) {{ throw 'bootstrap deveria sinalizar confirmacao pendente' }}
if (Test-Path Env:\\NIGHTOWL_DEPLOYMENT_TOKEN) {{ throw 'deployment token nao foi removido' }}
if (Test-Path Env:\\NIGHTOWL_INSTALLER_ENROLLMENT_TOKEN) {{ throw 'installer enrollment token nao foi removido' }}
Write-Output 'OPTIONAL_GIT_COMMIT_OK'
"""
            completed = subprocess.run(
                [powershell, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', harness],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        self.assertIn('OPTIONAL_GIT_COMMIT_OK', completed.stdout)
        self.assertNotIn('NightOwl installation pending', completed.stdout)

    @skipUnless(os.name == 'nt', 'Windows bootstrap requires Windows; covered by Windows CI')
    def test_bootstrap_still_fails_when_required_metadata_is_missing(self):
        powershell = shutil.which('powershell.exe') or shutil.which('pwsh')
        if powershell is None:
            self.skipTest('PowerShell nao disponivel para validar bootstrap.')

        bootstrap_path = settings.BASE_DIR / 'agents' / 'bootstrap' / 'nightowl_deployment_bootstrap.ps1'
        with tempfile.TemporaryDirectory() as temp_dir:
            safe_temp = temp_dir.replace("'", "''")
            safe_script = str(bootstrap_path).replace("'", "''")
            harness = f"""
$ErrorActionPreference = 'Stop'
$env:TEMP = '{safe_temp}'
$env:NIGHTOWL_DEPLOYMENT_TOKEN = 'deploy_required_metadata_test'
$script = (Get-Content -Raw -Path '{safe_script}').Replace('__NIGHTOWL_DEPLOYMENT_METADATA_URL__', 'https://nightowl.test/deployments/metadata/')
$script = $script.Replace("    Assert-Administrator`r`n", "    # Assert-Administrator bypassed by regression test`r`n")
$script = $script.Replace("    Assert-Administrator`n", "    # Assert-Administrator bypassed by regression test`n")
$override = @'
function Invoke-JsonGet([string]$Url, [string]$DeploymentToken) {{
    return [pscustomobject]@{{
        server_url = 'https://nightowl.test'
        release = [pscustomobject]@{{
            id = 'release-test-id'
            version = '0.1.1.0-rc19'
            channel = 'development'
            installer_url = 'https://nightowl.test/releases/0.1.1.0-rc19/Install-NightOwlAgentDotNet.ps1'
            package_url = 'https://nightowl.test/releases/0.1.1.0-rc19/NightOwl.Agent.Windows.zip'
        }}
        trusted_public_keys = [pscustomobject]@{{
            url = 'https://nightowl.test/trust/release-public-keys.json'
            sha256 = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        }}
    }}
}}
function Invoke-WebRequest {{
    param([string]$Uri, [string]$OutFile, [switch]$UseBasicParsing)
    if (-not [string]::IsNullOrWhiteSpace($OutFile)) {{
        Set-Content -Path $OutFile -Value 'test-content'
    }}
    return [pscustomobject]@{{ Content = 'ok' }}
}}
function Get-Sha256([string]$Path) {{ return 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' }}
'@
$marker = "try {{" + "`r`n    `$Stage = `"preflight`""
$idx = $script.IndexOf($marker)
if ($idx -lt 0) {{
    $marker = "try {{" + "`n    `$Stage = `"preflight`""
    $idx = $script.IndexOf($marker)
}}
if ($idx -lt 0) {{ throw 'main try marker nao encontrado' }}
$script = $script.Substring(0, $idx) + $override + "`r`n" + $script.Substring($idx)
Invoke-Expression $script
if ($global:NightOwlDeploymentBootstrapExitCode -ne 1) {{ throw 'bootstrap deveria falhar' }}
$log = Join-Path $env:TEMP 'NightOwlDeployment\\bootstrap.log'
if (-not (Test-Path $log)) {{ throw 'bootstrap.log ausente' }}
$logText = Get-Content -Raw -Path $log
        if ($logText -notmatch 'BOOTSTRAP_INSTALL_METADATA_INCOMPLETE') {{ throw 'codigo seguro de metadata incompleta ausente' }}
Write-Output 'REQUIRED_METADATA_MISSING_FAILED_OK'
"""
            completed = subprocess.run(
                [powershell, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', harness],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        self.assertIn('REQUIRED_METADATA_MISSING_FAILED_OK', completed.stdout)

    def test_endpoint_list_renders_add_device_controls(self):
        response = self.client.get(reverse('endpoint-list'))

        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')
        self.assertIn('Adicionar dispositivo', content)
        self.assertIn('data-deployment-release', content)
        self.assertIn('Copiar comando', content)
        self.assertIn('INSTALA&Ccedil;&Atilde;O MANUAL', content)
        self.assertIn('data-history-url', content)
        self.assertIn('Stable (recomendado)', content)

    def test_agent_install_page_has_manual_deployment_flow_for_authorized_operator(self):
        response = self.client.get(reverse('agent-install'))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')
        self.assertIn('data-manual-install="ad"', content)
        self.assertIn('data-manual-install="external"', content)
        self.assertIn('manual_install_forms.js', content)
        self.assertNotIn('id="generated-install-command"', content)

    def test_bootstrap_logs_only_sanitized_failure_diagnostics(self):
        script = (settings.BASE_DIR / 'agents' / 'bootstrap' / 'nightowl_deployment_bootstrap.ps1').read_text(encoding='utf-8')
        self.assertIn('$rawMessage = [string]$_.Exception.Message', script)
        self.assertIn('$safeMessages = @{', script)
        self.assertIn('$message = if ($safeMessages.ContainsKey($errorCode))', script)
        self.assertNotIn('Write-NightOwlBootstrapLog "failed" @{ error_message = $rawMessage', script)

    def test_development_requires_explicit_release(self):
        response = self.client.post(reverse('api-deployment-create'), {'platform': 'windows', 'channel': 'development'})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(AgentDeploymentToken.objects.count(), 0)

    def test_manual_batch_issues_distinct_bounded_deployments(self):
        from .models import AgentDeploymentBatch
        response = self.client.post(reverse('api-deployment-create'), {'install_kind': 'ad', 'name': 'Lote',
            'allowed_domain': 'control.local', 'expires_hours': '2', 'max_uses': '2',
            'channel': 'development', 'release_id': str(self.release.pk)})
        self.assertEqual(response.status_code, 201, response.content)
        batch_data = response.json()['batch']
        self.assertNotIn('command', batch_data)
        self.assertNotIn('token', json.dumps(batch_data))
        issue_url = batch_data['issue_url']
        first_id = str(uuid.uuid4())
        self.assertIn(Client().post(issue_url, {'request_id': first_id}).status_code, (302, 403))
        other_user = get_user_model().objects.create_user('other-operator', password='synthetic', is_staff=True)
        other_client = Client()
        other_client.force_login(other_user)
        self.assertEqual(other_client.post(issue_url, {'request_id': first_id}).status_code, 404)
        one = self.client.post(issue_url, {'request_id': first_id})
        self.assertEqual(one.status_code, 201, one.content)
        self.assertEqual(self.client.post(issue_url, {'request_id': first_id}).status_code, 409)
        two = self.client.post(issue_url, {'request_id': str(uuid.uuid4())})
        self.assertEqual(two.status_code, 201, two.content)
        token = one.json()['deployment']['command'].split("$env:NIGHTOWL_DEPLOYMENT_TOKEN='", 1)[1].split("'", 1)[0]
        self.assertNotEqual(one.json()['deployment']['id'], two.json()['deployment']['id'])
        self.assertEqual(self.client.post(issue_url, {'request_id': str(uuid.uuid4())}).status_code, 409)
        batch = AgentDeploymentBatch.objects.get()
        self.assertEqual(batch.used_count, 2)
        self.assertEqual(AgentDeploymentToken.objects.filter(metadata__batch_id=str(batch.id)).count(), 2)
        payload = {'enrollment_token': token, 'machine_id': 'batch-pc-1', 'hostname': 'PC-1',
                   'domain': 'control.local', 'agent_version': self.release.version}
        def enroll(data):
            return Client().post(reverse('agent-enroll'), data=json.dumps(data), content_type='application/json')
        self.assertEqual(enroll({**payload, 'domain': 'other.local'}).status_code, 403)
        self.assertEqual(enroll({**payload, 'agent_version': 'wrong'}).status_code, 403)
        self.assertEqual(enroll(payload).status_code, 200)
        self.assertEqual(enroll(payload).status_code, 403)
        self.assertNotIn(token, json.dumps(list(AuditEvent.objects.values_list('metadata', flat=True))))
        batch.max_uses = 3
        batch.expires_at = timezone.now() - timedelta(seconds=1)
        batch.save(update_fields=['max_uses', 'expires_at'])
        self.assertEqual(self.client.post(issue_url, {'request_id': str(uuid.uuid4())}).status_code, 409)
        batch.expires_at = timezone.now() + timedelta(minutes=10)
        batch.save(update_fields=['expires_at'])
        self.assertEqual(self.client.post(batch_data['revoke_url']).status_code, 200)
        self.assertEqual(self.client.post(issue_url, {'request_id': str(uuid.uuid4())}).status_code, 409)

    def test_manual_batch_issuance_rolls_back_on_audit_failure(self):
        from .models import AgentDeploymentBatch
        batch = AgentDeploymentBatch.objects.create(name='Lote', release=self.release, created_by=self.user,
            allowed_domain='control.local', expires_at=timezone.now()+timedelta(minutes=10), max_uses=1)
        with mock.patch('dashboard.views.create_audit_event', side_effect=RuntimeError('synthetic')):
            with self.assertRaises(RuntimeError):
                self.client.post(reverse('api-deployment-batch-issue', kwargs={'pk': batch.pk}), {'request_id': str(uuid.uuid4())})
        batch.refresh_from_db()
        self.assertEqual(batch.used_count, 0)
        self.assertFalse(AgentDeploymentToken.objects.filter(metadata__batch_id=str(batch.pk)).exists())

    def test_external_deployment_requires_its_manual_token_and_release(self):
        from .models import AgentManualValidationToken
        response = self.client.post(reverse('api-deployment-create'), {'install_kind': 'external', 'name': 'Notebook',
            'expires_minutes': '30', 'channel': 'development', 'release_id': str(self.release.pk)})
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        token = body['deployment']['command'].split("$env:NIGHTOWL_DEPLOYMENT_TOKEN='", 1)[1].split("'", 1)[0]
        manual = body['manual_token']
        _, other = AgentManualValidationToken.create_with_token(name='Other', expires_at=timezone.now()+timedelta(minutes=30))
        payload = {'enrollment_token': token, 'machine_id': 'external-test-001', 'hostname': 'EXT001',
                   'domain': '', 'agent_version': self.release.version}
        client = Client()
        def enroll(data):
            return client.post(reverse('agent-enroll'), data=json.dumps(data), content_type='application/json')
        self.assertEqual(enroll({k: v for k, v in {**payload, 'manual_validation_token': manual}.items() if k != 'enrollment_token'}).status_code, 403)
        self.assertEqual(enroll(payload).status_code, 403)
        self.assertEqual(enroll({**payload, 'manual_validation_token': other}).status_code, 403)
        self.assertEqual(enroll({**payload, 'manual_validation_token': manual, 'agent_version': 'wrong'}).status_code, 403)
        manual_record = AgentManualValidationToken.objects.get(pk=AgentDeploymentToken.objects.get(pk=body['deployment']['id']).metadata['manual_validation_id'])
        manual_record.expires_at = timezone.now() - timedelta(seconds=1)
        manual_record.save(update_fields=['expires_at'])
        self.assertEqual(enroll({**payload, 'manual_validation_token': manual}).status_code, 403)
        manual_record.expires_at = timezone.now() + timedelta(minutes=10)
        manual_record.save(update_fields=['expires_at'])
        self.assertEqual(enroll({**payload, 'manual_validation_token': manual}).status_code, 200)
        self.assertEqual(enroll({**payload, 'manual_validation_token': manual}).status_code, 403)
        # Migração também remove prefixos antigos que armazenavam o token inteiro.
        import importlib
        from types import SimpleNamespace
        from django.apps import apps
        manual_record.prefix = manual
        manual_record.save(update_fields=['prefix'])
        legacy_log = AgentEnrollmentLog.objects.create(status='error', metadata={'manual_validation_token_prefix': manual})
        importlib.import_module('agents.migrations.0046_deployment_batch').redact_manual_prefixes(
            apps, SimpleNamespace(connection=SimpleNamespace(alias='default')))
        manual_record.refresh_from_db()
        legacy_log.refresh_from_db()
        self.assertEqual(manual_record.prefix, manual[:10])
        self.assertEqual(legacy_log.metadata['manual_validation_token_prefix'], manual[:10])
        stored = json.dumps(list(AgentEnrollmentLog.objects.values('message', 'metadata')),
                            default=str) + json.dumps(list(AuditEvent.objects.values('description', 'metadata')), default=str)
        self.assertNotIn(manual, stored)
        self.assertNotIn(token, stored)
        AgentDeploymentToken.objects.get(pk=body['deployment']['id']).delete()
        self.assertFalse(AgentManualValidationToken.objects.filter(pk=manual_record.pk).exists())

    def test_stable_selects_current_eligible_release(self):
        stable = AgentRelease.objects.create(
            version='0.1.2.0',
            channel=AgentRelease.CHANNEL_STABLE,
            status=AgentRelease.STATUS_PUBLISHED,
            package_url='https://nightowl.test/downloads/nightowl-agent/releases/0.1.2.0/NightOwl.Agent.Windows.zip',
            checksum_url='https://nightowl.test/downloads/nightowl-agent/releases/0.1.2.0/checksums.json',
            sha256='1' * 64,
            size=2222,
            manifest_url='https://nightowl.test/downloads/nightowl-agent/releases/0.1.2.0/release-manifest.json',
            manifest_sha256='2' * 64,
            signature_url='https://nightowl.test/downloads/nightowl-agent/releases/0.1.2.0/release-manifest.sig',
            signature_sha256='3' * 64,
            signature_key_id='nightowl-release-2026-02',
            signature_valid=True,
            legacy_unsigned=False,
            rollout_percentage=100,
            rollout_paused=False,
        )

        response = self.client.post(reverse('api-deployment-create'), {'platform': 'windows', 'channel': 'stable'})

        self.assertEqual(response.status_code, 201, response.content)
        deployment = AgentDeploymentToken.objects.get()
        self.assertEqual(deployment.release_id, stable.id)

        # Uma seleção explícita deve prevalecer sobre a versão stable mais nova.
        stable.pk = uuid.uuid4()
        stable.version = '0.1.1.0'
        stable.save(force_insert=True)
        selected = self.client.post(reverse('api-deployment-create'), {
            'platform': 'windows', 'channel': 'stable', 'release_id': str(stable.pk),
        })
        self.assertEqual(selected.status_code, 201, selected.content)
        self.assertEqual(selected.json()['deployment']['release_id'], str(stable.pk))
        rejected = self.client.post(reverse('api-deployment-create'), {
            'platform': 'windows', 'channel': 'stable', 'release_id': str(self.release.pk),
        })
        self.assertEqual(rejected.status_code, 400)

    def test_invalid_expired_and_reused_token_are_rejected(self):
        deployment, token, _ = self.create_deployment()
        metadata_url = reverse('agent-deployment-metadata')

        invalid = Client(HTTP_X_NIGHTOWL_DEPLOYMENT_TOKEN='deploy_invalid')
        self.assertEqual(invalid.get(metadata_url).status_code, 401)

        deployment.expires_at = timezone.now() - timedelta(minutes=1)
        deployment.save(update_fields=['expires_at'])
        expired = Client(HTTP_X_NIGHTOWL_DEPLOYMENT_TOKEN=token)
        self.assertEqual(expired.get(metadata_url).status_code, 403)

        deployment.expires_at = timezone.now() + timedelta(minutes=30)
        deployment.status = AgentDeploymentToken.STATUS_COMPLETED
        deployment.used_at = timezone.now()
        deployment.save(update_fields=['expires_at', 'status', 'used_at'])
        reused = Client(HTTP_X_NIGHTOWL_DEPLOYMENT_TOKEN=token)
        self.assertEqual(reused.get(metadata_url).status_code, 403)

    def test_metadata_pins_release_and_trust_bundle(self):
        deployment, token, _ = self.create_deployment()
        AgentRelease.objects.create(
            version='0.1.1.0-rc19',
            channel=AgentRelease.CHANNEL_DEVELOPMENT,
            status=AgentRelease.STATUS_PAUSED,
            package_url='https://nightowl.test/downloads/nightowl-agent/releases/0.1.1.0-rc19/NightOwl.Agent.Windows.zip',
            checksum_url='https://nightowl.test/downloads/nightowl-agent/releases/0.1.1.0-rc19/checksums.json',
            sha256='4' * 64,
            size=3333,
            manifest_url='https://nightowl.test/downloads/nightowl-agent/releases/0.1.1.0-rc19/release-manifest.json',
            manifest_sha256='5' * 64,
            signature_url='https://nightowl.test/downloads/nightowl-agent/releases/0.1.1.0-rc19/release-manifest.sig',
            signature_sha256='6' * 64,
            signature_key_id='nightowl-release-2026-02',
            signature_valid=True,
            legacy_unsigned=False,
            rollout_percentage=0,
            rollout_paused=True,
        )

        response = Client(HTTP_X_NIGHTOWL_DEPLOYMENT_TOKEN=token).get(reverse('agent-deployment-metadata'))

        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data['release']['version'], '0.1.1.0-rc18')
        self.assertEqual(data['trusted_public_keys']['sha256'], self.trust_bundle.bundle_sha256)
        deployment.refresh_from_db()
        self.assertEqual(deployment.status, AgentDeploymentToken.STATUS_INSTALLING)

    def test_bootstrap_script_requires_token_and_never_mentions_agent_token(self):
        deployment, token, _ = self.create_deployment()

        missing = Client().get(reverse('agent-deployment-bootstrap'))
        self.assertEqual(missing.status_code, 401)
        response = Client(HTTP_X_NIGHTOWL_DEPLOYMENT_TOKEN=token).get(reverse('agent-deployment-bootstrap'))

        self.assertEqual(response.status_code, 200, response.content)
        text = response.content.decode('utf-8')
        self.assertIn('NIGHTOWL_DEPLOYMENT_TOKEN', text)
        self.assertIn(reverse('agent-deployment-metadata'), text)
        self.assertIn('-ExpectedVersion', text)
        self.assertIn('-ExpectedChannel', text)
        self.assertIn('-ExpectedPackageSha256', text)
        self.assertIn('-ExpectedReleaseId', text)
        self.assertNotIn(token, text)

    def test_deployment_enrollment_links_endpoint_but_does_not_complete(self):
        deployment, token, _ = self.create_deployment()
        response = Client().post(
            reverse('agent-enroll'),
            data=json.dumps({
                'enrollment_token': token,
                'machine_id': 'machine-deploy-001',
                'hostname': 'CS-DEPLOY-001',
                'domain': 'CONTROL',
                'os_name': 'Windows 11',
                'serial_number': 'SERIAL-DEPLOY',
                'agent_version': self.release.version,
                'agent_mode': 'service',
                'install_path': r'C:\ProgramData\NightOwl\AgentDotNet',
                'task_name': 'NightOwlAgentDotNet',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        endpoint = AgentMachine.objects.get(machine_id='machine-deploy-001')
        deployment.refresh_from_db()
        self.assertEqual(deployment.status, AgentDeploymentToken.STATUS_INSTALLING)
        self.assertEqual(deployment.endpoint_id, endpoint.id)
        self.assertIsNotNone(deployment.used_at)
        self.assertIsNone(deployment.completed_at)
        self.assertTrue(AuditEvent.objects.filter(event_type='agent.deployment.enrolled', endpoint=endpoint).exists())
        self.assertFalse(AuditEvent.objects.filter(event_type='agent.deployment.completed', endpoint=endpoint).exists())

    def test_existing_valid_bearer_is_preserved_for_deployment_reinstall(self):
        machine = AgentMachine.objects.create(
            machine_id='machine-existing-token',
            hostname='CS-EXISTING',
            domain='CONTROL',
            agent_version='0.1.0.7',
            agent_token_hash='',
        )
        existing_token = 'rmm_live_existing_valid_token'
        machine.set_agent_token(existing_token)
        machine.save(update_fields=['agent_token_hash'])
        original_hash = machine.agent_token_hash
        deployment, token, _ = self.create_deployment()

        response = Client(HTTP_AUTHORIZATION=f'Bearer {existing_token}').post(
            reverse('agent-enroll'),
            data=json.dumps({
                'enrollment_token': token,
                'machine_id': machine.machine_id,
                'hostname': machine.hostname,
                'domain': machine.domain,
                'os_name': 'Windows Server',
                'agent_version': self.release.version,
                'agent_mode': 'service',
                'install_path': r'C:\ProgramData\NightOwl\AgentDotNet',
                'task_name': 'NightOwlAgentDotNet',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        machine.refresh_from_db()
        deployment.refresh_from_db()
        self.assertEqual(machine.agent_token_hash, original_hash)
        self.assertEqual(response.json()['agent_token'], existing_token)
        self.assertEqual(deployment.status, AgentDeploymentToken.STATUS_INSTALLING)
        self.assertEqual(deployment.endpoint_id, machine.id)
        self.assertEqual(AgentMachine.objects.filter(machine_id=machine.machine_id).count(), 1)
        enrollment = AgentEnrollmentLog.objects.latest('created_at')
        self.assertEqual(enrollment.metadata['created_or_existing'], 'existing_preserved')

    def test_existing_invalid_bearer_cannot_recover_credential_with_deployment_token(self):
        machine = AgentMachine.objects.create(
            machine_id='machine-broken-token',
            hostname='CS-BROKEN',
            domain='CONTROL',
            agent_version='0.1.0.7',
            agent_token_hash='',
        )
        old_valid_token = 'rmm_live_previous_token'
        machine.set_agent_token(old_valid_token)
        machine.save(update_fields=['agent_token_hash'])
        original_hash = machine.agent_token_hash
        deployment, token, _ = self.create_deployment()

        response = Client(HTTP_AUTHORIZATION='Bearer rmm_live_stale_local_token').post(
            reverse('agent-enroll'),
            data=json.dumps({
                'enrollment_token': token,
                'machine_id': machine.machine_id,
                'hostname': machine.hostname,
                'domain': machine.domain,
                'os_name': 'Windows Server',
                'agent_version': self.release.version,
                'agent_mode': 'service',
                'install_path': r'C:\ProgramData\NightOwl\AgentDotNet',
                'task_name': 'NightOwlAgentDotNet',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()['error'], 'existing_identity_proof_required')
        machine.refresh_from_db()
        deployment.refresh_from_db()
        self.assertEqual(machine.agent_token_hash, original_hash)
        self.assertEqual(deployment.status, AgentDeploymentToken.STATUS_WAITING)
        self.assertIsNone(deployment.endpoint_id)
        self.assertEqual(AgentMachine.objects.filter(machine_id=machine.machine_id).count(), 1)
        enrollment = AgentEnrollmentLog.objects.latest('created_at')
        self.assertEqual(enrollment.status, AgentEnrollmentLog.STATUS_DENIED)

    def test_deployment_completion_requires_target_release_health_and_bearer(self):
        deployment, endpoint, agent_token = self.create_enrolled_deployment()

        mismatch = Client(HTTP_AUTHORIZATION=f'Bearer {agent_token}').post(
            reverse('agent-deployment-complete'),
            data=json.dumps({
                'deployment_id': str(deployment.id),
                'status': 'completed',
                'machine_id': endpoint.machine_id,
                'version': '0.1.1.0-rc17',
                'service_status': 'Running',
                'health_check_confirmed': True,
            }),
            content_type='application/json',
        )
        self.assertEqual(mismatch.status_code, 409)
        deployment.refresh_from_db()
        self.assertEqual(deployment.status, AgentDeploymentToken.STATUS_INSTALLING)

        InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname, collected_at=timezone.now(),
            raw_payload={'snapshot_source':'heartbeat', 'machine_id':endpoint.machine_id, 'agent_version':self.release.version})
        completed = Client(HTTP_AUTHORIZATION=f'Bearer {agent_token}').post(
            reverse('agent-deployment-complete'),
            data=json.dumps({
                'deployment_id': str(deployment.id),
                'status': 'completed',
                'machine_id': endpoint.machine_id,
                'version': self.release.version,
                'service_status': 'Running',
                'health_check_confirmed': True,
            }),
            content_type='application/json',
        )
        self.assertEqual(completed.status_code, 200, completed.content)
        deployment.refresh_from_db()
        self.assertEqual(deployment.status, AgentDeploymentToken.STATUS_COMPLETED)
        self.assertEqual(deployment.endpoint_id, endpoint.id)
        self.assertIsNotNone(deployment.completed_at)
        self.assertTrue(AuditEvent.objects.filter(event_type='agent.deployment.completed', endpoint=endpoint).exists())

        replay = Client(HTTP_AUTHORIZATION=f'Bearer {agent_token}').post(
            reverse('agent-deployment-complete'),
            data=json.dumps({
                'deployment_id': str(deployment.id),
                'status': 'completed',
                'machine_id': endpoint.machine_id,
                'version': self.release.version,
                'service_status': 'Running',
                'health_check_confirmed': True,
            }),
            content_type='application/json',
        )
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertTrue(replay.json()['idempotent'])

    def test_deployment_requires_new_heartbeat_from_bound_endpoint(self):
        deployment, endpoint, token = self.create_enrolled_deployment('fi01c-machine', 'FI01C')
        deployment.refresh_from_db()
        client = Client(HTTP_AUTHORIZATION=f'Bearer {token}')
        payload = {'deployment_id':str(deployment.pk), 'status':'completed', 'machine_id':endpoint.machine_id,
            'version':self.release.version, 'service_status':'Running', 'health_check_confirmed':True}
        def send(): return client.post(reverse('agent-deployment-complete'), data=json.dumps(payload), content_type='application/json')
        old = deployment.installing_at - timedelta(seconds=1)
        InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname, collected_at=old, received_at=old,
            raw_payload={'snapshot_source':'heartbeat','machine_id':endpoint.machine_id,'agent_version':self.release.version})
        other, _ = AgentMachine.create_with_token(hostname='FI01C-OTHER', machine_id='fi01c-other')
        InventorySnapshot.objects.create(machine=other, hostname=other.hostname, collected_at=timezone.now(),
            raw_payload={'snapshot_source':'heartbeat','machine_id':other.machine_id,'agent_version':self.release.version})
        self.assertEqual(send().json()['status'], 'awaiting_heartbeat')
        deployment.refresh_from_db(); self.assertEqual(deployment.status, AgentDeploymentToken.STATUS_INSTALLING)
        payload['status'] = 'pending'
        self.assertEqual(send().json()['status'], 'pending')
        deployment.refresh_from_db(); self.assertEqual(deployment.metadata['communication_status'], 'heartbeat_timeout')
        payload['status'] = 'completed'
        InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname, collected_at=timezone.now(),
            raw_payload={'snapshot_source':'heartbeat','machine_id':endpoint.machine_id,'agent_version':self.release.version})
        self.assertEqual(send().json()['status'], 'completed')
        deployment.refresh_from_db(); self.assertEqual(deployment.metadata['communication_status'], 'operational')

    def test_existing_agent_waits_for_new_heartbeat_without_reenrollment(self):
        deployment, _, _ = self.create_deployment()
        deployment.mark_installing()
        machine, token = AgentMachine.create_with_token(hostname='FI01C-EXISTING', machine_id='fi01c-existing')
        old_hash = machine.agent_token_hash
        payload = {'deployment_id':str(deployment.pk), 'status':'completed', 'machine_id':machine.machine_id,
            'version':self.release.version, 'service_status':'Running', 'health_check_confirmed':True}
        client = Client(HTTP_AUTHORIZATION=f'Bearer {token}')
        def send(): return client.post(reverse('agent-deployment-complete'), data=json.dumps(payload), content_type='application/json')
        self.assertEqual(send().json()['status'], 'awaiting_heartbeat')
        pending = self.client.get(reverse('api-deployment-status', kwargs={'pk': deployment.pk})).json()['deployment']
        self.assertEqual(pending['ui_status'], 'confirmation_pending')
        self.assertFalse(pending['heartbeat_confirmed'])
        InventorySnapshot.objects.create(machine=machine, hostname=machine.hostname, collected_at=timezone.now(),
            raw_payload={'snapshot_source':'heartbeat', 'machine_id':machine.machine_id, 'agent_version':self.release.version})
        self.assertEqual(send().json()['status'], 'completed')
        machine.refresh_from_db(); self.assertEqual(machine.agent_token_hash, old_hash)
        self.assertEqual(machine.status, AgentMachine.STATUS_ONLINE)

    def test_late_heartbeat_reconciles_pending_deployment_after_commit(self):
        deployment, machine, token = self.create_enrolled_deployment('fi03a-late', 'FI03A-LATE')
        client = Client(HTTP_AUTHORIZATION=f'Bearer {token}')
        payload = {'deployment_id':str(deployment.pk), 'status':'pending', 'machine_id':machine.machine_id,
            'version':self.release.version, 'service_status':'Running', 'health_check_confirmed':True}
        self.assertEqual(client.post(reverse('agent-deployment-complete'), data=json.dumps(payload), content_type='application/json').status_code, 202)
        heartbeat = {'machine_id':machine.machine_id, 'hostname':machine.hostname, 'domain':machine.domain, 'agent_version':self.release.version}
        with self.captureOnCommitCallbacks(execute=True):
            response = client.post(reverse('agent-heartbeat'), data=json.dumps(heartbeat), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        deployment.refresh_from_db()
        self.assertEqual(deployment.status, AgentDeploymentToken.STATUS_COMPLETED)
        self.assertEqual(deployment.metadata['communication_status'], 'operational')

    def test_late_heartbeat_does_not_reconcile_expired_or_superseded(self):
        from agents.views import reconcile_pending_deployment_heartbeat
        deployment, machine, token = self.create_enrolled_deployment('fi03a-expired', 'FI03A-EXPIRED')
        client = Client(HTTP_AUTHORIZATION=f'Bearer {token}')
        payload = {'deployment_id':str(deployment.pk), 'status':'pending', 'machine_id':machine.machine_id,
            'version':self.release.version, 'service_status':'Running', 'health_check_confirmed':True}
        self.assertEqual(client.post(reverse('agent-deployment-complete'), data=json.dumps(payload), content_type='application/json').status_code, 202)
        snapshot = InventorySnapshot.objects.create(machine=machine, hostname=machine.hostname, collected_at=timezone.now(),
            raw_payload={'snapshot_source':'heartbeat','machine_id':machine.machine_id,'agent_version':self.release.version})
        AgentDeploymentToken.objects.filter(pk=deployment.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        reconcile_pending_deployment_heartbeat(machine, snapshot)
        deployment.refresh_from_db(); self.assertEqual(deployment.status, AgentDeploymentToken.STATUS_INSTALLING)
        AgentDeploymentToken.objects.filter(pk=deployment.pk).update(expires_at=timezone.now() + timedelta(minutes=10))
        newer, _, _ = self.create_deployment()
        newer.endpoint = machine; newer.save(update_fields=['endpoint'])
        reconcile_pending_deployment_heartbeat(machine, snapshot)
        deployment.refresh_from_db(); self.assertEqual(deployment.status, AgentDeploymentToken.STATUS_INSTALLING)

    def test_late_heartbeat_requires_matching_version_and_local_install_confirmation(self):
        from agents.views import reconcile_pending_deployment_heartbeat
        deployment, machine, token = self.create_enrolled_deployment('fi03a-gate', 'FI03A-GATE')
        snapshot = InventorySnapshot.objects.create(machine=machine, hostname=machine.hostname, collected_at=timezone.now(),
            raw_payload={'snapshot_source':'heartbeat','machine_id':machine.machine_id,'agent_version':self.release.version})
        reconcile_pending_deployment_heartbeat(machine, snapshot)
        deployment.refresh_from_db(); self.assertEqual(deployment.status, AgentDeploymentToken.STATUS_INSTALLING)
        snapshot.raw_payload['agent_version'] = 'different'; snapshot.save(update_fields=['raw_payload'])
        client = Client(HTTP_AUTHORIZATION=f'Bearer {token}')
        payload = {'deployment_id':str(deployment.pk), 'status':'pending', 'machine_id':machine.machine_id,
            'version':self.release.version, 'service_status':'Running', 'health_check_confirmed':True}
        self.assertEqual(client.post(reverse('agent-deployment-complete'), data=json.dumps(payload), content_type='application/json').status_code, 202)
        reconcile_pending_deployment_heartbeat(machine, snapshot)
        deployment.refresh_from_db(); self.assertEqual(deployment.status, AgentDeploymentToken.STATUS_INSTALLING)

    def test_late_heartbeat_reconciles_proven_remote_install(self):
        from dashboard.models import RemoteInstallJob
        from dashboard.remote_install import reconcile_remote_install_heartbeat
        from unittest.mock import patch
        deployment, machine, _ = self.create_enrolled_deployment('fi03a2-remote', 'FI03A2-REMOTE')
        deployment.refresh_from_db()
        job = RemoteInstallJob.objects.create(target_hostname=machine.hostname, target_fqdn='fixture.example.local',
            requested_by=self.user, endpoint=machine, status='INSTALLED_UNVERIFIED', stage='WAITING_HEARTBEAT',
            error_code='HEARTBEAT_TIMEOUT', finished_at=timezone.now(), diagnostics={
                'installer_exit_code':0, 'installer_started_at':'fixture', 'installer_finished_at':'fixture',
                'service_state':'RUNNING', 'service_validation_status':'PASS', 'release_id':str(deployment.release_id),
                'version':deployment.release.version, 'deployment_id':str(deployment.pk)})
        deployment.metadata = {'remote_install_job_id':str(job.pk), 'target_fqdn':job.target_fqdn}
        deployment.save(update_fields=['metadata']); deployment.mark_failed('remote_install_unverified')
        snapshot = InventorySnapshot.objects.create(machine=machine, hostname=machine.hostname, collected_at=timezone.now(),
            raw_payload={'snapshot_source':'heartbeat','machine_id':machine.machine_id,'agent_version':self.release.version})
        with patch('dashboard.remote_install._matching_endpoint', return_value=machine):
            AgentDeploymentToken.objects.filter(pk=deployment.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
            reconcile_remote_install_heartbeat(machine, snapshot)
            deployment.refresh_from_db(); self.assertEqual(deployment.status, AgentDeploymentToken.STATUS_FAILED)
            AgentDeploymentToken.objects.filter(pk=deployment.pk).update(expires_at=timezone.now() + timedelta(minutes=5))
            new_job = RemoteInstallJob.objects.create(target_hostname=machine.hostname, target_fqdn=job.target_fqdn,
                requested_by=self.user, status='FAILED')
            reconcile_remote_install_heartbeat(machine, snapshot)
            deployment.refresh_from_db(); self.assertEqual(deployment.status, AgentDeploymentToken.STATUS_FAILED)
            RemoteInstallJob.objects.filter(pk=new_job.pk).update(created_at=job.created_at - timedelta(seconds=1))
            reconcile_remote_install_heartbeat(machine, snapshot)
        deployment.refresh_from_db(); job.refresh_from_db()
        self.assertEqual(deployment.status, AgentDeploymentToken.STATUS_COMPLETED)
        self.assertEqual(job.status, 'COMPLETED')
        self.assertTrue(job.diagnostics['late_heartbeat_reconciled'])

    def test_deployment_completion_resets_uninstalled_lifecycle_after_health(self):
        deployment, endpoint, agent_token = self.create_enrolled_deployment('machine-reinstall-001', 'CS-REINSTALL-001')
        endpoint.status = AgentMachine.STATUS_UNINSTALLED
        endpoint.agent_lifecycle_status = AgentMachine.STATUS_UNINSTALLED
        endpoint.agent_uninstalled_at = timezone.now() - timedelta(hours=1)
        endpoint.agent_uninstalled_by = 'operator'
        endpoint.agent_uninstall_source = 'panel'
        endpoint.save(update_fields=['status', 'agent_lifecycle_status', 'agent_uninstalled_at', 'agent_uninstalled_by', 'agent_uninstall_source', 'updated_at'])
        InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname, collected_at=timezone.now(),
            raw_payload={'snapshot_source':'heartbeat', 'machine_id':endpoint.machine_id, 'agent_version':self.release.version})

        response = Client(HTTP_AUTHORIZATION=f'Bearer {agent_token}').post(
            reverse('agent-deployment-complete'),
            data=json.dumps({
                'deployment_id': str(deployment.id),
                'status': 'completed',
                'machine_id': endpoint.machine_id,
                'version': self.release.version,
                'service_status': 'Running',
                'health_check_confirmed': True,
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        endpoint.refresh_from_db()
        self.assertEqual(endpoint.status, AgentMachine.STATUS_ONLINE)
        self.assertEqual(endpoint.agent_version, self.release.version)
        self.assertEqual(endpoint.last_installed_agent_version, self.release.version)
        self.assertEqual(endpoint.agent_lifecycle_status, 'installed')
        self.assertIsNone(endpoint.agent_uninstalled_at)
        self.assertEqual(endpoint.agent_uninstalled_by, '')
        self.assertEqual(endpoint.agent_uninstall_source, '')

    def test_deployment_completion_marks_online_only_with_matching_post_enrollment_heartbeat(self):
        deployment, endpoint, agent_token = self.create_enrolled_deployment(
            'machine-heartbeat-confirmed-001', 'CS-HEARTBEAT-CONFIRMED-001'
        )
        deployment.refresh_from_db()
        received = timezone.now()
        InventorySnapshot.objects.create(
            machine=endpoint,
            collected_at=received,
            received_at=received,
            hostname=endpoint.hostname,
            domain=endpoint.domain,
            raw_payload={
                'snapshot_source': 'heartbeat',
                'machine_id': endpoint.machine_id,
                'agent_version': deployment.release.version,
            },
        )

        response = Client(HTTP_AUTHORIZATION=f'Bearer {agent_token}').post(
            reverse('agent-deployment-complete'),
            data=json.dumps({
                'deployment_id': str(deployment.id),
                'status': 'completed',
                'machine_id': endpoint.machine_id,
                'version': self.release.version,
                'service_status': 'Running',
                'health_check_confirmed': True,
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        endpoint.refresh_from_db()
        self.assertEqual(endpoint.status, AgentMachine.STATUS_ONLINE)
        self.assertEqual(endpoint.agent_lifecycle_status, 'installed')

    def test_deployment_completion_resets_purged_lifecycle_after_health(self):
        deployment, endpoint, agent_token = self.create_enrolled_deployment('machine-repurge-001', 'CS-REPURGE-001')
        endpoint.status = AgentMachine.STATUS_UNINSTALLED
        endpoint.agent_lifecycle_status = 'purged'
        endpoint.agent_uninstalled_at = timezone.now() - timedelta(hours=1)
        endpoint.agent_uninstalled_by = 'operator'
        endpoint.agent_uninstall_source = 'panel'
        endpoint.save(update_fields=['status', 'agent_lifecycle_status', 'agent_uninstalled_at', 'agent_uninstalled_by', 'agent_uninstall_source', 'updated_at'])
        InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname, collected_at=timezone.now(),
            raw_payload={'snapshot_source':'heartbeat', 'machine_id':endpoint.machine_id, 'agent_version':self.release.version})

        response = Client(HTTP_AUTHORIZATION=f'Bearer {agent_token}').post(
            reverse('agent-deployment-complete'),
            data=json.dumps({
                'deployment_id': str(deployment.id),
                'status': 'completed',
                'machine_id': endpoint.machine_id,
                'version': self.release.version,
                'service_status': 'Running',
                'health_check_confirmed': True,
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        endpoint.refresh_from_db()
        self.assertEqual(endpoint.status, AgentMachine.STATUS_ONLINE)
        self.assertEqual(endpoint.agent_lifecycle_status, 'installed')
        self.assertEqual(endpoint.agent_version, self.release.version)
        self.assertEqual(endpoint.last_installed_agent_version, self.release.version)
        self.assertIsNone(endpoint.agent_uninstalled_at)
        self.assertEqual(endpoint.agent_uninstalled_by, '')
        self.assertEqual(endpoint.agent_uninstall_source, '')

    def test_deployment_failed_does_not_mark_installed(self):
        deployment, endpoint, agent_token = self.create_enrolled_deployment('machine-failed-lifecycle', 'CS-FAILED-LIFECYCLE')
        endpoint.agent_lifecycle_status = AgentMachine.STATUS_UNINSTALLED
        endpoint.last_installed_agent_version = '0.1.1.0-rc36'
        endpoint.agent_uninstalled_at = timezone.now() - timedelta(hours=1)
        endpoint.agent_uninstalled_by = 'operator'
        endpoint.agent_uninstall_source = 'panel'
        endpoint.save(update_fields=['agent_lifecycle_status', 'last_installed_agent_version', 'agent_uninstalled_at', 'agent_uninstalled_by', 'agent_uninstall_source', 'updated_at'])

        response = Client(HTTP_AUTHORIZATION=f'Bearer {agent_token}').post(
            reverse('agent-deployment-complete'),
            data=json.dumps({
                'deployment_id': str(deployment.id),
                'status': 'failed',
                'machine_id': endpoint.machine_id,
                'version': self.release.version,
                'service_status': 'Stopped',
                'error_code': 'BOOTSTRAP_INSTALLER_FAILED',
                'error_message': 'Installer failed.',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        endpoint.refresh_from_db()
        self.assertEqual(endpoint.agent_lifecycle_status, AgentMachine.STATUS_UNINSTALLED)
        self.assertEqual(endpoint.last_installed_agent_version, '0.1.1.0-rc36')
        self.assertIsNotNone(endpoint.agent_uninstalled_at)
        self.assertEqual(endpoint.agent_uninstalled_by, 'operator')
        self.assertEqual(endpoint.agent_uninstall_source, 'panel')

    def test_deployment_unhealthy_completion_does_not_mark_installed(self):
        deployment, endpoint, agent_token = self.create_enrolled_deployment('machine-unhealthy-lifecycle', 'CS-UNHEALTHY-LIFECYCLE')
        endpoint.agent_lifecycle_status = AgentMachine.STATUS_UNINSTALLED
        endpoint.last_installed_agent_version = '0.1.1.0-rc36'
        endpoint.agent_uninstalled_at = timezone.now() - timedelta(hours=1)
        endpoint.agent_uninstalled_by = 'operator'
        endpoint.agent_uninstall_source = 'panel'
        endpoint.save(update_fields=['agent_lifecycle_status', 'last_installed_agent_version', 'agent_uninstalled_at', 'agent_uninstalled_by', 'agent_uninstall_source', 'updated_at'])

        for service_status, health_check in [('Running', False), ('Stopped', True)]:
            response = Client(HTTP_AUTHORIZATION=f'Bearer {agent_token}').post(
                reverse('agent-deployment-complete'),
                data=json.dumps({
                    'deployment_id': str(deployment.id),
                    'status': 'completed',
                    'machine_id': endpoint.machine_id,
                    'version': self.release.version,
                    'service_status': service_status,
                    'health_check_confirmed': health_check,
                }),
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 409)
            endpoint.refresh_from_db()
            self.assertEqual(endpoint.agent_lifecycle_status, AgentMachine.STATUS_UNINSTALLED)
            self.assertEqual(endpoint.last_installed_agent_version, '0.1.1.0-rc36')
            self.assertIsNotNone(endpoint.agent_uninstalled_at)

    def test_idempotent_deployment_completion_reconciles_stale_lifecycle(self):
        deployment, endpoint, agent_token = self.create_enrolled_deployment('machine-idempotent-lifecycle', 'CS-IDEMPOTENT-LIFECYCLE')
        deployment.mark_completed(endpoint)
        InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname, collected_at=timezone.now(),
            raw_payload={'snapshot_source':'heartbeat', 'machine_id':endpoint.machine_id, 'agent_version':self.release.version})
        endpoint.status = AgentMachine.STATUS_UNINSTALLED
        endpoint.agent_version = self.release.version
        endpoint.last_installed_agent_version = '0.1.1.0-rc36'
        endpoint.agent_lifecycle_status = AgentMachine.STATUS_UNINSTALLED
        endpoint.agent_uninstalled_at = timezone.now() - timedelta(hours=1)
        endpoint.agent_uninstalled_by = 'operator'
        endpoint.agent_uninstall_source = 'panel'
        endpoint.save(update_fields=['status', 'agent_version', 'last_installed_agent_version', 'agent_lifecycle_status', 'agent_uninstalled_at', 'agent_uninstalled_by', 'agent_uninstall_source', 'updated_at'])
        completed_audits = AuditEvent.objects.filter(event_type='agent.deployment.completed', endpoint=endpoint).count()

        response = Client(HTTP_AUTHORIZATION=f'Bearer {agent_token}').post(
            reverse('agent-deployment-complete'),
            data=json.dumps({
                'deployment_id': str(deployment.id),
                'status': 'completed',
                'machine_id': endpoint.machine_id,
                'version': self.release.version,
                'service_status': 'Running',
                'health_check_confirmed': True,
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()['idempotent'])
        endpoint.refresh_from_db()
        self.assertEqual(endpoint.status, AgentMachine.STATUS_ONLINE)
        self.assertEqual(endpoint.agent_version, self.release.version)
        self.assertEqual(endpoint.last_installed_agent_version, self.release.version)
        self.assertEqual(endpoint.agent_lifecycle_status, 'installed')
        self.assertIsNone(endpoint.agent_uninstalled_at)
        self.assertEqual(AuditEvent.objects.filter(event_type='agent.deployment.completed', endpoint=endpoint).count(), completed_audits)

    def test_deployment_completion_with_nullable_endpoint_does_not_raise_sql_lock_error(self):
        deployment, _, _ = self.create_deployment()
        deployment.status = AgentDeploymentToken.STATUS_INSTALLING
        deployment.save(update_fields=['status'])

        response = Client().post(
            reverse('agent-deployment-complete'),
            data=json.dumps({
                'deployment_id': str(deployment.id),
                'status': 'completed',
                'machine_id': 'machine-not-bound',
                'version': self.release.version,
                'service_status': 'Running',
                'health_check_confirmed': True,
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 403, response.content)
        deployment.refresh_from_db()
        self.assertEqual(deployment.status, AgentDeploymentToken.STATUS_INSTALLING)

    def test_deployment_completion_query_does_not_lock_nullable_endpoint_join(self):
        source = (settings.BASE_DIR / 'agents' / 'views.py').read_text(encoding='utf-8')
        start = source.index('class AgentDeploymentCompleteView')
        section = source[start:source.index('def _payload_sha256', start)]

        self.assertIn("select_for_update().select_related('release')", section)
        self.assertNotIn("select_related('release', 'endpoint')", section)

    def test_deployment_failure_after_enrollment_marks_failed_not_completed(self):
        deployment, token, _ = self.create_deployment()
        enroll = Client().post(
            reverse('agent-enroll'),
            data=json.dumps({
                'enrollment_token': token,
                'machine_id': 'machine-failed-install',
                'hostname': 'CS-FAIL-INSTALL',
                'domain': 'CONTROL',
                'os_name': 'Windows 11',
                'agent_version': self.release.version,
                'agent_mode': 'service',
                'install_path': r'C:\ProgramData\NightOwl\AgentDotNet',
                'task_name': 'NightOwlAgentDotNet',
            }),
            content_type='application/json',
        )
        self.assertEqual(enroll.status_code, 200, enroll.content)
        agent_token = enroll.json()['agent_token']
        endpoint = AgentMachine.objects.get(machine_id='machine-failed-install')

        failed = Client(HTTP_AUTHORIZATION=f'Bearer {agent_token}').post(
            reverse('agent-deployment-complete'),
            data=json.dumps({
                'deployment_id': str(deployment.id),
                'status': 'failed',
                'machine_id': endpoint.machine_id,
                'version': self.release.version,
                'service_status': 'Stopped',
                'error_code': 'BOOTSTRAP_INSTALLER_FAILED',
                'error_message': 'Installer failed after enrollment.',
            }),
            content_type='application/json',
        )
        self.assertEqual(failed.status_code, 200, failed.content)
        deployment.refresh_from_db()
        self.assertEqual(deployment.status, AgentDeploymentToken.STATUS_FAILED)
        self.assertEqual(deployment.endpoint_id, endpoint.id)
        self.assertEqual(deployment.failure_code, 'BOOTSTRAP_INSTALLER_FAILED')
        self.assertIsNone(deployment.completed_at)


class AgentReleasePolicyTests(TestCase):
    def setUp(self):
        self.operator_permission = Permission.objects.get(
            content_type__app_label='agents', codename='use_homologated_operations')
        self.release_operator = get_user_model().objects.create_user('release-policy-operator')
        self.release_operator.user_permissions.add(self.operator_permission)
        self.token = 'rmm_live_release_test_token'
        self.machine = AgentMachine(
            machine_id='release-machine-001',
            hostname='CS-REL-001',
            domain='CONTROL',
            agent_version='0.1.0.6',
            agent_token_hash='',
        )
        self.machine.set_agent_token(self.token)
        self.machine.save()
        self.client = Client(HTTP_AUTHORIZATION=f'Bearer {self.token}')
        AgentReleaseSigningKey.objects.create(
            key_id='nightowl-release-2026-01',
            public_key_xml='<RSAKeyValue><Modulus>test</Modulus><Exponent>AQAB</Exponent></RSAKeyValue>',
            status=AgentReleaseSigningKey.STATUS_ACTIVE,
        )

    def authorized_portal(self, user):
        user.user_permissions.add(self.operator_permission)
        portal = Client()
        portal.force_login(user)
        return portal

    def release(self, version='0.1.0.7', channel=AgentRelease.CHANNEL_STABLE, rollout=100, **kwargs):
        # Legacy fixtures represent a bundle with matching reported components.
        self.machine.updater_version = self.machine.agent_version
        self.machine.save(update_fields=['updater_version'])
        defaults = {
            'status': AgentRelease.STATUS_AVAILABLE,
            'package_url': f'https://nightowl.controlsul.com.br/downloads/nightowl-agent/{version}/NightOwl.Agent.Windows.zip',
            'checksum_url': 'https://nightowl.controlsul.com.br/downloads/nightowl-agent/checksums.json',
            'manifest_url': f'https://nightowl.controlsul.com.br/downloads/nightowl-agent/{version}/release-manifest.json',
            'manifest_sha256': 'b' * 64,
            'signature_url': f'https://nightowl.controlsul.com.br/downloads/nightowl-agent/{version}/release-manifest.sig',
            'signature_sha256': 'c' * 64,
            'signature_key_id': 'nightowl-release-2026-01',
            'signature_valid': True,
            'legacy_unsigned': False,
            'sha256': 'a' * 64,
            'size': 1234,
            'rollout_percentage': rollout,
            'released_at': timezone.now(),
        }
        defaults.update(kwargs)
        return AgentRelease.objects.create(version=version, channel=channel, **defaults)

    def trust_bundle(self, bundle_version=1, **kwargs):
        defaults = {
            'status': AgentReleaseTrustBundle.STATUS_PUBLISHED,
            'schema_version': 1,
            'root_key_id': 'nightowl-trust-root-lab-2026-01',
            'bundle_url': f'https://nightowl.controlsul.com.br/downloads/nightowl-agent/trust/bundles/{bundle_version}/release-public-keys.json',
            'signature_url': f'https://nightowl.controlsul.com.br/downloads/nightowl-agent/trust/bundles/{bundle_version}/release-public-keys.sig',
            'metadata_url': f'https://nightowl.controlsul.com.br/downloads/nightowl-agent/trust/bundles/{bundle_version}/release-public-keys.meta.json',
            'bundle_sha256': 'd' * 64,
            'signature_sha256': 'e' * 64,
            'size': 2048,
            'published_at': timezone.now(),
            'active_key_ids': ['nightowl-release-2026-01', 'nightowl-release-2026-02'],
            'revoked_key_ids': [],
        }
        defaults.update(kwargs)
        return AgentReleaseTrustBundle.objects.create(bundle_version=bundle_version, **defaults)

    def queue_update_job(self, release, *, source='manual_panel'):
        manual = source == 'manual_panel'
        decision = evaluate_agent_update_policy(
            self.machine, manual=manual, explicit_release=release,
            manual_operator_authorized=manual, record_evaluation=False,
        )
        self.assertTrue(decision.eligible, decision.reason_code)
        payload = build_update_agent_job_payload(
            self.machine, decision, source=source, manual_explicit=manual,
        )
        return AgentJob.objects.create(
            endpoint=self.machine, agent_release=release, job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_QUEUED, created_by=self.release_operator.get_username(), payload=payload,
        )

    def test_pull_revalidates_revoked_and_superseded_releases(self):
        cases = (
            ('revoked', {'status': AgentRelease.STATUS_REVOKED, 'revoked': True, 'rollout_paused': True}),
            ('superseded', {'status': AgentRelease.STATUS_SUPERSEDED, 'rollout_paused': True}),
        )
        for suffix, values in cases:
            with self.subTest(state=suffix):
                release = self.release(version=f'0.1.0.7-{suffix}')
                job = self.queue_update_job(release)
                AgentRelease.objects.filter(pk=release.pk).update(**values)

                response = self.client.get(reverse('agent-jobs-pull'))

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()['jobs'], [])
                job.refresh_from_db()
                self.assertEqual(job.status, AgentJob.STATUS_CANCELLED)
                self.assertEqual(job.error_code, 'UPDATE_DISPATCH_REVALIDATION_FAILED')
                audit = AuditEvent.objects.get(event_type='agent.update_dispatch_blocked', metadata__job_id=str(job.pk))
                self.assertEqual(audit.metadata['reason_code'], {
                    'revoked': 'release_revoked',
                    'superseded': 'release_not_available',
                }[suffix])

    def test_manual_explicit_release_dispatch_ignores_pause_and_rollout(self):
        release = self.release(rollout=0, rollout_paused=True, status=AgentRelease.STATUS_PAUSED)
        job = self.queue_update_job(release)

        response = self.client.get(reverse('agent-jobs-pull'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.json()['jobs']], [str(job.pk)])
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_SENT)

    def test_pull_revalidates_endpoint_channel_and_signed_contract(self):
        release = self.release(version='0.1.0.7-channel', channel=AgentRelease.CHANNEL_DEVELOPMENT)
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_DEVELOPMENT
        self.machine.save(update_fields=['update_channel'])
        job = self.queue_update_job(release)
        AgentMachine.objects.filter(pk=self.machine.pk).update(update_channel=AgentMachine.UPDATE_CHANNEL_STABLE)

        response = self.client.get(reverse('agent-jobs-pull'))

        self.assertEqual([item['id'] for item in response.json()['jobs']], [str(job.pk)])
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_SENT)
        job.status = AgentJob.STATUS_COMPLETED
        job.save(update_fields=['status'])

        AgentMachine.objects.filter(pk=self.machine.pk).update(update_channel=AgentMachine.UPDATE_CHANNEL_STABLE)
        self.machine.refresh_from_db()
        release = self.release(version='0.1.0.7-contract')
        job = self.queue_update_job(release)
        job.payload['sha256'] = 'f' * 64
        job.save(update_fields=['payload'])
        response = self.client.get(reverse('agent-jobs-pull'))
        self.assertEqual(response.json()['jobs'], [])
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_CANCELLED)

    def test_pull_revalidates_signature_and_does_not_block_other_jobs(self):
        release = self.release(version='0.1.0.7-key')
        update_job = self.queue_update_job(release)
        other_job = AgentJob.objects.create(
            endpoint=self.machine, job_type=AgentJob.TYPE_PING, payload={'count': 1},
        )
        AgentReleaseSigningKey.objects.filter(key_id=release.signature_key_id).update(
            status=AgentReleaseSigningKey.STATUS_REVOKED, revoked_at=timezone.now(),
        )

        response = self.client.get(reverse('agent-jobs-pull'))

        self.assertEqual([item['id'] for item in response.json()['jobs']], [str(other_job.pk)])
        update_job.refresh_from_db()
        other_job.refresh_from_db()
        self.assertEqual(update_job.status, AgentJob.STATUS_CANCELLED)
        self.assertEqual(AuditEvent.objects.get(event_type='agent.update_dispatch_blocked').metadata['reason_code'], 'key_revoked')
        self.assertEqual(other_job.status, AgentJob.STATUS_SENT)

    def test_valid_manual_update_keeps_v1_and_v2_delivery_contracts(self):
        for protocol_v2 in (False, True):
            with self.subTest(protocol_v2=protocol_v2):
                release = self.release(version=f'0.1.0.7-valid-{int(protocol_v2)}')
                job = self.queue_update_job(release)
                response = self.client.get(
                    reverse('agent-jobs-pull'),
                    **({'HTTP_X_NIGHTOWL_JOB_PROTOCOL': '2'} if protocol_v2 else {}),
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual([item['id'] for item in response.json()['jobs']], [str(job.pk)])
                job.refresh_from_db()
                self.assertEqual(job.status, AgentJob.STATUS_SENT)
                self.assertEqual(response.json()['jobs'][0]['payload']['release_id'], str(release.pk))

    def test_legacy_automatic_policy_job_is_revalidated_and_delivered(self):
        self.machine.update_policy = AgentMachine.UPDATE_POLICY_AUTOMATIC
        self.machine.auto_update_enabled = True
        self.machine.save(update_fields=['update_policy', 'auto_update_enabled'])
        release = self.release(version='0.1.0.7-policy')
        decision = evaluate_agent_update_policy(
            self.machine, manual=False, explicit_release=release, record_evaluation=False,
        )
        self.assertTrue(decision.eligible, decision.reason_code)
        job = AgentJob.objects.create(
            endpoint=self.machine, agent_release=release, job_type=AgentJob.TYPE_UPDATE_AGENT,
            created_by=self.release_operator.get_username(),
            payload=build_update_agent_job_payload(
                self.machine, decision, source='update_policy', manual_explicit=False,
            ),
        )

        response = self.client.get(reverse('agent-jobs-pull'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.json()['jobs']], [str(job.pk)])
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_SENT)

    def test_explicit_manual_downgrade_override_is_preserved_at_dispatch(self):
        self.machine.agent_version = '0.1.0.8'
        self.machine.updater_version = '0.1.0.8'
        self.machine.save(update_fields=['agent_version', 'updater_version'])
        release = self.release(version='0.1.0.7-downgrade')
        decision = evaluate_agent_update_policy(
            self.machine, manual=True, explicit_release=release, allow_downgrade=True,
            manual_operator_authorized=True, record_evaluation=False,
        )
        self.assertTrue(decision.eligible, decision.reason_code)
        job = AgentJob.objects.create(
            endpoint=self.machine, agent_release=release, job_type=AgentJob.TYPE_UPDATE_AGENT,
            created_by=self.release_operator.get_username(),
            payload=build_update_agent_job_payload(
                self.machine, decision, force=True, source='manual_panel', manual_explicit=True,
            ),
        )

        response = self.client.get(reverse('agent-jobs-pull'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.json()['jobs']], [str(job.pk)])
        self.assertTrue(response.json()['jobs'][0]['payload']['force'])

    def test_stable_endpoint_never_receives_development_release(self):
        self.release(version='0.1.0.9', channel=AgentRelease.CHANNEL_DEVELOPMENT)

        decision = evaluate_agent_update_policy(self.machine, manual=True)

        self.assertFalse(decision.eligible)
        self.assertEqual(decision.reason_code, 'channel_no_release')
        self.assertEqual(decision.channel, AgentMachine.UPDATE_CHANNEL_STABLE)

    def test_pilot_endpoint_receives_pilot_release(self):
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_PILOT
        self.machine.is_pilot_endpoint = True
        self.machine.save(update_fields=['update_channel', 'is_pilot_endpoint'])
        self.machine.rollout_groups.add(AgentReleaseGroup.objects.get(slug='pilot'))
        release = self.release(version='0.1.0.8', channel=AgentRelease.CHANNEL_PILOT)

        decision = evaluate_agent_update_policy(self.machine, manual=True)

        self.assertTrue(decision.eligible)
        self.assertEqual(decision.release, release)

    def test_development_endpoint_receives_development_release(self):
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_DEVELOPMENT
        self.machine.save(update_fields=['update_channel'])
        release = self.release(version='0.1.0.8', channel=AgentRelease.CHANNEL_DEVELOPMENT)

        decision = evaluate_agent_update_policy(self.machine, manual=True)

        self.assertTrue(decision.eligible)
        self.assertEqual(decision.release, release)

    def test_latest_release_selection_uses_semantic_version(self):
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_DEVELOPMENT
        self.machine.agent_version = '0.1.1.0-rc8'
        self.machine.save(update_fields=['update_channel', 'agent_version'])
        rc9 = self.release(
            version='0.1.1.0-rc9',
            channel=AgentRelease.CHANNEL_DEVELOPMENT,
            rollout=100,
            released_at=timezone.now() + timedelta(minutes=2),
        )
        rc10 = self.release(
            version='0.1.1.0-rc10',
            channel=AgentRelease.CHANNEL_DEVELOPMENT,
            rollout=100,
            released_at=timezone.now(),
        )

        decision = evaluate_agent_update_policy(self.machine, manual=True)

        self.assertTrue(decision.eligible)
        self.assertEqual(decision.release, rc10)
        self.assertNotEqual(decision.release, rc9)

    def test_rollout_bucket_is_deterministic(self):
        release = self.release(rollout=10)

        first = deterministic_rollout_bucket(self.machine, release)
        second = deterministic_rollout_bucket(self.machine, release)

        self.assertEqual(first, second)
        self.assertGreaterEqual(first, 0)
        self.assertLess(first, 100)

    def test_increasing_rollout_adds_endpoints_without_removing_previous(self):
        release = self.release(rollout=10)
        endpoints = []
        for index in range(250):
            machine = AgentMachine(
                hostname=f'CS-ROLL-{index:03d}',
                machine_id=f'rollout-{index}',
                agent_version='0.1.0.6',
                agent_token_hash=f'hash-{index}',
                update_policy=AgentMachine.UPDATE_POLICY_AUTOMATIC,
                auto_update_enabled=True,
            )
            machine.save()
            bucket = deterministic_rollout_bucket(machine, release)
            if bucket < 10 or 10 <= bucket < 25:
                endpoints.append((machine, bucket))
            if any(bucket < 10 for _, bucket in endpoints) and any(10 <= bucket < 25 for _, bucket in endpoints):
                break

        release.rollout_percentage = 10
        release.save(update_fields=['rollout_percentage'])
        initially_selected = {machine.id for machine, _ in endpoints if evaluate_agent_update_policy(machine, manual=False).eligible}
        release.rollout_percentage = 25
        release.save(update_fields=['rollout_percentage'])
        expanded_selected = {machine.id for machine, _ in endpoints if evaluate_agent_update_policy(machine, manual=False).eligible}

        self.assertTrue(initially_selected)
        self.assertTrue(initially_selected.issubset(expanded_selected))
        self.assertGreater(len(expanded_selected), len(initially_selected))

    def test_rollout_pause_blocks_release(self):
        self.release(rollout=100, rollout_paused=True)

        decision = evaluate_agent_update_policy(self.machine, manual=True)

        self.assertFalse(decision.eligible)
        self.assertEqual(decision.reason_code, 'release_paused')

    def test_endpoint_pause_blocks_release(self):
        self.machine.update_paused = True
        self.machine.save(update_fields=['update_paused'])
        self.release(rollout=100)

        decision = evaluate_agent_update_policy(self.machine, manual=True)

        self.assertFalse(decision.eligible)
        self.assertEqual(decision.reason_code, 'endpoint_paused')

    def test_pinned_version_selects_matching_release(self):
        self.release(version='0.1.0.8', rollout=100)
        pinned = self.release(version='0.1.0.7', rollout=100)
        self.machine.pinned_agent_version = '0.1.0.7'
        self.machine.save(update_fields=['pinned_agent_version'])

        decision = evaluate_agent_update_policy(self.machine, manual=True)

        self.assertTrue(decision.eligible)
        self.assertEqual(decision.release, pinned)

    def test_revoked_release_not_delivered(self):
        self.release(rollout=100, revoked=True)

        decision = evaluate_agent_update_policy(self.machine, manual=True)

        self.assertFalse(decision.eligible)
        self.assertEqual(decision.reason_code, 'channel_no_release')

    def test_minimum_updater_blocks_incompatible_endpoint(self):
        self.release(rollout=100, minimum_updater_version='9.0.0.0')

        decision = evaluate_agent_update_policy(self.machine, manual=True)

        self.assertFalse(decision.eligible)
        self.assertEqual(decision.reason_code, 'minimum_updater_incompatible')

    def test_legacy_updater_requires_bootstrap_for_explicit_release_metadata(self):
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_DEVELOPMENT
        self.machine.update_policy = AgentMachine.UPDATE_POLICY_MANUAL
        self.machine.agent_version = '0.1.0.7'
        self.machine.save(update_fields=['update_channel', 'update_policy', 'agent_version'])
        release = self.release(
            version='0.1.1.0-rc28',
            channel=AgentRelease.CHANNEL_DEVELOPMENT,
            rollout=100,
            rollout_paused=False,
            status=AgentRelease.STATUS_PUBLISHED,
            minimum_updater_version='0.1.0.7',
        )

        decision = evaluate_agent_update_policy(self.machine, manual=True, explicit_release=release)

        self.assertFalse(decision.eligible)
        self.assertEqual(decision.reason_code, 'updater_bootstrap_required')
        self.assertTrue(update_agent_requires_bootstrap(self.machine, release))

    def test_group_restriction_blocks_endpoint_outside_group(self):
        group = AgentReleaseGroup.objects.get(slug='pilot')
        release = self.release(rollout=100)
        release.allowed_groups.add(group)

        decision = evaluate_agent_update_policy(self.machine, manual=True)

        self.assertFalse(decision.eligible)
        self.assertEqual(decision.reason_code, 'group_not_allowed')

    def test_endpoint_without_channel_uses_stable(self):
        AgentMachine.objects.filter(pk=self.machine.pk).update(update_channel='')
        self.machine.refresh_from_db()
        release = self.release(rollout=100)

        decision = evaluate_agent_update_policy(self.machine, manual=True)

        self.assertTrue(decision.eligible)
        self.assertEqual(decision.release, release)
        self.assertEqual(decision.channel, AgentMachine.UPDATE_CHANNEL_STABLE)

    def test_automatic_policy_creates_update_job_once(self):
        self.machine.update_policy = AgentMachine.UPDATE_POLICY_AUTOMATIC
        self.machine.auto_update_enabled = True
        self.machine.save(update_fields=['update_policy', 'auto_update_enabled'])
        release = self.release(rollout=100)

        first = self.client.get('/api/agent/update-policy/')
        second = self.client.get('/api/agent/update-policy/')

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(AgentJob.objects.filter(endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT).count(), 1)
        job = AgentJob.objects.get(endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT)
        self.assertEqual(job.agent_release, release)
        self.assertEqual(job.payload['target_version'], release.version)

    def test_manual_panel_update_avoids_duplicate_jobs(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-release', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        release = self.release(rollout=100)

        first = portal.post(reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}), {'action': 'update_agent', 'release_id': str(release.id)})
        second = portal.post(reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}), {'action': 'update_agent', 'release_id': str(release.id)})

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(AgentJob.objects.filter(endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT).count(), 1)

    def test_manual_update_allows_explicit_development_release_outside_rollout(self):
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_DEVELOPMENT
        self.machine.update_policy = AgentMachine.UPDATE_POLICY_MANUAL
        self.machine.auto_update_enabled = False
        self.machine.update_paused = False
        self.machine.agent_version = '0.1.0.7'
        self.machine.save(update_fields=['update_channel', 'update_policy', 'auto_update_enabled', 'update_paused', 'agent_version'])
        release = self.release(version='0.1.1.0-rc1', channel=AgentRelease.CHANNEL_DEVELOPMENT, rollout=0, minimum_updater_version='0.1.0.7')

        decision = evaluate_agent_update_policy(self.machine, manual=True, explicit_release=release)

        self.assertTrue(decision.eligible, decision.reason_code)
        self.assertEqual(decision.release, release)

    def test_manual_update_allows_explicit_release_outside_rollout(self):
        release = self.release(rollout=0)

        decision = evaluate_agent_update_policy(self.machine, manual=True, explicit_release=release)

        self.assertTrue(decision.eligible, decision.reason_code)
        self.assertEqual(decision.release, release)

    def test_automatic_rollout_zero_blocks_release(self):
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_DEVELOPMENT
        self.machine.update_policy = AgentMachine.UPDATE_POLICY_AUTOMATIC
        self.machine.auto_update_enabled = True
        self.machine.agent_version = '0.1.0.7'
        self.machine.save(update_fields=['update_channel', 'update_policy', 'auto_update_enabled', 'agent_version'])
        self.release(version='0.1.1.0-rc1', channel=AgentRelease.CHANNEL_DEVELOPMENT, rollout=0, minimum_updater_version='0.1.0.7')

        response = self.client.get('/api/agent/update-policy/')

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['update_available'])
        self.assertEqual(response.json()['reason_code'], 'rollout_not_selected')
        self.assertEqual(AgentJob.objects.filter(endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT).count(), 0)

    def test_manual_update_blocks_explicit_paused_release(self):
        release = self.release(rollout=0, rollout_paused=True, status=AgentRelease.STATUS_PAUSED)

        decision = evaluate_agent_update_policy(self.machine, manual=True, explicit_release=release)

        self.assertFalse(decision.eligible)
        self.assertEqual(decision.reason_code, 'release_paused')
        self.assertEqual(decision.release, release)

    def test_manual_update_blocks_explicit_superseded_release(self):
        release = self.release(rollout=100, status=AgentRelease.STATUS_SUPERSEDED)

        decision = evaluate_agent_update_policy(self.machine, manual=True, explicit_release=release)

        self.assertFalse(decision.eligible)
        self.assertEqual(decision.reason_code, 'release_not_available')

    def test_manual_update_blocks_explicit_revoked_release(self):
        release = self.release(rollout=0, revoked=True)

        decision = evaluate_agent_update_policy(self.machine, manual=True, explicit_release=release)

        self.assertFalse(decision.eligible)
        self.assertEqual(decision.reason_code, 'release_revoked')

    def test_manual_panel_update_allows_paused_explicit_release(self):
        user = get_user_model().objects.create_user(username='tech-paused-release', is_staff=True)
        portal = self.authorized_portal(user)
        release = self.release(rollout=100, rollout_paused=True, status=AgentRelease.STATUS_PAUSED)

        response = portal.post(
            reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}),
            {'action': 'update_agent', 'release_id': str(release.id)},
        )

        self.assertEqual(response.status_code, 201)
        self.assertTrue(AgentJob.objects.filter(endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT).exists())

    def test_manual_panel_update_allows_explicit_release_outside_rollout(self):
        user = get_user_model().objects.create_user(username='tech-zero-rollout', is_staff=True)
        portal = self.authorized_portal(user)
        release = self.release(rollout=0)

        response = portal.post(
            reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}),
            {'action': 'update_agent', 'release_id': str(release.id)},
        )

        self.assertEqual(response.status_code, 201)
        job = AgentJob.objects.get(endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT)
        self.assertEqual(job.status, AgentJob.STATUS_QUEUED)
        self.assertEqual(job.agent_release_id, release.pk)

    def test_manual_panel_update_blocks_paused_endpoint(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-paused', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        self.machine.update_paused = True
        self.machine.save(update_fields=['update_paused'])
        release = self.release(rollout=0)

        response = portal.post(reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}), {'action': 'update_agent', 'release_id': str(release.id)})

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['reason_code'], 'endpoint_paused')
        self.assertEqual(AgentJob.objects.filter(endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT).count(), 0)

    def test_manual_update_without_explicit_release_keeps_endpoint_channel(self):
        self.release(version='0.1.1.0-rc1', channel=AgentRelease.CHANNEL_DEVELOPMENT, rollout=0)

        decision = evaluate_agent_update_policy(self.machine, manual=True)

        self.assertFalse(decision.eligible)
        self.assertEqual(decision.reason_code, 'channel_no_release')

    def test_manual_panel_update_without_release_id_does_not_use_paused_release(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-no-release-id', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_DEVELOPMENT
        self.machine.agent_version = '0.1.1.0-rc2'
        self.machine.save(update_fields=['update_channel', 'agent_version'])
        self.release(
            version='0.1.1.0-rc3',
            channel=AgentRelease.CHANNEL_DEVELOPMENT,
            rollout=0,
            rollout_paused=True,
            status=AgentRelease.STATUS_PAUSED,
            minimum_updater_version='0.1.0.7',
        )

        response = portal.post(reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}), {'action': 'update_agent'})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'explicit_release_required')
        self.assertEqual(AgentJob.objects.filter(endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT).count(), 0)

    def test_manual_panel_update_uses_explicit_release_and_persists_metadata(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-explicit', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_DEVELOPMENT
        self.machine.agent_version = '0.1.1.0-rc6'
        self.machine.save(update_fields=['update_channel', 'agent_version'])
        release = self.release(
            version='0.1.1.0-rc7',
            channel=AgentRelease.CHANNEL_DEVELOPMENT,
            rollout=100,
            rollout_paused=False,
            status=AgentRelease.STATUS_PUBLISHED,
            minimum_updater_version='0.1.0.7',
            manifest_url='https://nightowl.controlsul.com.br/downloads/nightowl-agent/releases/0.1.1.0-rc7/release-manifest.json',
            manifest_sha256='b' * 64,
            signature_url='https://nightowl.controlsul.com.br/downloads/nightowl-agent/releases/0.1.1.0-rc7/release-manifest.sig',
            signature_sha256='c' * 64,
            signature_key_id='nightowl-release-2026-01',
            signature_valid=True,
            legacy_unsigned=False,
        )

        response = portal.post(reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}), {'action': 'update_agent', 'release_id': str(release.id)})

        self.assertEqual(response.status_code, 201)
        job = AgentJob.objects.get(endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT)
        self.assertEqual(job.agent_release, release)
        self.assertEqual(job.payload['target_version'], '0.1.1.0-rc7')
        self.assertEqual(job.payload['release_id'], str(release.id))
        self.assertEqual(job.payload['package_url'], release.package_url)
        self.assertEqual(job.payload['checksum_url'], release.checksum_url)
        self.assertEqual(job.payload['sha256'], release.sha256)
        self.assertEqual(job.payload['size'], release.size)
        self.assertEqual(job.payload['minimum_updater_version'], release.minimum_updater_version)
        self.assertEqual(job.payload['channel'], release.channel)
        self.assertEqual(job.payload['source'], 'manual_panel')
        self.assertEqual(job.payload['source_channel'], release.source_channel)
        self.assertEqual(job.payload['policy_channel'], release.channel)
        self.assertNotIn('policy_channel', agent_job_parameters(job))
        self.assertEqual(job.payload['policy_reason'], 'eligible')
        self.assertEqual(job.payload['manifest_url'], release.manifest_url)
        self.assertEqual(job.payload['manifest_sha256'], release.manifest_sha256)
        self.assertEqual(job.payload['signature_url'], release.signature_url)
        self.assertEqual(job.payload['signature_sha256'], release.signature_sha256)
        self.assertEqual(job.payload['signature_key_id'], release.signature_key_id)
        self.assertTrue(job.payload['signature_valid'])
        self.assertFalse(job.payload['legacy_unsigned'])
        self.assertEqual(job.timeout_seconds, 900)
        self.assertIsNotNone(job.expires_at)

    def test_manual_panel_update_rc5_to_rc6_requires_bootstrap(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-rc5-bootstrap', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_DEVELOPMENT
        self.machine.agent_version = '0.1.1.0-rc5'
        self.machine.save(update_fields=['update_channel', 'agent_version'])
        release = self.release(
            version='0.1.1.0-rc6',
            channel=AgentRelease.CHANNEL_DEVELOPMENT,
            rollout=100,
            rollout_paused=False,
            status=AgentRelease.STATUS_PUBLISHED,
            minimum_updater_version='0.1.0.7',
            manifest_url='https://nightowl.controlsul.com.br/downloads/nightowl-agent/releases/0.1.1.0-rc6/release-manifest.json',
            manifest_sha256='b' * 64,
            signature_url='https://nightowl.controlsul.com.br/downloads/nightowl-agent/releases/0.1.1.0-rc6/release-manifest.sig',
            signature_sha256='c' * 64,
            signature_key_id='nightowl-release-2026-01',
            signature_valid=True,
            legacy_unsigned=False,
        )

        response = portal.post(reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}), {'action': 'update_agent', 'release_id': str(release.id)})

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['reason_code'], 'updater_bootstrap_required')
        self.assertEqual(AgentJob.objects.filter(endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT).count(), 0)

    def test_update_payload_rc6_to_rc7_contains_signature_fields(self):
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_DEVELOPMENT
        self.machine.agent_version = '0.1.1.0-rc6'
        self.machine.save(update_fields=['update_channel', 'agent_version'])
        release = self.release(
            version='0.1.1.0-rc7',
            channel=AgentRelease.CHANNEL_DEVELOPMENT,
            rollout=0,
            rollout_paused=True,
            status=AgentRelease.STATUS_PAUSED,
            minimum_updater_version='0.1.0.7',
            manifest_url='https://nightowl.controlsul.com.br/downloads/nightowl-agent/releases/0.1.1.0-rc7/release-manifest.json',
            manifest_sha256='d' * 64,
            signature_url='https://nightowl.controlsul.com.br/downloads/nightowl-agent/releases/0.1.1.0-rc7/release-manifest.sig',
            signature_sha256='e' * 64,
            signature_key_id='nightowl-release-2026-01',
            signature_valid=True,
            legacy_unsigned=False,
        )
        decision = evaluate_agent_update_policy(self.machine, manual=True, explicit_release=release)

        payload = build_update_agent_job_payload(self.machine, decision, source='manual_panel', manual_explicit=True)

        self.assertEqual(payload['target_version'], '0.1.1.0-rc7')
        self.assertEqual(payload['manifest_url'], release.manifest_url)
        self.assertEqual(payload['manifest_sha256'], release.manifest_sha256)
        self.assertEqual(payload['signature_url'], release.signature_url)
        self.assertEqual(payload['signature_sha256'], release.signature_sha256)
        self.assertEqual(payload['signature_key_id'], release.signature_key_id)
        self.assertTrue(payload['signature_valid'])
        self.assertFalse(payload['legacy_unsigned'])

    def test_promoted_release_update_payload_separates_artifact_and_policy_channels(self):
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_PILOT
        self.machine.save(update_fields=['update_channel'])
        release = self.release(
            version='0.1.1.0-rc40', channel=AgentRelease.CHANNEL_PILOT,
            source_channel=AgentRelease.CHANNEL_DEVELOPMENT,
        )
        decision = evaluate_agent_update_policy(self.machine, manual=True, explicit_release=release)
        payload = build_update_agent_job_payload(self.machine, decision)

        self.assertEqual(decision.channel, AgentMachine.UPDATE_CHANNEL_PILOT)
        self.assertEqual(payload['channel'], AgentRelease.CHANNEL_DEVELOPMENT)
        self.assertEqual(payload['source_channel'], AgentRelease.CHANNEL_DEVELOPMENT)
        self.assertEqual(payload['policy_channel'], AgentRelease.CHANNEL_PILOT)
        wire_job = AgentJob(job_type=AgentJob.TYPE_UPDATE_AGENT, payload=payload)
        wire_payload = agent_job_parameters(wire_job)
        self.assertEqual(wire_payload['channel'], AgentRelease.CHANNEL_DEVELOPMENT)
        self.assertEqual(wire_payload['source_channel'], AgentRelease.CHANNEL_DEVELOPMENT)
        self.assertNotIn('policy_channel', wire_payload)

    def test_non_promoted_release_update_payload_uses_same_artifact_and_policy_channel(self):
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_PILOT
        self.machine.save(update_fields=['update_channel'])
        release = self.release(
            version='0.1.1.0-rc40', channel=AgentRelease.CHANNEL_PILOT,
            source_channel=AgentRelease.CHANNEL_PILOT,
        )
        decision = evaluate_agent_update_policy(self.machine, manual=True, explicit_release=release)
        payload = build_update_agent_job_payload(self.machine, decision)

        self.assertEqual(payload['channel'], AgentRelease.CHANNEL_PILOT)
        self.assertEqual(payload['source_channel'], AgentRelease.CHANNEL_PILOT)
        self.assertEqual(payload['policy_channel'], AgentRelease.CHANNEL_PILOT)

    def test_historical_empty_source_channel_falls_back_to_valid_release_channel(self):
        release = self.release(source_channel='')
        AgentRelease.objects.filter(pk=release.pk).update(source_channel='')
        release.refresh_from_db()
        self.assertEqual(agent_release_artifact_channel(release), AgentRelease.CHANNEL_STABLE)

    def test_invalid_source_channel_is_rejected(self):
        release = self.release()
        AgentRelease.objects.filter(pk=release.pk).update(source_channel='unexpected')
        release.refresh_from_db()
        with self.assertRaisesMessage(ValidationError, 'RELEASE_SOURCE_CHANNEL_INVALID'):
            agent_release_artifact_channel(release)

    def test_repair_payload_uses_promoted_release_artifact_channel(self):
        self.machine.agent_version = '0.1.1.0-rc40'
        self.machine.save(update_fields=['agent_version'])
        release = self.release(
            version='0.1.1.0-rc40', channel=AgentRelease.CHANNEL_PILOT,
            source_channel=AgentRelease.CHANNEL_DEVELOPMENT,
        )
        payload = build_repair_agent_job_payload(self.machine, release)
        self.assertEqual(payload['channel'], AgentRelease.CHANNEL_DEVELOPMENT)
        self.assertEqual(payload['source_channel'], AgentRelease.CHANNEL_DEVELOPMENT)
        self.assertEqual(payload['policy_channel'], AgentRelease.CHANNEL_PILOT)
        wire_payload = agent_job_parameters(AgentJob(job_type=AgentJob.TYPE_REPAIR_AGENT, payload=payload))
        self.assertEqual(wire_payload['channel'], AgentRelease.CHANNEL_DEVELOPMENT)
        self.assertNotIn('source_channel', wire_payload)
        self.assertNotIn('policy_channel', wire_payload)

    def test_legacy_bootstrap_payload_is_not_used_for_pilot_channel(self):
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_PILOT
        self.machine.is_pilot_endpoint = True
        self.machine.agent_version = '0.1.1.0-rc5'
        self.machine.save(update_fields=['update_channel', 'is_pilot_endpoint', 'agent_version'])
        self.machine.rollout_groups.add(AgentReleaseGroup.objects.get(slug='pilot'))
        release = self.release(
            version='0.1.1.0-rc6',
            channel=AgentRelease.CHANNEL_PILOT,
            rollout=0,
            rollout_paused=True,
            status=AgentRelease.STATUS_PAUSED,
            minimum_updater_version='0.1.0.7',
            manifest_url='https://nightowl.controlsul.com.br/downloads/nightowl-agent/releases/0.1.1.0-rc6/release-manifest.json',
            manifest_sha256='d' * 64,
            signature_url='https://nightowl.controlsul.com.br/downloads/nightowl-agent/releases/0.1.1.0-rc6/release-manifest.sig',
            signature_sha256='e' * 64,
            signature_key_id='nightowl-release-2026-01',
            signature_valid=True,
            legacy_unsigned=False,
        )
        decision = evaluate_agent_update_policy(self.machine, manual=True, explicit_release=release)

        payload = build_update_agent_job_payload(self.machine, decision, source='manual_panel', manual_explicit=True)

        self.assertIn('manifest_url', payload)
        self.assertIn('signature_key_id', payload)

    def test_manual_panel_update_rejects_same_version(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-same-version', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        self.machine.agent_version = '0.1.1.0-rc5'
        self.machine.save(update_fields=['agent_version'])
        release = self.release(version='0.1.1.0-rc5', minimum_updater_version='0.1.0.7')

        response = portal.post(
            reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}),
            {'action': 'update_agent', 'release_id': str(release.id)},
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['reason_code'], 'already_current')
        self.assertEqual(AgentJob.objects.filter(endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT).count(), 0)

    def test_manual_panel_update_rejects_downgrade_without_force(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-downgrade-block', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        self.machine.agent_version = '0.1.1.0-rc5'
        self.machine.save(update_fields=['agent_version'])
        release = self.release(version='0.1.1.0-rc4', minimum_updater_version='0.1.0.7')

        response = portal.post(
            reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}),
            {'action': 'update_agent', 'release_id': str(release.id), 'force': 'false'},
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['reason_code'], 'downgrade_requires_force')
        self.assertEqual(AgentJob.objects.filter(endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT).count(), 0)

    def test_manual_panel_update_allows_downgrade_with_explicit_force(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-downgrade-force', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        self.machine.agent_version = '0.1.1.0-rc5'
        self.machine.save(update_fields=['agent_version'])
        release = self.release(version='0.1.1.0-rc4', minimum_updater_version='0.1.0.7')

        response = portal.post(
            reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}),
            {'action': 'update_agent', 'release_id': str(release.id), 'force': 'true'},
        )

        self.assertEqual(response.status_code, 201)
        job = AgentJob.objects.get(endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT)
        self.assertEqual(job.agent_release, release)
        self.assertTrue(job.payload['force'])

    def test_manual_panel_update_rejects_invalid_release_id(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-invalid-release', password='pass', is_staff=True)
        portal = self.authorized_portal(user)

        response = portal.post(
            reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}),
            {'action': 'update_agent', 'release_id': str(uuid.uuid4())},
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['reason_code'], 'release_not_found')

    def test_manual_panel_update_allows_explicit_release_from_another_channel(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-channel-release', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_STABLE
        self.machine.agent_version = '0.1.0.7'
        self.machine.save(update_fields=['update_channel', 'agent_version'])
        release = self.release(
            version='0.1.1.0-rc1',
            channel=AgentRelease.CHANNEL_DEVELOPMENT,
            rollout=0,
            status=AgentRelease.STATUS_PAUSED,
            minimum_updater_version='0.1.0.7',
        )

        response = portal.post(
            reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}),
            {'action': 'update_agent', 'release_id': str(release.id)},
        )

        self.assertEqual(response.status_code, 201)
        self.assertTrue(AgentJob.objects.filter(endpoint=self.machine, job_type=AgentJob.TYPE_UPDATE_AGENT,
            agent_release=release).exists())

    def test_manual_panel_update_rejects_revoked_explicit_release(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-revoked-release', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        release = self.release(rollout=0, revoked=True)

        response = portal.post(
            reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}),
            {'action': 'update_agent', 'release_id': str(release.id)},
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['reason_code'], 'release_revoked')

    def test_endpoint_detail_exposes_manual_paused_release_option(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-release-options', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_DEVELOPMENT
        self.machine.agent_version = '0.1.1.0-rc2'
        self.machine.save(update_fields=['update_channel', 'agent_version'])
        release = self.release(
            version='0.1.1.0-rc3',
            channel=AgentRelease.CHANNEL_DEVELOPMENT,
            rollout=0,
            rollout_paused=True,
            status=AgentRelease.STATUS_PAUSED,
            minimum_updater_version='0.1.0.7',
        )

        response = portal.get(reverse('api-endpoint-detail', kwargs={'pk': str(self.machine.id)}))

        self.assertEqual(response.status_code, 200)
        options = response.json()['agent_update_releases']
        self.assertEqual(len(options), 1)
        self.assertEqual(options[0]['id'], str(release.id))
        self.assertEqual(options[0]['version'], '0.1.1.0-rc3')
        self.assertTrue(options[0]['eligible'])
        self.assertEqual(options[0]['reason_code'], 'eligible')
        self.assertEqual(options[0]['status'], AgentRelease.STATUS_PAUSED)
        self.assertTrue(options[0]['rollout_paused'])
        self.assertIn('released_at', options[0])
        self.assertIn('release_notes', options[0])
        self.assertTrue(options[0]['metadata_complete'])

    def test_endpoint_detail_orders_manual_releases_by_semantic_version(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-release-rc10-option', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_DEVELOPMENT
        self.machine.agent_version = '0.1.1.0-rc8'
        self.machine.save(update_fields=['update_channel', 'agent_version'])
        rc9 = self.release(
            version='0.1.1.0-rc9',
            channel=AgentRelease.CHANNEL_DEVELOPMENT,
            rollout=0,
            status=AgentRelease.STATUS_PAUSED,
            minimum_updater_version='0.1.0.7',
            released_at=timezone.now() + timedelta(minutes=2),
        )
        rc10 = self.release(
            version='0.1.1.0-rc10',
            channel=AgentRelease.CHANNEL_DEVELOPMENT,
            rollout=0,
            status=AgentRelease.STATUS_PAUSED,
            minimum_updater_version='0.1.0.7',
            released_at=timezone.now(),
        )
        revoked = self.release(
            version='0.1.1.0-rc11',
            channel=AgentRelease.CHANNEL_DEVELOPMENT,
            rollout=0,
            status=AgentRelease.STATUS_REVOKED,
            revoked=True,
            minimum_updater_version='0.1.0.7',
        )
        other_channel = self.release(
            version='0.1.2.0-rc1',
            channel=AgentRelease.CHANNEL_PILOT,
            rollout=0,
            status=AgentRelease.STATUS_PAUSED,
            minimum_updater_version='0.1.0.7',
        )

        response = portal.get(reverse('api-endpoint-detail', kwargs={'pk': str(self.machine.id)}))

        self.assertEqual(response.status_code, 200)
        options = response.json()['agent_update_releases']
        versions = [item['version'] for item in options]
        self.assertEqual(versions[:2], ['0.1.2.0-rc1', '0.1.1.0-rc10'])
        self.assertIn(rc10.version, versions)
        self.assertIn(rc9.version, versions)
        self.assertNotIn(revoked.version, versions)
        self.assertIn(other_channel.version, versions)
        self.assertEqual(options[0]['id'], str(other_channel.id))

    def test_endpoint_detail_exposes_latest_published_trust_bundle(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-trust-bundle-option', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        self.trust_bundle(bundle_version=1, published_at=timezone.now() + timedelta(minutes=1))
        latest = self.trust_bundle(bundle_version=2, bundle_sha256='f' * 64)

        response = portal.get(reverse('api-endpoint-detail', kwargs={'pk': str(self.machine.id)}))

        self.assertEqual(response.status_code, 200)
        bundle = response.json()['trusted_release_keys_bundle']
        self.assertEqual(bundle['id'], str(latest.id))
        self.assertEqual(bundle['bundle_version'], 2)
        self.assertEqual(bundle['root_key_id'], 'nightowl-trust-root-lab-2026-01')
        self.assertNotIn('public_key_xml', bundle)

    def test_manual_trust_key_sync_action_creates_job_for_endpoint(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-trust-sync', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        bundle = self.trust_bundle(bundle_version=1)

        response = portal.post(
            reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}),
            {'action': 'update_trusted_release_keys'},
        )

        self.assertEqual(response.status_code, 201)
        job = AgentJob.objects.get(id=response.json()['job']['id'])
        self.assertEqual(job.endpoint, self.machine)
        self.assertEqual(job.job_type, AgentJob.TYPE_UPDATE_TRUSTED_RELEASE_KEYS)
        self.assertEqual(job.payload['metadata_url'], bundle.metadata_url)
        self.assertEqual(job.payload['bundle_url'], bundle.bundle_url)
        self.assertEqual(job.payload['signature_url'], bundle.signature_url)
        self.assertEqual(job.payload['expected_root_key_id'], bundle.root_key_id)
        self.assertEqual(job.payload['expected_bundle_version'], bundle.bundle_version)
        self.assertEqual(job.payload['expected_sha256'], bundle.bundle_sha256)
        self.assertEqual(job.payload['source'], 'manual_panel')

    def test_manual_trust_key_sync_requires_published_bundle(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-trust-sync-missing', password='pass', is_staff=True)
        portal = self.authorized_portal(user)

        response = portal.post(
            reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}),
            {'action': 'update_trusted_release_keys'},
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['reason_code'], 'trust_bundle_not_found')

    def test_repair_payload_targets_installed_release(self):
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_DEVELOPMENT
        self.machine.agent_version = '0.1.1.0-rc19'
        self.machine.save(update_fields=['update_channel', 'agent_version'])
        release = self.release(
            version='0.1.1.0-rc19',
            channel=AgentRelease.CHANNEL_DEVELOPMENT,
            rollout=0,
            rollout_paused=True,
            status=AgentRelease.STATUS_PAUSED,
            minimum_updater_version='0.1.0.7',
        )

        payload = build_repair_agent_job_payload(self.machine, release)

        self.assertEqual(payload['operation'], 'repair')
        self.assertEqual(payload['release_id'], str(release.id))
        self.assertEqual(payload['target_version'], '0.1.1.0-rc19')
        self.assertEqual(payload['current_version'], '0.1.1.0-rc19')
        self.assertEqual(payload['channel'], AgentRelease.CHANNEL_DEVELOPMENT)
        self.assertEqual(payload['package_url'], release.package_url)
        self.assertEqual(payload['manifest_url'], release.manifest_url)
        self.assertEqual(payload['signature_key_id'], release.signature_key_id)
        self.assertFalse(payload['force'])
        self.assertFalse(payload['enrollment_allowed'])
        self.assertTrue(payload['identity_preservation_required'])

    def test_manual_repair_action_creates_job_for_installed_release(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-repair', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_DEVELOPMENT
        self.machine.agent_version = '0.1.1.0-rc19'
        self.machine.save(update_fields=['update_channel', 'agent_version'])
        release = self.release(
            version='0.1.1.0-rc19',
            channel=AgentRelease.CHANNEL_DEVELOPMENT,
            rollout=0,
            rollout_paused=True,
            status=AgentRelease.STATUS_PAUSED,
            minimum_updater_version='0.1.0.7',
        )

        response = portal.post(
            reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}),
            {'action': 'repair_agent'},
        )

        self.assertEqual(response.status_code, 201, response.content)
        job = AgentJob.objects.get(id=response.json()['job']['id'])
        self.assertEqual(job.job_type, AgentJob.TYPE_REPAIR_AGENT)
        self.assertEqual(job.agent_release, release)
        self.assertEqual(job.payload['operation'], 'repair')
        self.assertEqual(job.payload['target_version'], self.machine.agent_version)
        self.assertEqual(job.payload['current_version'], self.machine.agent_version)
        self.assertEqual(job.payload['release_id'], str(release.id))
        self.assertEqual(job.payload['source'], 'manual_panel')
        self.assertEqual(job.timeout_seconds, 900)

    def test_update_completion_updates_endpoint_version_before_repair_selection(self):
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_DEVELOPMENT
        self.machine.agent_version = '0.1.1.0-rc20'
        self.machine.save(update_fields=['update_channel', 'agent_version'])
        self.release(version='0.1.1.0-rc20', channel=AgentRelease.CHANNEL_DEVELOPMENT, rollout=0, status=AgentRelease.STATUS_PAUSED)
        rc21 = self.release(
            version='0.1.1.0-rc21',
            channel=AgentRelease.CHANNEL_DEVELOPMENT,
            rollout=0,
            status=AgentRelease.STATUS_PAUSED,
            minimum_updater_version='0.1.0.7',
        )
        update_job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_RUNNING,
            payload={'target_version': rc21.version},
        )

        response = self.client.post(
            '/api/agent/jobs/result/',
            data={
                'job_id': str(update_job.id),
                'status': 'completed',
                'exit_code': 0,
                'result': {
                    'type': 'update_agent',
                    'update_status': 'success',
                    'target_version': rc21.version,
                    'installed_version': rc21.version,
                    'active_version': rc21.version,
                    'health_check': {'confirmed': True},
                    'rollback_performed': False,
                },
            },
            content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )

        self.assertEqual(response.status_code, 200)
        self.machine.refresh_from_db()
        self.assertEqual(self.machine.agent_version, rc21.version)
        release = find_repair_agent_release(self.machine)
        payload = build_repair_agent_job_payload(self.machine, release)
        self.assertEqual(payload['target_version'], rc21.version)
        self.assertEqual(payload['current_version'], rc21.version)
        self.assertEqual(payload['release_id'], str(rc21.id))

    def test_manual_repair_requires_known_installed_release(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-repair-missing', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        self.machine.agent_version = '0.1.1.0-unknown'
        self.machine.save(update_fields=['agent_version'])

        response = portal.post(
            reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}),
            {'action': 'repair_agent'},
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['reason_code'], 'repair_release_not_found')

    def test_repair_action_blocks_when_update_lifecycle_job_active(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-repair-blocked', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_DEVELOPMENT
        self.machine.agent_version = '0.1.1.0-rc19'
        self.machine.save(update_fields=['update_channel', 'agent_version'])
        self.release(version='0.1.1.0-rc19', channel=AgentRelease.CHANNEL_DEVELOPMENT, rollout=0, status=AgentRelease.STATUS_PAUSED)
        AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_RUNNING,
            payload={'target_version': '0.1.1.0-rc20'},
        )

        response = portal.post(
            reverse('api-endpoint-job-create', kwargs={'pk': str(self.machine.id)}),
            {'action': 'repair_agent'},
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error'], 'agent_lifecycle_job_already_pending')

    def test_endpoint_detail_marks_downgrade_release_as_requires_force(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-release-downgrade-option', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        self.machine.agent_version = '0.1.1.0-rc5'
        self.machine.save(update_fields=['agent_version'])
        release = self.release(version='0.1.1.0-rc4', minimum_updater_version='0.1.0.7')

        response = portal.get(reverse('api-endpoint-detail', kwargs={'pk': str(self.machine.id)}))

        self.assertEqual(response.status_code, 200)
        options = response.json()['agent_update_releases']
        selected = next(item for item in options if item['id'] == str(release.id))
        self.assertFalse(selected['eligible'])
        self.assertTrue(selected['requires_force'])
        self.assertEqual(selected['reason_code'], 'downgrade_requires_force')
        self.assertTrue(selected['eligible_with_downgrade'])
        self.assertEqual(selected['downgrade_reason_code'], 'eligible')
        self.assertFalse(self.machine.jobs.exists())

    def test_endpoint_detail_reports_hard_blocks_that_force_does_not_remove(self):
        user = get_user_model().objects.create_user(username='tech-downgrade-blocks', is_staff=True)
        self.client = self.authorized_portal(user)
        self.machine.agent_version = '0.1.1.0-rc49'
        self.machine.save(update_fields=['agent_version'])
        blocked_releases = {
            'release_paused': self.release('0.1.1.0-rc48', status=AgentRelease.STATUS_PAUSED),
            'release_revoked': self.release('0.1.1.0-rc47', status=AgentRelease.STATUS_REVOKED, revoked=True),
            'release_not_available': self.release('0.1.1.0-rc46', status=AgentRelease.STATUS_SUPERSEDED),
            'minimum_updater_incompatible': self.release('0.1.1.0-rc45', minimum_updater_version='0.1.1.0-rc50'),
            'group_not_allowed': self.release('0.1.1.0-rc44', minimum_updater_version='0.1.1.0-rc6'),
        }
        blocked_releases['group_not_allowed'].allowed_groups.add(
            AgentReleaseGroup.objects.create(name='Other endpoints', slug='other-endpoints'),
        )
        wrong_channel = self.release('0.1.1.0-rc43', channel=AgentRelease.CHANNEL_DEVELOPMENT)
        response = self.client.get(reverse('api-endpoint-detail', kwargs={'pk': str(self.machine.id)}))
        self.assertEqual(response.status_code, 200)
        options = {item['id']: item for item in response.json()['agent_update_releases']}
        self.assertIn(str(wrong_channel.pk), options)
        for reason, release in blocked_releases.items():
            with self.subTest(reason=reason):
                if reason in {'release_revoked', 'release_not_available'}:
                    self.assertNotIn(str(release.pk), options)
                    continue
                item = options[str(release.pk)]
                self.assertTrue(item['requires_force'])
                self.assertFalse(item['eligible'])
                if reason in {'release_paused', 'group_not_allowed'}:
                    self.assertTrue(item['eligible_with_downgrade'])
                    self.assertEqual(item['downgrade_reason_code'], 'eligible')
                else:
                    self.assertFalse(item['eligible_with_downgrade'])
                    self.assertEqual(item['downgrade_reason_code'], reason)
        self.assertFalse(self.machine.jobs.exists())

    def test_endpoint_detail_reports_active_update_job(self):
        user_model = get_user_model()
        user = user_model.objects.create_user(username='tech-active-update', password='pass', is_staff=True)
        portal = self.authorized_portal(user)
        job = AgentJob.objects.create(
            endpoint=self.machine,
            job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_RUNNING,
            payload={'target_version': '0.1.1.0-rc5'},
        )

        response = portal.get(reverse('api-endpoint-detail', kwargs={'pk': str(self.machine.id)}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['active_update_job']['id'], str(job.id))

    def test_semver_prerelease_is_supported(self):
        self.assertIsNotNone(parse_semver('0.1.1.0-rc1'))
        self.assertEqual(compare_versions('0.1.1.0-rc1', '0.1.1.0'), -1)
        self.assertEqual(compare_versions('0.1.1.0-rc2', '0.1.1.0-rc1'), 1)
        self.assertEqual(compare_versions('0.1.1.0-rc1', '0.1.0.9'), 1)
        self.assertEqual(compare_versions('0.1.1.0-rc10', '0.1.1.0-rc9'), 1)
        self.assertEqual(compare_versions('0.1.1.0-rc11', '0.1.1.0-rc10'), 1)
        self.assertEqual(compare_versions('0.1.1.0-rc99', '0.1.1.0-rc11'), 1)
        self.assertEqual(compare_versions('0.1.1.0', '0.1.1.0-rc99'), 1)
        self.assertEqual(compare_versions('0.1.2.0-rc1', '0.1.1.0-rc99'), 1)
        self.assertEqual(
            sort_versions(['0.1.1.0-rc1', '0.1.1.0-rc10', '0.1.1.0-rc2', '0.1.1.0-rc99', '0.1.1.0-rc11', '0.1.1.0-rc9'], reverse=True),
            ['0.1.1.0-rc99', '0.1.1.0-rc11', '0.1.1.0-rc10', '0.1.1.0-rc9', '0.1.1.0-rc2', '0.1.1.0-rc1'],
        )
        self.assertEqual(
            normalize_agent_version('0.1.1.0-rc2+4cede41a96bc45baa85d3a30a17d44b1.36c72a1e5ed17b7cbfbb4515a6f9b549cfe1b2f8'),
            '0.1.1.0-rc2',
        )
        self.assertEqual(compare_versions('0.1.1.0-rc2+build.metadata', '0.1.1.0-rc1'), 1)

    def test_import_agent_release_creates_paused_development_release(self):
        manifest = {
            'version': '0.1.1.0-rc1',
            'packageUrl': 'https://nightowl.controlsul.com.br/downloads/nightowl-agent/releases/0.1.1.0-rc1/NightOwl.Agent.Windows.zip',
            'checksumUrl': 'https://nightowl.controlsul.com.br/downloads/nightowl-agent/releases/0.1.1.0-rc1/checksums.json',
            'sha256': 'b' * 64,
            'size': 123456,
            'minimum_updater_version': '0.1.0.7',
        }
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8') as handle:
            json.dump(manifest, handle)
            path = handle.name

        call_command('import_agent_release', '--agent-version', '0.1.1.0-rc1', '--channel', 'development', '--version-json', path)

        release = AgentRelease.objects.get(version='0.1.1.0-rc1')
        self.assertEqual(release.channel, AgentRelease.CHANNEL_DEVELOPMENT)
        self.assertEqual(release.status, AgentRelease.STATUS_PAUSED)
        self.assertTrue(release.rollout_paused)
        self.assertEqual(release.rollout_percentage, 0)
        self.assertEqual(AgentJob.objects.filter(job_type=AgentJob.TYPE_UPDATE_AGENT).count(), 0)


class AgentReleaseGovernanceTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.admin = user_model.objects.create_user(username='release-admin', password='pass', is_staff=True, is_superuser=True)
        self.machine = AgentMachine.objects.create(
            machine_id='gov-machine-001',
            hostname='CS-GOV-001',
            agent_token_hash='hash',
            agent_version='0.1.1.0-rc5',
            update_channel=AgentMachine.UPDATE_CHANNEL_DEVELOPMENT,
        )
        AgentReleaseSigningKey.objects.create(
            key_id='nightowl-release-2026-01',
            public_key_xml='<RSAKeyValue><Modulus>test</Modulus><Exponent>AQAB</Exponent></RSAKeyValue>',
            status=AgentReleaseSigningKey.STATUS_ACTIVE,
        )

    def release(self, version='0.1.1.0-rc6', channel=AgentRelease.CHANNEL_DEVELOPMENT, status=AgentRelease.STATUS_PUBLISHED, **kwargs):
        defaults = {
            'package_url': f'https://nightowl.controlsul.com.br/downloads/nightowl-agent/releases/{version}/NightOwl.Agent.Windows.zip',
            'checksum_url': f'https://nightowl.controlsul.com.br/downloads/nightowl-agent/releases/{version}/checksums.json',
            'manifest_url': f'https://nightowl.controlsul.com.br/downloads/nightowl-agent/releases/{version}/release-manifest.json',
            'signature_url': f'https://nightowl.controlsul.com.br/downloads/nightowl-agent/releases/{version}/release-manifest.sig',
            'sha256': 'c' * 64,
            'manifest_sha256': 'd' * 64,
            'signature_sha256': 'e' * 64,
            'signature_key_id': 'nightowl-release-2026-01',
            'signature_valid': True,
            'legacy_unsigned': False,
            'size': 1234,
            'minimum_updater_version': '0.1.0.7',
            'rollout_percentage': 0,
            'rollout_paused': True,
            'released_at': timezone.now(),
            'created_by': self.admin,
        }
        defaults.update(kwargs)
        return AgentRelease.objects.create(version=version, channel=channel, status=status, **defaults)

    def test_published_release_is_immutable_for_artifact_fields(self):
        release = self.release()
        release.sha256 = 'f' * 64
        with self.assertRaises(ValidationError):
            release.save()

    def test_same_hash_import_is_idempotent(self):
        release = self.release()
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8') as handle:
            json.dump({
                'version': release.version,
                'channel': release.source_channel,
                'initial_channel': release.source_channel,
                'packageUrl': release.package_url,
                'checksumUrl': release.checksum_url,
                'manifestUrl': release.manifest_url,
                'signatureUrl': release.signature_url,
                'sha256': release.sha256,
                'manifest_sha256': release.manifest_sha256,
                'signature_sha256': release.signature_sha256,
                'key_id': release.signature_key_id,
                'size': release.size,
                'minimum_updater_version': release.minimum_updater_version,
            }, handle)
            path = handle.name

        call_command('import_agent_release', '--agent-version', release.version, '--channel', release.channel, '--version-json', path)
        self.assertEqual(AgentRelease.objects.filter(version=release.version).count(), 1)

    def test_import_rejects_signed_artifact_channel_mismatch_before_writes(self):
        manifest = {
            'version': '0.1.1.0-rc40',
            'channel': 'development',
            'initial_channel': 'development',
            'key_id': 'synthetic-import-key',
            'signatureUrl': 'https://nightowl.controlsul.com.br/releases/rc40/release-manifest.sig',
        }
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8') as handle:
            json.dump(manifest, handle)
            path = handle.name

        with self.assertRaisesMessage(CommandError, 'version.json channel deve corresponder a --channel'):
            call_command('import_agent_release', '--agent-version', '0.1.1.0-rc40', '--channel', 'pilot', '--version-json', path)

        self.assertFalse(AgentRelease.objects.filter(version='0.1.1.0-rc40').exists())
        self.assertFalse(AgentReleaseSigningKey.objects.filter(key_id='synthetic-import-key').exists())

    def test_import_requires_channel_for_signed_artifact(self):
        manifest = {
            'version': '0.1.1.0-rc40',
            'key_id': 'synthetic-import-key',
        }
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8') as handle:
            json.dump(manifest, handle)
            path = handle.name

        with self.assertRaisesMessage(CommandError, 'version.json assinado deve declarar um channel valido'):
            call_command('import_agent_release', '--agent-version', '0.1.1.0-rc40', '--channel', 'development', '--version-json', path)

        self.assertFalse(AgentRelease.objects.filter(version='0.1.1.0-rc40').exists())
        self.assertFalse(AgentReleaseSigningKey.objects.filter(key_id='synthetic-import-key').exists())

    def test_import_rejects_initial_channel_mismatch(self):
        manifest = {
            'version': '0.1.1.0-rc40',
            'channel': 'development',
            'initial_channel': 'pilot',
        }
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8') as handle:
            json.dump(manifest, handle)
            path = handle.name

        with self.assertRaisesMessage(CommandError, 'version.json initial_channel deve corresponder a --channel'):
            call_command('import_agent_release', '--agent-version', '0.1.1.0-rc40', '--channel', 'development', '--version-json', path)

        self.assertFalse(AgentRelease.objects.filter(version='0.1.1.0-rc40').exists())

    def test_verify_agent_release_uses_agent_version_argument(self):
        release = self.release(version='0.1.1.0-rc6')
        call_command('verify_agent_release', '--agent-version', release.version, '--skip-remote')

    def test_different_hash_import_is_blocked(self):
        release = self.release()
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8') as handle:
            json.dump({
                'version': release.version,
                'packageUrl': release.package_url,
                'checksumUrl': release.checksum_url,
                'sha256': 'a' * 64,
                'size': release.size,
            }, handle)
            path = handle.name

        with self.assertRaises(Exception) as ctx:
            call_command('import_agent_release', '--agent-version', release.version, '--channel', release.channel, '--version-json', path)
        self.assertIn('RELEASE_IMMUTABILITY_VIOLATION', str(ctx.exception))

    def test_promote_development_to_pilot_and_pilot_to_stable(self):
        release = self.release()
        promote_agent_release(release, AgentRelease.CHANNEL_PILOT, self.admin, rollout_percentage=20, rollout_paused=True, approval_reason='Piloto inicial')
        release.refresh_from_db()
        self.assertEqual(release.channel, AgentRelease.CHANNEL_PILOT)
        self.assertEqual(release.source_channel, AgentRelease.CHANNEL_DEVELOPMENT)
        self.assertEqual(release.rollout_percentage, 20)
        promote_agent_release(
            release,
            AgentRelease.CHANNEL_STABLE,
            self.admin,
            rollout_percentage=5,
            rollout_paused=True,
            approval_reason='Aprovado para stable',
            allow_prerelease_stable=True,
        )
        release.refresh_from_db()
        self.assertEqual(release.channel, AgentRelease.CHANNEL_STABLE)
        self.assertEqual(release.source_channel, AgentRelease.CHANNEL_DEVELOPMENT)
        self.assertEqual(release.stable_approval_reason, 'Aprovado para stable')

    def test_prerelease_stable_requires_explicit_confirmation(self):
        release = self.release()
        promote_agent_release(release, AgentRelease.CHANNEL_PILOT, self.admin, rollout_percentage=20, rollout_paused=True, approval_reason='Piloto inicial')

        with self.assertRaises(ValidationError):
            promote_agent_release(release, AgentRelease.CHANNEL_STABLE, self.admin, rollout_percentage=5, rollout_paused=True, approval_reason='Aprovado para stable')

    def test_legacy_unsigned_cannot_be_promoted(self):
        release = self.release(version='0.1.1.0-legacy', signature_valid=False, legacy_unsigned=True, signature_key_id='', signature_url='', signature_sha256='')
        with self.assertRaises(ValidationError):
            promote_agent_release(release, AgentRelease.CHANNEL_PILOT, self.admin, rollout_percentage=10, rollout_paused=True, approval_reason='legacy pilot')

    def test_publish_requires_signature_policy_for_signed_release(self):
        release = self.release(status=AgentRelease.STATUS_DRAFT, signature_valid=False)
        with self.assertRaises(ValidationError):
            publish_agent_release(release, self.admin, 'publicacao sem assinatura')

    def test_publish_signed_draft_is_audited_and_idempotent(self):
        release = self.release(status=AgentRelease.STATUS_DRAFT, released_at=None)

        publish_agent_release(release, self.admin, 'publicacao rc6', rollout_percentage=0, rollout_paused=True)
        release.refresh_from_db()

        self.assertEqual(release.status, AgentRelease.STATUS_PAUSED)
        self.assertTrue(AgentReleaseAudit.objects.filter(release=release, action=AgentReleaseAudit.ACTION_PUBLISHED).exists())
        self.assertTrue(AuditEvent.objects.filter(event_type='release.published', metadata__release_id=str(release.id)).exists())

        publish_agent_release(release, self.admin, 'publicacao rc6 repetida', rollout_percentage=0, rollout_paused=True)
        self.assertEqual(AgentReleaseAudit.objects.filter(release=release, action=AgentReleaseAudit.ACTION_PUBLISHED).count(), 1)

    def test_revoked_signing_key_blocks_policy(self):
        AgentReleaseSigningKey.objects.filter(key_id='nightowl-release-2026-01').update(
            status=AgentReleaseSigningKey.STATUS_REVOKED,
            revoked_at=timezone.now(),
            revocation_reason='rotacao comprometida',
        )
        release = self.release(rollout_paused=False)

        decision = evaluate_agent_update_policy(self.machine, manual=True, explicit_release=release)

        self.assertFalse(decision.eligible)
        self.assertEqual(decision.reason_code, 'key_revoked')

    def test_unknown_signing_key_blocks_policy(self):
        release = self.release(signature_key_id='nightowl-unknown-key', rollout_paused=False)

        decision = evaluate_agent_update_policy(self.machine, manual=True, explicit_release=release)

        self.assertFalse(decision.eligible)
        self.assertEqual(decision.reason_code, 'key_unknown')

    def test_supersede_requires_reason_and_replacement(self):
        old = self.release(version='0.1.1.0-rc6')
        new = self.release(version='0.1.1.0-rc7')

        with self.assertRaises(ValidationError):
            supersede_agent_release(old, new, self.admin, '')

    def test_revoke_blocks_manual_update(self):
        release = self.release()
        revoke_agent_release(release, self.admin, 'Falha critica')
        release.refresh_from_db()
        decision = evaluate_agent_update_policy(self.machine, manual=True, explicit_release=release)
        self.assertFalse(decision.eligible)
        self.assertEqual(decision.reason_code, 'release_revoked')

    def test_revoke_cancels_not_started_jobs_for_release(self):
        release = self.release()
        job = AgentJob.objects.create(
            endpoint=self.machine,
            agent_release=release,
            job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_QUEUED,
            payload={'target_version': release.version},
        )

        revoke_agent_release(release, self.admin, 'Falha critica')
        job.refresh_from_db()

        self.assertEqual(job.status, AgentJob.STATUS_CANCELLED)
        self.assertEqual(job.error_code, 'RELEASE_REVOKED')

    def test_superseded_not_selected_automatically(self):
        old = self.release(version='0.1.1.0-rc6')
        new = self.release(version='0.1.1.0-rc7')
        supersede_agent_release(old, new, self.admin, 'RC7 substitui RC6')
        decision = evaluate_agent_update_policy(self.machine, manual=False)
        self.assertEqual(decision.release, new)

    def test_pilot_release_requires_pilot_endpoint(self):
        release = self.release(channel=AgentRelease.CHANNEL_PILOT)
        self.machine.update_channel = AgentMachine.UPDATE_CHANNEL_PILOT
        self.machine.is_pilot_endpoint = False
        self.machine.save(update_fields=['update_channel', 'is_pilot_endpoint'])
        blocked = evaluate_agent_update_policy(self.machine, manual=False, explicit_release=release)
        self.assertFalse(blocked.eligible)
        self.machine.is_pilot_endpoint = True
        self.machine.save(update_fields=['is_pilot_endpoint'])
        self.machine.rollout_groups.add(AgentReleaseGroup.objects.get(slug='pilot'))
        allowed = evaluate_agent_update_policy(self.machine, manual=True, explicit_release=release)
        self.assertNotEqual(allowed.reason_code, 'group_not_allowed')

    def test_rollout_bucket_is_deterministic(self):
        release = self.release()
        first = deterministic_rollout_bucket(self.machine, release)
        second = deterministic_rollout_bucket(self.machine, release)
        self.assertEqual(first, second)
        self.assertGreaterEqual(first, 0)
        self.assertLess(first, 100)

    def test_rollout_change_is_audited(self):
        release = self.release()

        change_agent_release_rollout(release, self.admin, 25, paused=False, reason='piloto ampliado')

        release.refresh_from_db()
        self.assertEqual(release.rollout_percentage, 25)
        self.assertEqual(release.status, AgentRelease.STATUS_PUBLISHED)
        self.assertTrue(AgentReleaseAudit.objects.filter(release=release, action=AgentReleaseAudit.ACTION_RESUMED).exists())
        self.assertTrue(AuditEvent.objects.filter(event_type='release.resumed', metadata__release_id=str(release.id)).exists())


class ImportAgentReleaseRootCommandTests(TestCase):
    public_xml = '<RSAKeyValue><Modulus>abc</Modulus><Exponent>AQAB</Exponent></RSAKeyValue>'
    other_public_xml = '<RSAKeyValue><Modulus>def</Modulus><Exponent>AQAB</Exponent></RSAKeyValue>'
    private_xml = '<RSAKeyValue><Modulus>abc</Modulus><Exponent>AQAB</Exponent><D>secret</D></RSAKeyValue>'

    def roots_file(self, roots, schema_version=1):
        handle = tempfile.NamedTemporaryFile('w', encoding='utf-8', suffix='.json', delete=False)
        with handle:
            json.dump({'schema_version': schema_version, 'roots': roots}, handle)
        return handle.name

    def root_item(self, **overrides):
        item = {
            'key_id': 'nightowl-trust-root-lab-2026-01',
            'algorithm': 'RSA-PSS-SHA256',
            'public_key_xml': self.public_xml,
            'status': 'active',
        }
        item.update(overrides)
        return item

    def call_import(self, path, root_key_id='nightowl-trust-root-lab-2026-01', **kwargs):
        output = StringIO()
        call_command(
            'import_agent_release_root',
            roots_file=path,
            root_key_id=root_key_id,
            stdout=output,
            **kwargs,
        )
        return output.getvalue()

    def test_import_valid_root(self):
        path = self.roots_file([self.root_item()])

        self.call_import(path)

        root = AgentReleaseRootKey.objects.get(root_key_id='nightowl-trust-root-lab-2026-01')
        self.assertEqual(root.status, AgentReleaseRootKey.STATUS_ACTIVE)
        self.assertEqual(root.algorithm, 'RSA-PSS-SHA256')
        self.assertEqual(root.public_key_xml, self.public_xml)
        self.assertTrue(AgentReleaseAudit.objects.filter(metadata__event_type='trust.root.imported').exists())

    def test_dry_run_does_not_create_root(self):
        path = self.roots_file([self.root_item()])

        output = self.call_import(path, dry_run=True)

        self.assertIn('DRY RUN', output)
        self.assertFalse(AgentReleaseRootKey.objects.exists())

    def test_reimport_identical_is_noop(self):
        path = self.roots_file([self.root_item()])
        self.call_import(path)

        output = self.call_import(path)

        self.assertIn('no-op idempotente', output)
        self.assertEqual(AgentReleaseRootKey.objects.count(), 1)

    def test_divergent_existing_root_is_blocked(self):
        AgentReleaseRootKey.objects.create(
            root_key_id='nightowl-trust-root-lab-2026-01',
            algorithm='RSA-PSS-SHA256',
            public_key_xml=self.other_public_xml,
            status=AgentReleaseRootKey.STATUS_ACTIVE,
        )
        path = self.roots_file([self.root_item()])

        with self.assertRaisesMessage(Exception, 'TRUST_ROOT_IMMUTABILITY_VIOLATION'):
            self.call_import(path)

    def test_private_parameters_are_blocked(self):
        path = self.roots_file([self.root_item(public_key_xml=self.private_xml)])

        with self.assertRaisesMessage(Exception, 'TRUST_ROOT_PRIVATE_PARAMETERS'):
            self.call_import(path)

    def test_invalid_algorithm_is_blocked(self):
        path = self.roots_file([self.root_item(algorithm='RSA-PKCS1-SHA256')])

        with self.assertRaisesMessage(Exception, 'TRUST_ROOT_ALGORITHM_INVALID'):
            self.call_import(path)

    def test_unknown_root_key_id_is_blocked(self):
        path = self.roots_file([self.root_item()])

        with self.assertRaisesMessage(Exception, 'TRUST_ROOT_NOT_FOUND'):
            self.call_import(path, root_key_id='missing-root')

    def test_revoked_root_does_not_return_to_active(self):
        AgentReleaseRootKey.objects.create(
            root_key_id='nightowl-trust-root-lab-2026-01',
            algorithm='RSA-PSS-SHA256',
            public_key_xml=self.public_xml,
            status=AgentReleaseRootKey.STATUS_REVOKED,
            revocation_reason='teste',
            revoked_at=timezone.now(),
        )
        path = self.roots_file([self.root_item()])

        with self.assertRaisesMessage(Exception, 'TRUST_ROOT_REVOKED'):
            self.call_import(path)

    def test_empty_file_is_blocked(self):
        handle = tempfile.NamedTemporaryFile('w', encoding='utf-8', suffix='.json', delete=False)
        with handle:
            handle.write('')

        with self.assertRaisesMessage(Exception, 'TRUST_ROOTS_FILE_EMPTY'):
            self.call_import(handle.name)

    def test_invalid_json_is_blocked(self):
        handle = tempfile.NamedTemporaryFile('w', encoding='utf-8', suffix='.json', delete=False)
        with handle:
            handle.write('{')

        with self.assertRaisesMessage(Exception, 'TRUST_ROOTS_FILE_INVALID'):
            self.call_import(handle.name)
