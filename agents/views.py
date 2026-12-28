import hashlib
import json
import logging
import re
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import authenticate
from django.core.exceptions import ValidationError
from django.core.cache import cache
from django.http import HttpResponse
from django.db import connection, models, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from .audit import create_audit_event, get_client_ip
from .authentication import authenticate_agent_token
from .job_progress import SENSITIVE_KEYS, sanitize_job_value
from .identity import (IdentityConflict, find_enrollment_machine, lock_identity_registry,
                       normalized_domain, normalized_hostname, normalized_machine_id,
                       preserve_serial_evidence, validate_runtime_identity)
from .lifecycle_jobs import agent_job_parameters
from .models import (
    AgentDeploymentToken,
    AgentEnrollmentLog,
    AgentEnrollmentToken,
    AgentReleaseTrustBundle,
    AgentRelease,
    AgentReleaseSigningKey,
    AgentJob,
    AgentJobResultReceipt,
    AgentJobResultReceiptProgression,
    AgentMachine,
    AgentLocalUninstallAuthorization,
    AgentManualValidationToken,
    AgentUninstallRequest,
    AuditEvent,
    InventorySnapshot,
    SAFE_DEPLOYMENT_FAILURE_CODES,
    hash_enrollment_token,
    hash_agent_token,
    hash_manual_validation_token,
)
from .rollout_models import AgentRolloutCampaign, AgentRolloutTarget, AgentRolloutWave
from config.authz import can_uninstall_agent
from .serializers import AgentEnrollmentSerializer, HeartbeatSerializer
from .services import (
    agent_release_artifact_channel,
    build_update_agent_job_payload,
    build_fqdn,
    evaluate_agent_update_policy,
    evaluate_agent_update_eligibility,
    record_agent_update_policy_evaluation,
    record_agent_operational_status,
    record_collection,
    record_heartbeat,
)
from .versioning import compare_versions, normalize_agent_version


logger = logging.getLogger(__name__)


RESULT_FINAL_STATUSES = {
    AgentJob.STATUS_COMPLETED,
    AgentJob.STATUS_FAILED,
    AgentJob.STATUS_EXPIRED,
    AgentJob.STATUS_CANCELLED,
    AgentJob.STATUS_TIMED_OUT,
    AgentJob.STATUS_DUPLICATE,
    AgentJob.STATUS_UNSUPPORTED,
    AgentJob.STATUS_INVALID_PARAMETERS,
    AgentJob.STATUS_INTERRUPTED,
    AgentJob.STATUS_ROLLED_BACK,
    AgentJob.STATUS_ROLLBACK_FAILED,
}


def _update_agent_dispatch_block_reason(job, endpoint, release, campaigns, waves, targets, now):
    """Fail closed unless the persisted update job still matches current policy."""
    payload = job.payload if isinstance(job.payload, dict) else {}
    source = payload.get('source')
    if job.endpoint_id != endpoint.pk:
        return 'endpoint_identity_mismatch'
    if source not in {'manual_panel', 'update_policy', 'rollout_campaign'}:
        return 'update_source_invalid'

    release_id = payload.get('release_id')
    try:
        parsed_release_id = uuid.UUID(str(release_id))
    except (ValueError, TypeError, AttributeError):
        return 'release_identity_missing'
    if release is None or parsed_release_id != release.pk:
        return 'release_identity_mismatch'
    if job.agent_release_id and job.agent_release_id != release.pk:
        return 'release_identity_mismatch'

    try:
        artifact_channel = agent_release_artifact_channel(release)
    except ValidationError:
        return 'release_contract_invalid'
    expected_contract = {
        'target_version': release.version,
        'channel': artifact_channel,
        'source_channel': artifact_channel,
        'policy_channel': release.channel,
        'package_url': release.package_url,
        'checksum_url': release.checksum_url,
        'sha256': release.sha256,
        'size': release.size,
        'minimum_updater_version': release.minimum_updater_version,
        'manifest_url': release.manifest_url,
        'manifest_sha256': release.manifest_sha256,
        'signature_url': release.signature_url,
        'signature_sha256': release.signature_sha256,
        'signature_key_id': release.signature_key_id,
        'signature_valid': release.signature_valid,
        'legacy_unsigned': release.legacy_unsigned,
        'mandatory': release.mandatory,
    }
    required_contract = {'target_version', 'channel', 'source_channel', 'policy_channel', 'package_url', 'sha256',
                         'size', 'signature_valid', 'legacy_unsigned', 'mandatory', 'force'}
    if not required_contract.issubset(payload) or any(payload.get(key) != value for key, value in expected_contract.items()):
        return 'release_contract_mismatch'
    if type(payload.get('force')) is not bool:
        return 'update_override_invalid'

    automatic_rollout = source == 'rollout_campaign'
    manual = source == 'manual_panel'
    manual_operator_authorized = False
    if manual:
        from django.contrib.auth import get_user_model
        from config.authz import has_homologated_operations_access
        actor = get_user_model().objects.filter(username=job.created_by, is_active=True).first()
        manual_operator_authorized = has_homologated_operations_access(actor)
        if not manual_operator_authorized:
            return 'manual_operator_unauthorized'
    if source == 'update_policy' and payload.get('force'):
        return 'update_override_invalid'
    if automatic_rollout:
        metadata = payload.get('rollout_metadata')
        if not isinstance(metadata, dict):
            return 'campaign_binding_missing'
        try:
            campaign_id = uuid.UUID(str(metadata.get('campaign_id')))
            wave_id = uuid.UUID(str(metadata.get('wave_id')))
            target_id = uuid.UUID(str(metadata.get('target_id')))
        except (ValueError, TypeError, AttributeError):
            return 'campaign_binding_invalid'
        campaign = campaigns.get(campaign_id)
        wave = waves.get(wave_id)
        target = targets.get(target_id)
        if not campaign or not wave or not target:
            return 'campaign_binding_missing'
        if campaign.release_snapshot.get('stable_desktop_profile'):
            from .stable_rollout import enabled as stable_enabled
            if campaign.release_snapshot.get('stable_coverage_origin_id'):
                from .stable_coverage import latest_stable_release_id
                if latest_stable_release_id() != release.pk:
                    return 'stable_catch_up_release_no_longer_applicable'
            if (campaign.state == 'paused' or wave.state == 'paused' or release.rollout_paused
                    or release.rollout_percentage != 100 or not stable_enabled(release.channel)
                    or not settings.NIGHTOWL_ROLLOUT_ORCHESTRATOR_ENABLED or not settings.NIGHTOWL_AUTOMATIC_ROLLOUT_ENABLED):
                if campaign.state != 'aborted' and wave.state != 'cancelled':
                    return 'stable_campaign_waiting'
        if (campaign.state != 'running' or campaign.release_id != release.pk
                or wave.campaign_id != campaign.pk or wave.state != 'running'
                or campaign.current_wave_id != wave.pk
                or target.campaign_id != campaign.pk or target.wave_id != wave.pk
                or target.endpoint_id != endpoint.pk or target.agent_job_id != job.pk
                or target.state != 'queued' or not target.eligibility_at_selection
                or job.correlation_id != str(target.pk)):
            return 'campaign_binding_mismatch'
        expected_metadata = {
            'campaign_id': str(campaign.pk), 'wave_id': str(wave.pk), 'wave_sequence': wave.sequence,
            'target_id': str(target.pk), 'cohort_hash': campaign.cohort_hash,
            'cohort_schema': campaign.cohort_schema,
        }
        if any(metadata.get(key) != value for key, value in expected_metadata.items()):
            return 'campaign_contract_mismatch'
        if payload.get('force'):
            return 'campaign_override_invalid'
    elif payload.get('rollout_metadata') is not None:
        return 'campaign_binding_unexpected'

    try:
        decision = evaluate_agent_update_eligibility(
            endpoint,
            now=now,
            manual=manual,
            for_agent=True,
            explicit_release=release,
            allow_downgrade=manual and payload.get('force') is True,
            manual_operator_authorized=manual_operator_authorized,
            automatic_rollout=automatic_rollout,
            campaign_selection=False,
            freshness_seconds=campaign.freshness_seconds if automatic_rollout else 900,
            exclude_job_id=job.pk,
        )
    except (ValidationError, ValueError, TypeError):
        return 'update_policy_invalid'
    return '' if decision.eligible else decision.reason_code

def _sanitize_agent_payload(payload, *, max_list_items=100):
    sanitized = sanitize_job_value(payload, max_list_items=max_list_items)
    return sanitized if isinstance(sanitized, dict) else {}


def _sanitize_agent_text(value):
    sanitized = sanitize_job_value(value or '')
    return sanitized if isinstance(sanitized, str) else ''


def _deployment_token_from_request(request):
    return (
        request.headers.get('X-NightOwl-Deployment-Token')
        or request.META.get('HTTP_X_NIGHTOWL_DEPLOYMENT_TOKEN')
        or ''
    ).strip()


def _bearer_token_from_request(request):
    authorization = request.headers.get('Authorization', '')
    parts = authorization.split()
    if len(parts) == 2 and parts[0] == 'Bearer':
        return parts[1]
    return ''


def _authenticated_bearer_machine(request):
    token = _bearer_token_from_request(request)
    if not token:
        return None, ''
    machine = AgentMachine.objects.filter(agent_token_hash=hash_agent_token(token), is_active=True).first()
    if machine is None:
        return None, ''
    return machine, token


def _identity_conflict_response(machine, error, source, request, http_status=status.HTTP_409_CONFLICT):
    create_audit_event(
        event_type='endpoint.identity_conflict', title='Identidade contraditoria rejeitada',
        severity=AuditEvent.SEVERITY_WARNING, actor_type=AuditEvent.ACTOR_AGENT,
        actor_name='NightOwlAgent', endpoint=machine,
        metadata={'source': source, 'code': error.code}, request=request,
    )
    return Response({'error': error.code, 'detail': 'Identidade nao comprovada; nenhuma alteracao de identidade foi aplicada.'}, status=http_status)


def _public_base_url(request):
    configured = getattr(settings, 'NIGHTOWL_PUBLIC_URL', '').strip().rstrip('/')
    if configured:
        return configured
    return request.build_absolute_uri('/').rstrip('/')


def _latest_published_trust_bundle():
    return AgentReleaseTrustBundle.objects.filter(
        status=AgentReleaseTrustBundle.STATUS_PUBLISHED,
    ).order_by('-bundle_version', '-published_at', '-created_at').first()


def _find_deployment_by_token(token_value):
    if not token_value.startswith('deploy_'):
        return None
    return AgentDeploymentToken.objects.select_related('release').filter(
        token_hash=hash_enrollment_token(token_value),
    ).first()


def _deployment_error(request, code, detail, http_status):
    create_audit_event(
        event_type='agent.deployment.bootstrap_failed',
        title='Bootstrap de deployment recusado',
        description=detail,
        severity=AuditEvent.SEVERITY_WARNING,
        actor_type=AuditEvent.ACTOR_SYSTEM,
        actor_name='deployment-bootstrap',
        metadata={'reason': code},
        request=request,
    )
    return Response({'error': code, 'detail': detail}, status=http_status)


def _generic_uninstall_auth_response(http_status=status.HTTP_403_FORBIDDEN):
    return Response(
        {'error': 'uninstall_authorization_failed', 'detail': 'Credenciais invalidas ou usuario sem permissao para desinstalar agentes.'},
        status=http_status,
    )


def _tray_uninstall_rate_key(request, machine_id, username):
    ip = get_client_ip(request) or 'unknown'
    return f'nightowl:tray-uninstall:{machine_id}:{ip}:{str(username or '').strip().casefold()[:120]}'


def _request_is_https(request):
    return (
        request.is_secure()
        or str(request.META.get('HTTP_X_FORWARDED_PROTO') or '').split(',')[0].strip().lower() == 'https'
    )


class AgentSelfUninstallAuthorizeView(APIView):
    authentication_classes = []
    permission_classes = []

    @transaction.atomic
    def post(self, request):
        payload = request.data if isinstance(request.data, dict) else {}
        machine_id = str(payload.get('machine_id') or '').strip()
        username = str(payload.get('username') or '').strip()
        password = str(payload.get('password') or '')
        if not _request_is_https(request) and not getattr(settings, 'DEBUG', False):
            return Response({'error': 'https_required', 'detail': 'Autorizacao de uninstall exige HTTPS.'}, status=status.HTTP_403_FORBIDDEN)
        machine = AgentMachine.objects.filter(machine_id=machine_id).first()
        if machine is None:
            create_audit_event(
                event_type='agent.uninstall.authorization_failed',
                title='Autorizacao local de uninstall negada',
                description='Machine ID desconhecido para autorizacao local de uninstall.',
                severity=AuditEvent.SEVERITY_SECURITY,
                actor_type=AuditEvent.ACTOR_SYSTEM,
                actor_name='NightOwl Tray',
                metadata={'reason': 'machine_not_found'},
                request=request,
            )
            return _generic_uninstall_auth_response()

        key = _tray_uninstall_rate_key(request, machine_id, username)
        attempts = int(cache.get(key) or 0)
        if attempts >= 5:
            return Response({'error': 'rate_limited', 'detail': 'Muitas tentativas. Tente novamente mais tarde.'}, status=status.HTTP_429_TOO_MANY_REQUESTS)

        user = authenticate(request, username=username, password=password)
        password = ''
        if not can_uninstall_agent(user):
            cache.set(key, attempts + 1, 15 * 60)
            create_audit_event(
                event_type='agent.uninstall.authorization_failed',
                title='Autorizacao local de uninstall negada',
                description='Credenciais invalidas ou permissao insuficiente para uninstall local.',
                severity=AuditEvent.SEVERITY_SECURITY,
                actor_type=AuditEvent.ACTOR_USER,
                actor_name=username[:150],
                endpoint=machine,
                metadata={'source': 'tray', 'reason': 'invalid_credentials_or_permission'},
                request=request,
            )
            return _generic_uninstall_auth_response()
        cache.delete(key)

        from .lifecycle_jobs import active_lifecycle_job, lock_lifecycle_endpoint
        machine = lock_lifecycle_endpoint(machine)
        active_request = machine.uninstall_requests.filter(
            status__in=[
                AgentUninstallRequest.STATUS_REQUESTED,
                AgentUninstallRequest.STATUS_WAITING_FOR_AGENT,
                AgentUninstallRequest.STATUS_DISPATCHED,
                AgentUninstallRequest.STATUS_RUNNING,
            ],
        ).order_by('-created_at').first()
        if active_request:
            return Response(
                {
                    'error': 'uninstall_already_active',
                    'detail': 'Ja existe uma desinstalacao ativa para este endpoint.',
                    'request_id': str(active_request.id),
                },
                status=status.HTTP_409_CONFLICT,
            )

        if active_lifecycle_job(machine):
            return Response({'error': 'lifecycle_job_active'}, status=status.HTTP_409_CONFLICT)
        now = timezone.now()
        uninstall_request = AgentUninstallRequest.objects.create(
            endpoint=machine,
            mode=AgentUninstallRequest.MODE_UNINSTALL,
            source=AgentUninstallRequest.SOURCE_TRAY,
            status=AgentUninstallRequest.STATUS_RUNNING,
            requested_by=user.get_username(),
            authorized_by=user.get_username(),
            authorized_at=now,
            expires_at=now + timedelta(minutes=5),
        )
        job = AgentJob.objects.create(
            endpoint=machine,
            job_type=AgentJob.TYPE_UNINSTALL_AGENT,
            status=AgentJob.STATUS_RUNNING,
            payload={
                'mode': 'uninstall',
                'source': 'tray',
                'timeout_seconds': 900,
            },
            created_by=user.get_username(),
            queued_at=now,
            dispatched_at=now,
            started_at=now,
            correlation_id=str(uuid.uuid4()),
            attempt=1,
            timeout_seconds=900,
            expires_at=uninstall_request.expires_at,
        )
        uninstall_request.agent_job = job
        uninstall_request.save(update_fields=['agent_job', 'updated_at'])
        authorization, token = AgentLocalUninstallAuthorization.create_with_token(
            endpoint=machine,
            uninstall_request=uninstall_request,
            authorized_by=user.get_username(),
            ttl=timedelta(minutes=5),
        )
        create_audit_event(
            event_type='agent.uninstall.authorized',
            title='Uninstall local autorizado',
            description=f'Desinstalacao local autorizada via Tray para {machine.hostname}.',
            severity=AuditEvent.SEVERITY_WARNING,
            actor_type=AuditEvent.ACTOR_USER,
            actor_name=user.get_username(),
            endpoint=machine,
            metadata={
                'request_id': str(uninstall_request.id),
                'job_id': str(job.id),
                'authorization_id': str(authorization.id),
                'source': 'tray',
                'ttl_seconds': 300,
            },
            request=request,
        )
        return Response(
            {
                'status': 'ok',
                'authorization_id': str(authorization.id),
                'uninstall_request_id': str(uninstall_request.id),
                'job_id': str(job.id),
                'authorization_token': token,
                'expires_at': authorization.expires_at.isoformat(),
                'consume_url': request.build_absolute_uri(reverse('agent-self-uninstall-consume')),
            },
            status=status.HTTP_201_CREATED,
        )


class AgentSelfUninstallConsumeView(APIView):
    authentication_classes = []
    permission_classes = []

    @transaction.atomic
    def post(self, request):
        payload = request.data if isinstance(request.data, dict) else {}
        machine_id = str(payload.get('machine_id') or '').strip()
        token = str(payload.get('authorization_token') or '').strip()
        authorization = AgentLocalUninstallAuthorization.objects.select_related('endpoint', 'uninstall_request').filter(
            token_hash=hash_enrollment_token(token),
        ).first()
        if (
            authorization is None
            or authorization.status != AgentLocalUninstallAuthorization.STATUS_ACTIVE
            or authorization.endpoint.machine_id != machine_id
        ):
            return Response({'error': 'authorization_invalid', 'detail': 'Autorizacao invalida.'}, status=status.HTTP_403_FORBIDDEN)
        if authorization.is_expired:
            authorization.status = AgentLocalUninstallAuthorization.STATUS_EXPIRED
            authorization.save(update_fields=['status'])
            return Response({'error': 'authorization_expired', 'detail': 'Autorizacao expirada.'}, status=status.HTTP_403_FORBIDDEN)
        authorization.consume()
        uninstall_request = authorization.uninstall_request
        if uninstall_request.status in {
            AgentUninstallRequest.STATUS_REQUESTED,
            AgentUninstallRequest.STATUS_WAITING_FOR_AGENT,
            AgentUninstallRequest.STATUS_DISPATCHED,
        }:
            uninstall_request.status = AgentUninstallRequest.STATUS_RUNNING
            uninstall_request.dispatched_at = uninstall_request.dispatched_at or timezone.now()
            uninstall_request.save(update_fields=['status', 'dispatched_at', 'updated_at'])
        create_audit_event(
            event_type='agent.uninstall.started',
            title='Uninstall local iniciado',
            description=f'Uninstaller local consumiu autorizacao para {authorization.endpoint.hostname}.',
            severity=AuditEvent.SEVERITY_WARNING,
            actor_type=AuditEvent.ACTOR_AGENT,
            actor_name='NightOwl Uninstaller',
            endpoint=authorization.endpoint,
            metadata={
                'request_id': str(authorization.uninstall_request_id),
                'job_id': str(uninstall_request.agent_job_id or ''),
                'authorization_id': str(authorization.id),
                'source': 'tray',
            },
            request=request,
        )
        return Response(
            {
                'status': 'ok',
                'uninstall_request_id': str(authorization.uninstall_request_id),
                'job_id': str(uninstall_request.agent_job_id or ''),
                'endpoint_id': str(authorization.endpoint_id),
            },
            status=status.HTTP_200_OK,
        )


def _validate_deployment_request(request):
    token_value = _deployment_token_from_request(request)
    if not token_value:
        return None, _deployment_error(request, 'deployment_token_required', 'Deployment token ausente.', status.HTTP_401_UNAUTHORIZED)
    deployment = _find_deployment_by_token(token_value)
    if deployment is None:
        return None, _deployment_error(request, 'deployment_token_invalid', 'Deployment token invalido.', status.HTTP_401_UNAUTHORIZED)
    if deployment.is_expired:
        if deployment.status != AgentDeploymentToken.STATUS_EXPIRED:
            deployment.status = AgentDeploymentToken.STATUS_EXPIRED
            deployment.save(update_fields=['status'])
        return None, _deployment_error(request, 'deployment_token_expired', 'Deployment token expirado.', status.HTTP_403_FORBIDDEN)
    if deployment.status not in {AgentDeploymentToken.STATUS_WAITING, AgentDeploymentToken.STATUS_INSTALLING}:
        return None, _deployment_error(request, 'deployment_token_used', 'Deployment token ja utilizado.', status.HTTP_403_FORBIDDEN)
    if deployment.is_used:
        return None, _deployment_error(request, 'deployment_token_used', 'Deployment token ja utilizado.', status.HTTP_403_FORBIDDEN)
    if deployment.platform != AgentDeploymentToken.PLATFORM_WINDOWS:
        return None, _deployment_error(request, 'deployment_platform_invalid', 'Deployment nao e valido para Windows.', status.HTTP_403_FORBIDDEN)
    return deployment, None


class AgentDeploymentBootstrapScriptView(APIView):
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        deployment, error = _validate_deployment_request(request)
        if error:
            return error
        script_path = settings.BASE_DIR / 'agents' / 'bootstrap' / 'nightowl_deployment_bootstrap.ps1'
        try:
            script = script_path.read_text(encoding='utf-8')
        except OSError:
            logger.exception('Deployment bootstrap script missing')
            return Response({'error': 'bootstrap_script_missing', 'detail': 'Bootstrap indisponivel.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        metadata_path = reverse('agent-deployment-metadata')
        public_base = getattr(settings, 'NIGHTOWL_PUBLIC_URL', '').strip().rstrip('/')
        metadata_url = f'{public_base}{metadata_path}' if public_base else request.build_absolute_uri(metadata_path)
        script = script.replace('__NIGHTOWL_DEPLOYMENT_METADATA_URL__', metadata_url)
        response = HttpResponse(script, content_type='text/plain; charset=utf-8')
        response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response['X-NightOwl-Deployment-Id'] = str(deployment.id)
        return response



class AgentDeploymentMetadataView(APIView):
    authentication_classes = []
    permission_classes = []

    @transaction.atomic
    def get(self, request):
        deployment, error = _validate_deployment_request(request)
        if error:
            return error
        release = deployment.release
        trust_bundle = _latest_published_trust_bundle()
        if trust_bundle is None:
            deployment.mark_failed('trust_bundle_missing', 'Nenhum trust bundle publicado.')
            return Response({'error': 'trust_bundle_missing', 'detail': 'Trust bundle indisponivel.'}, status=status.HTTP_409_CONFLICT)
        base_url = _public_base_url(request)
        if not base_url.lower().startswith('https://'):
            return Response({'error': 'https_required', 'detail': 'Bootstrap exige HTTPS.'}, status=status.HTTP_409_CONFLICT)
        if not release.package_url or not release.sha256 or not release.signature_url or not release.signature_sha256:
            deployment.mark_failed('release_metadata_incomplete', 'Release sem metadata assinada completa.')
            return Response({'error': 'release_metadata_incomplete', 'detail': 'Release sem metadata completa.'}, status=status.HTTP_409_CONFLICT)
        artifact_base = release.package_url.rsplit('/', 1)[0]
        installer_url = f'{artifact_base}/Install-NightOwlAgentDotNet.ps1'
        deployment.mark_installing()
        create_audit_event(
            event_type='agent.deployment.bootstrap_metadata',
            title='Metadata de deployment entregue',
            description=f'Deployment Windows para release {release.version} iniciado.',
            severity=AuditEvent.SEVERITY_INFO,
            actor_type=AuditEvent.ACTOR_SYSTEM,
            actor_name='deployment-bootstrap',
            metadata={
                'deployment_id': str(deployment.id),
                'release_id': str(release.id),
                'release_version': release.version,
                'platform': deployment.platform,
                'channel': deployment.channel,
                'token_prefix': deployment.prefix,
            },
            request=request,
        )
        return Response(
            {
                'deployment_id': str(deployment.id),
                'platform': deployment.platform,
                'channel': deployment.channel,
                'expires_at': deployment.expires_at.isoformat(),
                'manual_validation_required': bool(deployment.metadata.get('manual_validation_id')),
                'server_url': base_url,
                'completion_url': request.build_absolute_uri(reverse('agent-deployment-complete')),
                'release': {
                    'id': str(release.id),
                    'version': release.version,
                    'channel': release.channel,
                    'package_url': release.package_url,
                    'sha256': release.sha256,
                    'size': release.size,
                    'manifest_url': release.manifest_url,
                    'manifest_sha256': release.manifest_sha256,
                    'signature_url': release.signature_url,
                    'signature_sha256': release.signature_sha256,
                    'signature_key_id': release.signature_key_id,
                    'installer_url': installer_url,
                },
                'trusted_public_keys': {
                    'url': trust_bundle.bundle_url,
                    'sha256': trust_bundle.bundle_sha256,
                    'bundle_version': trust_bundle.bundle_version,
                    'root_key_id': trust_bundle.root_key_id,
                },
            }
        )


class AgentDeploymentCompleteView(APIView):
    authentication_classes = []
    permission_classes = []

    @transaction.atomic
    def post(self, request):
        payload = request.data if isinstance(request.data, dict) else {}
        deployment_id = str(payload.get('deployment_id') or '').strip()
        machine_id = str(payload.get('machine_id') or '').strip()
        status_value = str(payload.get('status') or '').strip().lower()
        release_version = str(payload.get('version') or '').strip()
        service_status = str(payload.get('service_status') or '').strip()
        health_check = bool(payload.get('health_check_confirmed') or payload.get('health_check'))

        deployment = AgentDeploymentToken.objects.select_for_update().select_related('release').filter(pk=deployment_id).first()
        if deployment is None:
            return Response({'error': 'deployment_not_found', 'detail': 'Deployment nao encontrado.'}, status=status.HTTP_404_NOT_FOUND)
        if deployment.metadata.get('remote_install_job_id'):
            return Response({'error': 'remote_install_confirmation_required'}, status=status.HTTP_409_CONFLICT)

        machine = None
        try:
            machine = authenticate_agent_token(request)
        except Exception:
            token_value = _deployment_token_from_request(request)
            if token_value and deployment.token_matches(token_value) and not deployment.is_expired and deployment.status == AgentDeploymentToken.STATUS_INSTALLING:
                machine = deployment.endpoint
        if machine is None:
            create_audit_event(
                event_type='agent.deployment.confirmation_failed',
                title='Confirmacao de deployment negada',
                description='Deployment tentou finalizar sem credencial valida do agente.',
                severity=AuditEvent.SEVERITY_WARNING,
                actor_type=AuditEvent.ACTOR_SYSTEM,
                actor_name='deployment-bootstrap',
                metadata={'deployment_id': str(deployment.id), 'reason': 'invalid_agent_token'},
                request=request,
            )
            return Response({'error': 'invalid_agent_token', 'detail': 'Credencial do agente invalida.'}, status=status.HTTP_403_FORBIDDEN)

        if deployment.endpoint_id and deployment.endpoint_id != machine.id:
            return Response({'error': 'deployment_machine_mismatch', 'detail': 'Deployment vinculado a outro endpoint.'}, status=status.HTTP_409_CONFLICT)
        if machine_id and machine.machine_id and machine.machine_id != machine_id:
            return Response({'error': 'deployment_machine_mismatch', 'detail': 'Machine ID divergente.'}, status=status.HTTP_409_CONFLICT)

        if status_value == 'failed':
            deployment.endpoint = machine
            reported_code = str(payload.get('error_code') or '').strip().upper()
            error_code = reported_code if reported_code in SAFE_DEPLOYMENT_FAILURE_CODES else 'BOOTSTRAP_FAILED'
            deployment.mark_failed(error_code, 'Bootstrap reportou falha; consulte o codigo e os logs locais do instalador.')
            create_audit_event(
                event_type='agent.deployment.failed',
                title='Deployment de agente falhou',
                description=f'Deployment Windows falhou em {machine.hostname}.',
                severity=AuditEvent.SEVERITY_WARNING,
                actor_type=AuditEvent.ACTOR_AGENT,
                actor_name='NightOwl deployment bootstrap',
                endpoint=machine,
                metadata={
                    'deployment_id': str(deployment.id),
                    'release_id': str(deployment.release_id),
                    'release_version': deployment.release.version,
                    'error_code': deployment.failure_code,
                },
                request=request,
            )
            return Response({'status': 'failed', 'deployment_id': str(deployment.id)})

        if status_value not in ('completed', 'pending'):
            return Response({'error': 'invalid_status', 'detail': 'Status de deployment invalido.'}, status=status.HTTP_400_BAD_REQUEST)
        if release_version != deployment.release.version:
            return Response({'error': 'release_mismatch', 'detail': 'Release confirmada diverge do deployment.'}, status=status.HTTP_409_CONFLICT)
        if service_status.lower() != 'running' or not health_check:
            return Response({'error': 'health_not_confirmed', 'detail': 'Servico/health check nao confirmados.'}, status=status.HTTP_409_CONFLICT)

        heartbeat = InventorySnapshot.objects.filter(
            machine=machine, received_at__gt=deployment.installing_at,
            raw_payload__snapshot_source='heartbeat', raw_payload__machine_id=machine.machine_id,
            raw_payload__agent_version=deployment.release.version,
        ).order_by('received_at', 'pk').first() if machine.machine_id and deployment.installing_at else None
        if deployment.status == AgentDeploymentToken.STATUS_COMPLETED:
            if deployment.endpoint_id == machine.id:
                if not heartbeat:
                    return Response({'error': 'heartbeat_not_confirmed'}, status=status.HTTP_409_CONFLICT)
                mark_machine_installed_from_deployment(machine, deployment)
                return Response({'status': 'completed', 'deployment_id': str(deployment.id), 'idempotent': True})
            return Response({'error': 'deployment_machine_mismatch', 'detail': 'Deployment concluido para outro endpoint.'}, status=status.HTTP_409_CONFLICT)

        if deployment.status != AgentDeploymentToken.STATUS_INSTALLING or deployment.is_expired or not deployment.installing_at:
            return Response({'error': 'deployment_not_active'}, status=status.HTTP_409_CONFLICT)
        if not heartbeat:
            deployment.endpoint = machine
            deployment.metadata = {**(deployment.metadata or {}), 'reported_service_status': 'Running',
                'communication_status': 'heartbeat_timeout' if status_value == 'pending' else 'awaiting_heartbeat'}
            deployment.save(update_fields=['endpoint', 'metadata'])
            return Response({'status': 'pending' if status_value == 'pending' else 'awaiting_heartbeat', 'deployment_id': str(deployment.id)}, status=status.HTTP_202_ACCEPTED)

        deployment.mark_completed(machine)
        deployment.metadata = {
            **(deployment.metadata or {}),
            'reported_service_status': 'Running',
            'communication_status': 'operational',
            'heartbeat_snapshot_id': str(heartbeat.pk),
        }
        deployment.save(update_fields=['metadata'])
        mark_machine_installed_from_deployment(machine, deployment)
        create_audit_event(
            event_type='agent.deployment.completed',
            title='Deployment de agente concluido',
            description=f'Deployment Windows concluido em {machine.hostname}.',
            severity=AuditEvent.SEVERITY_SUCCESS,
            actor_type=AuditEvent.ACTOR_AGENT,
            actor_name='NightOwl deployment bootstrap',
            endpoint=machine,
            metadata={
                'deployment_id': str(deployment.id),
                'release_id': str(deployment.release_id),
                'release_version': deployment.release.version,
                'platform': deployment.platform,
                'channel': deployment.channel,
            },
            request=request,
        )
        return Response({'status': 'completed', 'deployment_id': str(deployment.id)})


def mark_machine_installed_from_deployment(machine, deployment):
    if not machine or not deployment or not deployment.release:
        return
    has_confirming_heartbeat = bool(
        machine.machine_id
        and AgentMachine.objects.filter(machine_id__iexact=machine.machine_id).count() == 1
        and InventorySnapshot.objects.filter(
            machine=machine,
            received_at__gte=(deployment.used_at if (deployment.metadata or {}).get('remote_install_job_id') else deployment.installing_at) or deployment.used_at or deployment.created_at,
            raw_payload__snapshot_source='heartbeat',
            raw_payload__machine_id=machine.machine_id,
            raw_payload__agent_version=deployment.release.version,
        ).exists()
    )
    machine.status = AgentMachine.STATUS_ONLINE if has_confirming_heartbeat else AgentMachine.STATUS_UNKNOWN
    machine.agent_version = deployment.release.version
    machine.last_installed_agent_version = deployment.release.version
    machine.agent_lifecycle_status = 'installed'
    machine.agent_uninstalled_at = None
    machine.agent_uninstalled_by = ''
    machine.agent_uninstall_source = ''
    machine.save(update_fields=[
        'status',
        'agent_version',
        'last_installed_agent_version',
        'agent_lifecycle_status',
        'agent_uninstalled_at',
        'agent_uninstalled_by',
        'agent_uninstall_source',
        'updated_at',
    ])


@transaction.atomic
def reconcile_pending_deployment_heartbeat(machine, snapshot):
    """Complete only a locally confirmed, current and unexpired deployment."""
    raw = snapshot.raw_payload if isinstance(snapshot.raw_payload, dict) else {}
    if (raw.get('snapshot_source') != 'heartbeat' or not machine.machine_id or
            raw.get('machine_id') != machine.machine_id):
        return
    candidates = AgentDeploymentToken.objects.select_for_update().select_related('release').filter(
        endpoint=machine, status=AgentDeploymentToken.STATUS_INSTALLING,
        expires_at__gt=timezone.now(), installing_at__lt=snapshot.received_at,
    ).order_by('-created_at', '-pk')
    for deployment in candidates:
        metadata = deployment.metadata or {}
        if (metadata.get('remote_install_job_id') or metadata.get('reported_service_status') != 'Running' or
                metadata.get('communication_status') not in ('awaiting_heartbeat', 'heartbeat_timeout') or
                raw.get('agent_version') != deployment.release.version):
            continue
        if AgentDeploymentToken.objects.filter(endpoint=machine, created_at__gt=deployment.created_at).exists():
            continue
        deployment.mark_completed(machine)
        deployment.metadata = {**metadata, 'communication_status': 'operational', 'heartbeat_snapshot_id': str(snapshot.pk)}
        deployment.save(update_fields=['metadata'])
        mark_machine_installed_from_deployment(machine, deployment)
        create_audit_event(event_type='agent.deployment.completed', title='Deployment de agente concluido',
            description='Heartbeat posterior confirmou o deployment.', endpoint=machine,
            actor_type=AuditEvent.ACTOR_AGENT, actor_name='NightOwlAgent',
            metadata={'deployment_id': str(deployment.pk), 'release_id': str(deployment.release_id)})
        break


def _payload_sha256(payload):
    encoded = json.dumps(payload or {}, sort_keys=True, separators=(',', ':'), default=str).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _result_id_from_request(request, payload):
    return (
        request.headers.get('Idempotency-Key')
        or request.META.get('HTTP_IDEMPOTENCY_KEY')
        or payload.get('result_id')
        or payload.get('resultId')
        or ''
    ).strip()[:80]


def _normalize_job_status(value):
    job_status = str(value or 'unknown').strip().lower()
    aliases = {
        'pending': AgentJob.STATUS_QUEUED,
        'dispatched': AgentJob.STATUS_SENT,
        'canceled': AgentJob.STATUS_CANCELLED,
        'interrupted': AgentJob.STATUS_INTERRUPTED,
    }
    return aliases.get(job_status, job_status)


def _is_update_interrupted_resolution(job, incoming_status):
    return (
        job is not None
        and job.job_type == AgentJob.TYPE_UPDATE_AGENT
        and (
            job.status == AgentJob.STATUS_INTERRUPTED
            or (job.status == AgentJob.STATUS_FAILED and str(job.error_code or '').upper() == 'JOB_INTERRUPTED')
        )
        and incoming_status in {
            AgentJob.STATUS_COMPLETED,
            AgentJob.STATUS_FAILED,
            AgentJob.STATUS_ROLLED_BACK,
            AgentJob.STATUS_ROLLBACK_FAILED,
        }
    )


def _is_late_update_rollback_resolution(job, incoming_status, payload):
    if (
        job is None
        or job.job_type != AgentJob.TYPE_UPDATE_AGENT
        or job.status != AgentJob.STATUS_COMPLETED
        or incoming_status not in {AgentJob.STATUS_ROLLED_BACK, AgentJob.STATUS_ROLLBACK_FAILED}
    ):
        return False
    previous = job.result if isinstance(job.result, dict) else {}
    result = _payload_result(payload)
    previous_update_id = str(previous.get('update_id') or '').strip()
    incoming_update_id = str(result.get('update_id') or '').strip()
    if not previous_update_id or previous_update_id != incoming_update_id:
        return False
    finished_at = _parse_agent_datetime(payload.get('finished_at'))
    if not finished_at or not job.finished_at or finished_at <= job.finished_at:
        return False
    target = str(previous.get('target_version') or '').strip()
    incoming_target = str(result.get('target_version') or result.get('attempted_version') or '').strip()
    if target and incoming_target != target:
        return False
    if result.get('rollback_performed') is not True and incoming_status != AgentJob.STATUS_ROLLBACK_FAILED:
        return False
    if incoming_status == AgentJob.STATUS_ROLLBACK_FAILED and not result.get('rollback_error_code'):
        return False
    if incoming_status == AgentJob.STATUS_ROLLED_BACK:
        restored = _update_installed_version(payload)
        previous_version = normalize_agent_version(result.get('previous_version') or previous.get('previous_version') or '')
        if not restored or not previous_version or compare_versions(restored, previous_version) != 0:
            return False
        if result.get('rollback_confirmed') is not True and not (
            isinstance(result.get('health_check'), dict)
            and result['health_check'].get('stage') == 'rolled_back'
        ):
            return False
    return True


def _payload_result(payload):
    result = payload.get('result') if isinstance(payload, dict) else {}
    return result if isinstance(result, dict) else {}


_COLLECTION_MAX_OUTPUT_BYTES = 64 * 1024  # Agent JobExecutionPolicy.MaxOutputBytes
_COLLECTION_SENSITIVE_KEYS = SENSITIVE_KEYS | {'credential', 'private_key', 'connection_string'}
_COLLECTION_METADATA_KEYS = {'collected_at', 'machine_id', 'agent_version', 'status', 'output_truncated'}


def _sanitize_collection_value(value):
    if isinstance(value, dict):
        return {
            str(key): (
                '[REDACTED]' if any(marker in str(key).lower() for marker in _COLLECTION_SENSITIVE_KEYS)
                else _sanitize_collection_value(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_collection_value(item) for item in value]
    if isinstance(value, str):
        if any(marker in value.lower() for marker in ('credential=', 'api_key=', 'cookie=', 'private_key=')):
            return '[REDACTED]'
        return sanitize_job_value(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    raise ValueError('invalid_collection_value')


def _collection_payload_has_semantic_content(job_type, collection):
    if job_type == AgentJob.TYPE_FORCE_INVENTORY:
        sections = {'system': dict, 'hardware': dict, 'network': dict,
                    'disks': list, 'software': list, 'security': dict, 'patches': dict}
        present = [(key, collection[key]) for key in sections if key in collection]
        if any(not isinstance(value, sections[key]) for key, value in present):
            return False
        return any(
            isinstance(value, list) or any(field not in _COLLECTION_METADATA_KEYS for field in value)
            for _, value in present
        )
    if job_type == AgentJob.TYPE_COLLECT_DISKS:
        return isinstance(collection.get('disks'), list)
    if job_type == AgentJob.TYPE_COLLECT_SOFTWARE:
        return isinstance(collection.get('installed_software'), list)
    if job_type == AgentJob.TYPE_COLLECT_SECURITY:
        return bool({'overall_status', 'defender', 'firewall', 'bitlocker', 'antivirus_products',
                     'local_admins', 'rdp_enabled', 'uac_enabled', 'remote_access_tools'} & collection.keys())
    if job_type == AgentJob.TYPE_WINDOWS_UPDATE_SCAN:
        return bool({'reboot_pending', 'reboot_pending_reasons', 'pending_updates_count',
                     'installed_hotfixes', 'installed_hotfix_count',
                     'last_windows_update_check', 'last_windows_update_install'} & collection.keys())
    if job_type == AgentJob.TYPE_COLLECT_PRINTERS:
        return (collection.get('schema_version') == 1 and collection.get('read_only') is True
                and collection.get('collection_status') in {'available', 'not_present', 'unavailable', 'partial', 'failed'}
                and isinstance(collection.get('printers'), list))
    return False


def _collection_payload_from_job_result(job, result):
    if not isinstance(result, dict):
        raise ValueError('invalid_result')
    if job.output_truncated or result.get('output_truncated') is True:
        raise ValueError('output_truncated')

    collection = result.get('output') if 'output' in result else result
    if not isinstance(collection, dict):
        raise ValueError('invalid_output')
    if collection.get('output_truncated') is True:
        raise ValueError('output_truncated')

    try:
        encoded = json.dumps(collection, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError('invalid_output') from exc
    if len(encoded.encode('utf-8')) > _COLLECTION_MAX_OUTPUT_BYTES:
        raise ValueError('collection_too_large')

    raw_collection = collection
    collection = _sanitize_collection_value(raw_collection)

    for key in ('machine_id', 'agent_version'):
        if collection.get(key) == '[REDACTED]':
            raise ValueError(f'{key}_invalid')
        if key in result and result[key] not in (None, ''):
            if not isinstance(result[key], str):
                raise ValueError(f'{key}_invalid')
            if key in raw_collection and raw_collection[key] != result[key]:
                raise ValueError(f'{key}_conflict')
            sanitized_metadata = _sanitize_collection_value(result[key])
            if sanitized_metadata != result[key]:
                raise ValueError(f'{key}_invalid')
            collection = {**collection, key: collection.get(key, sanitized_metadata)}

    if not _collection_payload_has_semantic_content(job.job_type, collection):
        raise ValueError('missing_collection_data')
    return collection


def _result_stage(result):
    return str(
        result.get('update_status')
        or result.get('stage')
        or result.get('current_stage')
        or result.get('currentStage')
        or ''
    ).strip().lower()


def _is_expected_update_restart_interruption(job, incoming_status, payload):
    if (
        job is None
        or job.job_type != AgentJob.TYPE_UPDATE_AGENT
        or incoming_status not in {AgentJob.STATUS_INTERRUPTED, AgentJob.STATUS_FAILED}
    ):
        return False
    error_code = str(payload.get('error_code') or '').strip().upper()
    if error_code != 'JOB_INTERRUPTED':
        return False
    current_stage = _result_stage(job.result if isinstance(job.result, dict) else {})
    incoming_stage = _result_stage(_payload_result(payload))
    restart_stages = {
        'runner_started',
        'stopping_service',
        'service_stopped',
        'replacing_files',
        'files_replaced',
        'starting_service',
        'service_started',
        'waiting_health_check',
        'awaiting_reconciliation',
        'restarting',
    }
    return (
        job.status in {AgentJob.STATUS_QUEUED, AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING}
        and (current_stage in restart_stages or incoming_stage in restart_stages or bool(job.payload.get('target_version') if isinstance(job.payload, dict) else ''))
    )


def _update_completion_health_confirmed(job, payload):
    result = _payload_result(payload)
    details = result.get('details') if isinstance(result.get('details'), dict) else {}
    target_version = str(
        result.get('target_version')
        or result.get('targetVersion')
        or details.get('target_version')
        or details.get('targetVersion')
        or (job.payload.get('target_version') if isinstance(job.payload, dict) else '')
        or ''
    ).strip()
    installed_version = str(
        result.get('installed_version')
        or result.get('installedVersion')
        or details.get('installed_version')
        or details.get('installedVersion')
        or ''
    ).strip()
    health_check = result.get('health_check') if isinstance(result.get('health_check'), dict) else {}
    health_confirmed = bool(
        result.get('health_check_confirmed')
        or result.get('healthCheckConfirmed')
        or health_check.get('confirmed')
        or health_check.get('success')
    )
    if not target_version or not installed_version:
        return False
    return compare_versions(installed_version, target_version) == 0 and health_confirmed


def _is_late_timed_out_update_completion(job, incoming_status, payload, result_id):
    """Accept only a dispatched update's late, positively verified completion."""
    if (
        job is None
        or job.job_type != AgentJob.TYPE_UPDATE_AGENT
        or job.status != AgentJob.STATUS_TIMED_OUT
        or incoming_status != AgentJob.STATUS_COMPLETED
        or not result_id
        or not (job.dispatched_at or job.started_at)
    ):
        return False
    result = _payload_result(payload)
    target_version = _explicit_update_target(job)
    reported_target = str(result.get('target_version') or result.get('targetVersion') or '').strip()
    installed_version = _update_installed_version(payload)
    update_status = str(result.get('update_status') or result.get('status') or '').strip().lower()
    previous_result = job.result if isinstance(job.result, dict) else {}
    previous_update_id = str(previous_result.get('update_id') or '').strip()
    incoming_update_id = str(result.get('update_id') or '').strip()
    return bool(
        target_version
        and reported_target
        and compare_versions(reported_target, target_version) == 0
        and installed_version
        and compare_versions(installed_version, target_version) == 0
        and _update_completion_health_confirmed(job, payload)
        and (not previous_update_id or incoming_update_id == previous_update_id)
        and result.get('rollback_performed') is not True
        and result.get('rollback_required') is not True
        and update_status in {'success', 'completed'}
    )


def _update_installed_version(payload):
    result = _payload_result(payload)
    details = result.get('details') if isinstance(result.get('details'), dict) else {}
    return normalize_agent_version(
        result.get('installed_version')
        or result.get('installedVersion')
        or result.get('active_version')
        or result.get('activeVersion')
        or details.get('installed_version')
        or details.get('installedVersion')
        or ''
    )


def _explicit_update_target(job):
    if job is None or job.job_type != AgentJob.TYPE_UPDATE_AGENT:
        return ''
    payload = job.payload if isinstance(job.payload, dict) else {}
    if not (payload.get('release_id') or job.agent_release_id):
        return ''
    return str(payload.get('target_version') or (job.agent_release.version if job.agent_release_id else '') or '').strip()


def _coerce_update_target_not_installed_payload(job, payload):
    target_version = _explicit_update_target(job)
    if not target_version:
        return payload, False
    installed_version = _update_installed_version(payload)
    if installed_version and compare_versions(installed_version, target_version) == 0:
        return payload, False

    result = dict(_payload_result(payload))
    details = result.get('details') if isinstance(result.get('details'), dict) else {}
    original_reason = str(
        result.get('reason')
        or result.get('update_status')
        or details.get('reason')
        or details.get('update_status')
        or ''
    ).strip()
    available_version = str(
        result.get('available_version')
        or result.get('availableVersion')
        or details.get('available_version')
        or details.get('availableVersion')
        or ''
    ).strip()
    result.update({
        'update_status': 'failed',
        'error_code': 'UPDATE_TARGET_NOT_INSTALLED',
        'error_message': 'Updater terminou sem instalar a versao solicitada.',
        'target_version': target_version,
        'installed_version': installed_version,
        'original_reason': original_reason,
        'available_version': available_version,
    })
    coerced = dict(payload)
    coerced['status'] = AgentJob.STATUS_FAILED
    coerced['exit_code'] = payload.get('exit_code') if payload.get('exit_code') not in (None, '') else 1
    coerced['error_code'] = 'UPDATE_TARGET_NOT_INSTALLED'
    coerced['error_message'] = 'Updater terminou sem instalar a versao solicitada.'
    coerced['result'] = result
    return coerced, True


def _coerce_expected_update_restart_payload(payload):
    coerced = dict(payload)
    result = dict(_payload_result(payload))
    previous_stage = _result_stage(result)
    result.setdefault('previous_update_status', previous_stage or 'interrupted')
    result['update_status'] = 'awaiting_reconciliation'
    result['message'] = 'Agente reiniciando / aguardando confirmacao.'
    coerced['result'] = result
    coerced['status'] = AgentJob.STATUS_RUNNING
    coerced['error_code'] = ''
    coerced['error_message'] = ''
    return coerced


def _parse_agent_datetime(value, default=None):
    if value is None:
        return default
    if hasattr(value, 'tzinfo'):
        if timezone.is_naive(value):
            return timezone.make_aware(value, timezone.get_current_timezone())
        return value
    parsed = parse_datetime(str(value))
    if parsed is None:
        return default
    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


class AgentHeartbeatView(APIView):
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        machine = authenticate_agent_token(request)
        serializer = HeartbeatSerializer(data=request.data)
        if not serializer.is_valid():
            logger.warning('Invalid heartbeat payload: %s', serializer.errors)
            return Response(
                {
                    'error': 'invalid_payload',
                    'detail': serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            with transaction.atomic():
                snapshot = record_heartbeat(
                    machine=machine,
                    payload=serializer.validated_data,
                    raw_payload=request.data,
                )
                machine.refresh_from_db(fields=['machine_id'])
                from .software_publisher_policy import reconcile_policy_sync_heartbeat
                transaction.on_commit(
                    lambda: reconcile_policy_sync_heartbeat(machine.pk, snapshot.pk), robust=True,
                )
                transaction.on_commit(lambda: reconcile_pending_deployment_heartbeat(machine, snapshot), robust=True)
                from dashboard.remote_install import reconcile_remote_install_heartbeat
                transaction.on_commit(lambda: reconcile_remote_install_heartbeat(machine, snapshot), robust=True)
                diagnostic_payload = request.data.get('diagnostics') or request.data.get('operational_status') or request.data.get('status')
                if isinstance(diagnostic_payload, dict):
                    diagnostic_payload.setdefault('machine_id', request.data.get('machine_id') or serializer.validated_data.get('machine_id'))
                    diagnostic_payload.setdefault('agent_version', request.data.get('agent_version') or serializer.validated_data.get('agent_version'))
                    diagnostic_payload.setdefault('last_heartbeat_at', request.data.get('heartbeat_at') or request.data.get('timestamp'))
                    record_agent_operational_status(machine, diagnostic_payload)
        except IdentityConflict as exc:
            return _identity_conflict_response(machine, exc, 'heartbeat', request)
        except Exception as exc:
            logger.exception('Failed to record heartbeat for machine_id=%s', machine.id)
            return Response(
                {
                    'error': 'heartbeat_record_failed',
                    'detail': str(exc),
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(
            {
                'status': 'ok',
                'machine_id': machine.machine_id or str(machine.id),
                'snapshot_id': str(snapshot.id),
            },
            status=status.HTTP_200_OK,
        )


class AgentStatusView(APIView):
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        machine = authenticate_agent_token(request)
        payload = request.data if isinstance(request.data, dict) else {}
        if not payload:
            return Response(
                {'error': 'invalid_payload', 'detail': 'Payload de status vazio.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            status_record = record_agent_operational_status(machine, payload)
        except IdentityConflict as exc:
            return _identity_conflict_response(machine, exc, 'status', request, status.HTTP_403_FORBIDDEN)
        except ValueError as exc:
            return Response(
                {'error': 'machine_id_mismatch', 'detail': str(exc)},
                status=status.HTTP_403_FORBIDDEN,
            )
        except Exception as exc:
            logger.exception('Failed to record agent status for endpoint_id=%s', machine.id)
            return Response(
                {'error': 'status_record_failed', 'detail': str(exc)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(
            {
                'status': 'ok',
                'machine_id': machine.machine_id or str(machine.id),
                'health_indicator': status_record.health_indicator if status_record else 'unknown',
            },
            status=status.HTTP_200_OK,
        )


class AgentUpdatePolicyView(APIView):
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        machine = authenticate_agent_token(request)
        machine_id = (request.query_params.get('machine_id') or '').strip()
        if machine_id and machine.machine_id and machine_id.lower() != machine.machine_id.lower():
            return Response(
                {
                    'error': 'machine_id_mismatch',
                    'detail': 'machine_id nao corresponde ao endpoint autenticado.',
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        now = timezone.now()
        decision = evaluate_agent_update_eligibility(machine, now=now, for_agent=True)
        record_agent_update_policy_evaluation(machine, now)
        auto_job_id = self._dispatch_legacy_policy_update(machine, decision)
        create_audit_event(
            event_type='agent.update_policy_evaluated',
            title='Politica de update avaliada',
            description=f'Politica de update avaliada para {machine.hostname}.',
            severity=AuditEvent.SEVERITY_DEBUG,
            actor_type=AuditEvent.ACTOR_AGENT,
            actor_name='NightOwlAgent',
            endpoint=machine,
            metadata={
                'eligible': decision.eligible,
                'reason_code': decision.reason_code,
                'release_id': decision.selected_release_id,
                'target_version': decision.target_version,
                'channel': decision.channel,
                'rollout_bucket': decision.rollout_bucket,
            },
        )
        payload = decision.as_agent_payload()
        if auto_job_id:
            payload['job_id'] = auto_job_id
        return Response(payload, status=status.HTTP_200_OK)

    @staticmethod
    @transaction.atomic
    def _dispatch_legacy_policy_update(machine, decision):
        """Compatibility path only. Rollout preview never invokes this dispatch."""
        auto_job_id = ''
        if decision.eligible and decision.release:
            from .lifecycle_jobs import active_lifecycle_job, lock_lifecycle_endpoint
            machine = lock_lifecycle_endpoint(machine)
            conflict = active_lifecycle_job(machine)
            if conflict:
                return str(conflict.pk) if conflict.job_type == AgentJob.TYPE_UPDATE_AGENT else ''
            pending_update = machine.jobs.filter(
                job_type=AgentJob.TYPE_UPDATE_AGENT,
                status__in=[AgentJob.STATUS_QUEUED, AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING],
            ).order_by('-created_at').first()
            if pending_update:
                auto_job_id = str(pending_update.id)
            else:
                release = decision.release
                auto_job = AgentJob.objects.create(
                    endpoint=machine,
                    agent_release=release,
                    job_type=AgentJob.TYPE_UPDATE_AGENT,
                    created_by='update_policy',
                    payload=build_update_agent_job_payload(
                        machine,
                        decision,
                        force=False,
                        source='update_policy',
                        manual_explicit=False,
                    ),
                    correlation_id=str(release.id),
                    attempt=1,
                    timeout_seconds=900,
                    expires_at=timezone.now() + timedelta(minutes=30),
                )
                auto_job_id = str(auto_job.id)
                create_audit_event(
                    event_type='job.created',
                    title='Job automatico de update criado',
                    description=f'Politica de update criou job para {machine.hostname}.',
                    severity=AuditEvent.SEVERITY_INFO,
                    actor_type=AuditEvent.ACTOR_SCHEDULER,
                    actor_name='UpdatePolicy',
                    endpoint=machine,
                    metadata={'job_id': auto_job_id, 'release_id': str(release.id), 'target_version': release.version},
                )
        return auto_job_id


class AgentInventoryCollectionView(APIView):
    authentication_classes = []
    permission_classes = []
    collection_type = 'inventory'

    def post(self, request):
        machine = authenticate_agent_token(request)
        payload = request.data if isinstance(request.data, dict) else {}
        if not payload:
            return Response(
                {'error': 'invalid_payload', 'detail': 'Payload de coleta vazio.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            snapshot = record_collection(
                machine=machine,
                collection_type=self.collection_type,
                payload=payload,
            )
            machine.refresh_from_db(fields=['machine_id'])
        except IdentityConflict as exc:
            return _identity_conflict_response(machine, exc, 'collection', request)
        except Exception as exc:
            logger.exception('Failed to record %s collection for machine_id=%s', self.collection_type, machine.id)
            return Response(
                {
                    'error': 'collection_record_failed',
                    'detail': str(exc),
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(
            {
                'status': 'ok',
                'collection_type': self.collection_type,
                'machine_id': machine.machine_id or str(machine.id),
                'snapshot_id': str(snapshot.id),
            },
            status=status.HTTP_200_OK,
        )


class AgentJobsPullView(APIView):
    authentication_classes = []
    permission_classes = []

    @transaction.atomic
    def get(self, request):
        machine = authenticate_agent_token(request)
        now = timezone.now()
        protocol_v2 = request.headers.get('X-NightOwl-Job-Protocol') == '2'
        # Printer dispatch and campaign controls share one lock. Acquire it
        # before the endpoint row so an individual job cannot race campaign
        # admission and a campaign job cannot escape concurrent pause/cancel.
        if machine.jobs.filter(job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
                payload__action_id='printer_profile_operation', status=AgentJob.STATUS_QUEUED).exists():
            from .printer_campaigns import lock_printer_scheduler_state
            lock_printer_scheduler_state()
        # The result endpoint locks job then endpoint. Skip a busy endpoint here
        # so a concurrent result cannot form the inverse lock cycle.
        machine = AgentMachine.objects.select_for_update(skip_locked=True).filter(pk=machine.pk).first()
        if machine is None:
            return Response({'jobs': []}, status=status.HTTP_200_OK)
        expired = machine.jobs.filter(
            status=AgentJob.STATUS_QUEUED,
            expires_at__isnull=False,
            expires_at__lte=now,
        )
        for job in expired:
            job.status = AgentJob.STATUS_EXPIRED
            job.finished_at = now
            job.error_message = 'Job expirou antes do pull do agente.'
            job.save(update_fields=['status', 'finished_at', 'error_message', 'updated_at'])
            if job.job_type == AgentJob.TYPE_SYNC_SOFTWARE_PUBLISHER_POLICY:
                from .software_publisher_policy import _policy_revision_status_for_job
                _policy_revision_status_for_job(job)
            if job.job_type == AgentJob.TYPE_UNINSTALL_AGENT:
                uninstall_request = getattr(job, 'uninstall_request', None)
                if uninstall_request and uninstall_request.status in {
                    AgentUninstallRequest.STATUS_REQUESTED,
                    AgentUninstallRequest.STATUS_WAITING_FOR_AGENT,
                }:
                    uninstall_request.mark_completed(
                        AgentUninstallRequest.STATUS_EXPIRED,
                        'UNINSTALL_REQUEST_EXPIRED',
                        'Solicitacao de desinstalacao expirou antes de ser entregue ao agente.',
                    )
                    create_audit_event(
                        event_type='agent.uninstall.expired',
                        title='Solicitacao de lifecycle expirada',
                        description=f'Solicitacao {uninstall_request.mode} expirou antes de ser enviada para {machine.hostname}.',
                        severity=AuditEvent.SEVERITY_WARNING,
                        actor_type=AuditEvent.ACTOR_SYSTEM,
                        actor_name='Sistema',
                        endpoint=machine,
                        metadata={
                            'request_id': str(uninstall_request.id),
                            'job_id': str(job.id),
                            'mode': uninstall_request.mode,
                            'source': uninstall_request.source,
                        },
                    )
            create_audit_event(
                event_type='job.expired',
                title='Job expirado',
                description=f'Job {job.job_type} expirou antes de ser enviado ao agente.',
                severity=AuditEvent.SEVERITY_WARNING,
                actor_type=AuditEvent.ACTOR_SYSTEM,
                actor_name='Sistema',
                endpoint=machine,
                metadata={'job_id': str(job.id), 'job_type': job.job_type},
            )

        if protocol_v2:
            from .job_control import delivery_candidates
            candidates = delivery_candidates(machine, now)
        else:
            candidates = machine.jobs.filter(status=AgentJob.STATUS_QUEUED)

        # Snapshot candidate references without locking, then acquire related
        # rollout/release rows before job rows. Every later lock is skip-locked:
        # campaign dispatch, release mutation, and result ingestion use some
        # inverse paths, so a contested update is retried on the next poll.
        removal_in_flight = machine.jobs.filter(
            job_type=AgentJob.TYPE_UNINSTALL_AGENT, payload__verified_removal=True, status__in=('sent', 'running'),
        ).exists()
        if removal_in_flight:
            candidates = candidates.filter(job_type=AgentJob.TYPE_UNINSTALL_AGENT, payload__verified_removal=True)
        candidate_rows = list(candidates.order_by('queued_at').values(
            'pk', 'job_type', 'status', 'agent_release_id', 'payload')[:5])
        from .models import AutomationDefinition, AutomationOccurrence
        automation_refs = list(AutomationOccurrence.objects.filter(
            job_id__in=[row['pk'] for row in candidate_rows],
            definition__intelligent_policy__isnull=False).values('job_id', 'definition_id'))
        automation_definition_ids = {row['definition_id'] for row in automation_refs}
        definition_query = AutomationDefinition.objects.filter(pk__in=automation_definition_ids).order_by('pk')
        locked_definitions = (definition_query.select_for_update(skip_locked=True).all()
                              if connection.features.has_select_for_update_skip_locked
                              else definition_query.select_for_update())
        locked_definition_ids = set(locked_definitions.values_list('pk', flat=True))
        deferred_automation_job_ids = {row['job_id'] for row in automation_refs
                                       if row['definition_id'] not in locked_definition_ids}
        rollout_refs = {}
        for row in candidate_rows:
            if row['job_type'] != AgentJob.TYPE_UPDATE_AGENT or row['status'] != AgentJob.STATUS_QUEUED:
                continue
            payload = row.get('payload') if isinstance(row.get('payload'), dict) else {}
            metadata = payload.get('rollout_metadata') if isinstance(payload.get('rollout_metadata'), dict) else None
            if metadata is not None:
                rollout_refs[row['pk']] = metadata

        def _uuid_value(value):
            try:
                return uuid.UUID(str(value))
            except (ValueError, TypeError, AttributeError):
                return None

        campaign_ids = {value for ref in rollout_refs.values() if (value := _uuid_value(ref.get('campaign_id')))}
        wave_ids = {value for ref in rollout_refs.values() if (value := _uuid_value(ref.get('wave_id')))}
        target_ids = {value for ref in rollout_refs.values() if (value := _uuid_value(ref.get('target_id')))}
        locked_campaigns = {
            item.pk: item for item in AgentRolloutCampaign.objects.select_for_update(skip_locked=True)
            .filter(pk__in=campaign_ids).order_by('pk')
        }
        locked_waves = {
            item.pk: item for item in AgentRolloutWave.objects.select_for_update(skip_locked=True)
            .filter(pk__in=wave_ids).order_by('pk')
        }
        locked_targets = {
            item.pk: item for item in AgentRolloutTarget.objects.select_for_update(skip_locked=True)
            .filter(pk__in=target_ids).order_by('pk')
        }

        release_ids = set()
        for row in candidate_rows:
            if row['job_type'] != AgentJob.TYPE_UPDATE_AGENT or row['status'] != AgentJob.STATUS_QUEUED:
                continue
            payload = row.get('payload') if isinstance(row.get('payload'), dict) else {}
            release_id = row.get('agent_release_id') or payload.get('release_id')
            parsed = _uuid_value(release_id)
            if parsed:
                release_ids.add(parsed)
        locked_releases = {
            item.pk: item for item in AgentRelease.objects.select_for_update(skip_locked=True)
            .filter(pk__in=release_ids).order_by('pk')
        }
        key_ids = {item.signature_key_id for item in locked_releases.values() if item.signature_key_id}
        locked_keys = {
            item.key_id: item for item in AgentReleaseSigningKey.objects.select_for_update(skip_locked=True)
            .filter(key_id__in=key_ids).order_by('key_id')
        }
        jobs = list(candidates.filter(pk__in=[row['pk'] for row in candidate_rows])
                    .select_related('automation_occurrence')
                    .select_for_update(skip_locked=True, of=('self',)).order_by('queued_at'))
        response_jobs = []
        for job in jobs:
            if job.pk in deferred_automation_job_ids:
                continue
            job_payload = job.payload if isinstance(job.payload, dict) else {}
            required_operator_permission = job_payload.get('_operator_permission')
            if required_operator_permission == 'agents.use_homologated_operations':
                from django.contrib.auth import get_user_model
                from config.authz import has_homologated_operations_access
                actor = get_user_model().objects.filter(
                    username=job.created_by, is_active=True,
                ).first()
                if not has_homologated_operations_access(actor):
                    job.status = AgentJob.STATUS_CANCELLED
                    job.finished_at = now
                    job.error_code = 'OPERATOR_AUTHORIZATION_REVOKED'
                    job.error_message = 'A autorização do operador foi revogada antes do despacho.'
                    job.save(update_fields=[
                        'status', 'finished_at', 'error_code', 'error_message', 'updated_at',
                    ])
                    create_audit_event(
                        event_type='job.cancelled',
                        title='Job manual cancelado por revogação de autorização',
                        description='A autorização RBAC do operador deixou de ser válida antes do pull.',
                        severity=AuditEvent.SEVERITY_WARNING,
                        actor_type=AuditEvent.ACTOR_SYSTEM,
                        actor_name='Sistema',
                        endpoint=machine,
                        metadata={
                            'job_id': str(job.pk),
                            'job_type': job.job_type,
                            'reason_code': 'operator_authorization_revoked',
                        },
                    )
                    continue
            from .restart_management import has_active_restart, job_mutates_endpoint
            if job_mutates_endpoint(job) and has_active_restart(machine):
                continue
            removal = None
            if job.job_type == AgentJob.TYPE_UNINSTALL_AGENT and job.payload.get('verified_removal') is True:
                from .agent_removal import removal_block_reason, removal_identity_matches
                from .models import AgentRemovalAudit
                removal = AgentRemovalAudit.objects.filter(job_id=job.pk, endpoint_id=machine.pk).first()
                if (response_jobs or not protocol_v2 or not removal or not removal_identity_matches(removal, machine)
                        or removal_block_reason(machine, fresh=True)
                        or machine.jobs.exclude(pk=job.pk).filter(status__in=('sent', 'running')).exists()):
                    continue
            if job.job_type == AgentJob.TYPE_UPDATE_AGENT and job.status == AgentJob.STATUS_QUEUED:
                payload = job.payload if isinstance(job.payload, dict) else {}
                metadata = rollout_refs.get(job.pk)
                if metadata is not None:
                    campaign_id = _uuid_value(metadata.get('campaign_id'))
                    wave_id = _uuid_value(metadata.get('wave_id'))
                    target_id = _uuid_value(metadata.get('target_id'))
                    missing_locked_campaign_row = bool(
                        (campaign_id and campaign_id not in locked_campaigns and AgentRolloutCampaign.objects.filter(pk=campaign_id).exists())
                        or (wave_id and wave_id not in locked_waves and AgentRolloutWave.objects.filter(pk=wave_id).exists())
                        or (target_id and target_id not in locked_targets and AgentRolloutTarget.objects.filter(pk=target_id).exists())
                    )
                    if missing_locked_campaign_row:
                        continue
                release_id = _uuid_value(job.agent_release_id or payload.get('release_id'))
                if release_id and release_id not in locked_releases and AgentRelease.objects.filter(pk=release_id).exists():
                    continue
                release = locked_releases.get(release_id)
                if release and release.signature_key_id and release.signature_key_id not in locked_keys:
                    if AgentReleaseSigningKey.objects.filter(key_id=release.signature_key_id).exists():
                        continue
                reason_code = _update_agent_dispatch_block_reason(
                    job, machine, release, locked_campaigns, locked_waves, locked_targets, now,
                )
                if reason_code == 'stable_campaign_waiting':
                    continue
                if reason_code:
                    job.status = AgentJob.STATUS_CANCELLED
                    job.finished_at = now
                    job.error_code = 'UPDATE_DISPATCH_REVALIDATION_FAILED'
                    job.error_message = 'A elegibilidade da release mudou ou o contrato do job e invalido.'
                    job.save(update_fields=['status', 'finished_at', 'error_code', 'error_message', 'updated_at'])
                    audit_metadata = {
                        'job_id': str(job.pk),
                        'release_id': str(release.pk) if release else '',
                        'source': payload.get('source', ''),
                        'reason_code': reason_code,
                        'protocol': 'v2' if protocol_v2 else 'v1',
                    }
                    metadata = rollout_refs.get(job.pk)
                    target_id = _uuid_value(metadata.get('target_id')) if metadata else None
                    target = locked_targets.get(target_id) if target_id else None
                    if target and target.agent_job_id == job.pk and target.state in {'queued', 'running'}:
                        target.state = 'cancelled'
                        target.completed_at = now
                        target.save(update_fields=['state', 'completed_at', 'updated_at'])
                        audit_metadata.update({
                            'campaign_id': str(target.campaign_id), 'target_id': str(target.pk),
                        })
                    create_audit_event(
                        event_type='agent.update_dispatch_blocked',
                        title='Update bloqueado no despacho',
                        description='A revalidacao da release ou da politica do endpoint impediu o despacho.',
                        severity=AuditEvent.SEVERITY_WARNING,
                        actor_type=AuditEvent.ACTOR_SYSTEM,
                        actor_name='Sistema',
                        endpoint=machine,
                        metadata=audit_metadata,
                    )
                    continue
            if job.job_type == 'operational_action':
                from .operational_actions import validate_dispatch
                try:
                    if not protocol_v2:
                        raise ValueError('action_requires_jobs_v2')
                    validate_dispatch(job)
                except (PermissionError, ValueError):
                    job.status = AgentJob.STATUS_CANCELLED
                    job.error_code = 'ACTION_AUTHORIZATION_REVOKED'
                    job.finished_at = now
                    job.save(update_fields=['status', 'error_code', 'finished_at', 'updated_at'])
                    if isinstance(job.payload, dict) and job.payload.get('action_id') == 'windows_restart':
                        from .restart_management import block_restart_job
                        block_restart_job(job, 'restart_authorization_or_capability_revoked')
                    create_audit_event(event_type='job.cancelled', title='Acao operacional bloqueada',
                        description='Autorizacao, capacidade ou contrato invalido.', endpoint=machine,
                        actor_type=AuditEvent.ACTOR_SYSTEM, actor_name='Sistema', metadata={'job_id': str(job.pk)})
                    continue
            if not protocol_v2 and hasattr(job,'automation_occurrence'):
                continue
            from .automation import validate_scheduled_dispatch
            from .execution_policies import AutomationDispatchDeferred
            try:
                validate_scheduled_dispatch(job)
            except AutomationDispatchDeferred:
                # A paused policy or condition changed before pull. Keep the
                # same queued job for an in-window reevaluation; never deliver it.
                continue
            except (PermissionError, ValueError):
                job.status=AgentJob.STATUS_CANCELLED
                job.error_code='AUTOMATION_AUTHORIZATION_REVOKED'
                job.finished_at=now
                job.save(update_fields=['status','error_code','finished_at','updated_at'])
                if isinstance(job.payload, dict) and job.payload.get('action_id') == 'windows_restart':
                    from .restart_management import block_restart_job
                    block_restart_job(job, 'restart_policy_authorization_revoked')
                create_audit_event(event_type='job.cancelled',title='Autorizacao de automacao revogada',
                    description='Identidade, permissao ou capacidade deixou de ser valida.',endpoint=machine,
                    actor_type=AuditEvent.ACTOR_SYSTEM,actor_name='Sistema',metadata={'job_id':str(job.pk)})
                continue
            if (job.job_type == AgentJob.TYPE_INSTALL_SOFTWARE
                    and isinstance(job.payload, dict) and job.payload.get('schema_version') == 2):
                if not protocol_v2:
                    # Do not expose the versioned envelope to a legacy pull client.
                    continue
                from .models import SoftwareDeploymentAttempt
                is_campaign_job = SoftwareDeploymentAttempt.objects.filter(job=job).exists()
                if is_campaign_job and not (
                        getattr(settings, 'NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED', False)
                        and getattr(settings, 'NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED', False)):
                    # Keep authorized-but-not-enabled campaign jobs queued. The
                    # campaign operator can still pause/cancel them safely.
                    continue
                if not getattr(settings, 'NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED', False):
                    # B1 may persist an authorized, expiring operation while dispatch
                    # remains disabled. Keep it queued; do not leak or cancel it.
                    continue
                from .internal_jobs import validate_internal_payload
                from .software_operation_contract import validate_software_operation_dispatch
                try:
                    from .lifecycle_jobs import job_contract_parameters
                    validate_internal_payload(job.job_type, job_contract_parameters(job))
                    validate_software_operation_dispatch(job, endpoint=machine)
                except (PermissionError, ValueError) as exc:
                    code = getattr(exc, 'code', '')
                    error_code = {
                        'software_campaign_paused': 'SOFTWARE_CAMPAIGN_PAUSED',
                        'software_campaign_cancelled': 'SOFTWARE_CAMPAIGN_CANCELLED',
                    }.get(code, 'SOFTWARE_OPERATION_AUTHORIZATION_REVOKED')
                    job.status = AgentJob.STATUS_CANCELLED
                    job.error_code = error_code
                    job.finished_at = now
                    job.save(update_fields=['status', 'error_code', 'finished_at', 'updated_at'])
                    create_audit_event(
                        event_type='software_package.operation_dispatch_blocked',
                        title='Operação de software bloqueada antes do despacho',
                        description='Identidade, aprovação, integridade, capacidade ou autorização deixou de ser válida.',
                        severity=AuditEvent.SEVERITY_WARNING,
                        actor_type=AuditEvent.ACTOR_SYSTEM,
                        actor_name='Sistema', endpoint=machine,
                        metadata={'job_id': str(job.pk),
                                  'operation_id': str(job.payload.get('operation_id', ''))},
                    )
                    continue
                if is_campaign_job:
                    from .models import SoftwareDeploymentAttempt
                    from .software_deployment_campaigns import campaign_retry_dispatch_authorized
                    campaign_attempt = (SoftwareDeploymentAttempt.objects
                        .select_related('target', 'target__campaign')
                        .filter(job=job).first())
                    if campaign_attempt and campaign_attempt.ordinal > 1 \
                            and not campaign_retry_dispatch_authorized(campaign_attempt, now):
                        # A retry's original receipt proof is held and checked
                        # again in this pull transaction. If a conflicting ACK
                        # appeared after job materialization, do not dispatch it.
                        job.status = AgentJob.STATUS_CANCELLED
                        job.error_code = 'SOFTWARE_CAMPAIGN_RETRY_EVIDENCE_INVALID'
                        job.finished_at = now
                        job.save(update_fields=['status', 'error_code', 'finished_at', 'updated_at'])
                        create_audit_event(
                            event_type='software_campaign.retry_dispatch_blocked',
                            title='Retry de software bloqueado antes do despacho',
                            description='A evidência original de falha recuperável deixou de ser válida.',
                            severity=AuditEvent.SEVERITY_WARNING,
                            actor_type=AuditEvent.ACTOR_SYSTEM,
                            actor_name='Sistema', endpoint=machine,
                            metadata={'job_id': str(job.pk),
                                      'attempt_id': str(campaign_attempt.pk),
                                      'campaign_id': str(campaign_attempt.target.campaign_id)},
                        )
                        continue
            if job.job_type == AgentJob.TYPE_SYNC_SOFTWARE_PUBLISHER_POLICY:
                if not protocol_v2 or not getattr(settings, 'NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED', False):
                    continue
                from .software_publisher_policy import validate_policy_job_for_dispatch, PublisherPolicyError
                try:
                    validate_policy_job_for_dispatch(job, machine)
                except (PublisherPolicyError, ValueError):
                    job.status = AgentJob.STATUS_CANCELLED
                    job.error_code = 'PUBLISHER_POLICY_AUTHORIZATION_REVOKED'
                    job.finished_at = now
                    job.save(update_fields=['status', 'error_code', 'finished_at', 'updated_at'])
                    from .software_publisher_policy import _policy_revision_status_for_job
                    _policy_revision_status_for_job(job)
                    create_audit_event(event_type='software_publisher.sync_blocked',
                        title='Sincronização de confiança bloqueada',
                        description='Identidade, capability, revisão ou escopo deixou de ser válido antes do pull.',
                        severity=AuditEvent.SEVERITY_WARNING, actor_type=AuditEvent.ACTOR_SYSTEM,
                        actor_name='Sistema', endpoint=machine,
                        metadata={'job_id': str(job.pk), 'job_type': job.job_type})
                    continue
            elif (job.job_type in ('collect_services', AgentJob.TYPE_COLLECT_PRINTERS)
                  or (job.job_type == 'install_software'
                      and not (isinstance(job.payload, dict) and job.payload.get('schema_version') == 2))):
                from .internal_jobs import validate_internal_payload, internal_capability, required_internal_capability
                flag = ({'collect_services': None,
                         AgentJob.TYPE_COLLECT_PRINTERS: 'NIGHTOWL_PRINTER_INVENTORY_ENABLED'}
                        .get(job.job_type, 'NIGHTOWL_SOFTWARE_INSTALL_ENABLED'))
                if job.job_type == AgentJob.TYPE_COLLECT_PRINTERS:
                    # Legacy pull clients cannot consume this typed job; leave
                    # it queued for a v2 pull instead of changing its state.
                    if not protocol_v2:
                        continue
                    from .printer_inventory import validate_printer_inventory_dispatch
                    try:
                        validate_printer_inventory_dispatch(job, machine, protocol_v2=protocol_v2)
                    except ValueError as exc:
                        job.status = AgentJob.STATUS_CANCELLED
                        job.error_code = 'PRINTER_INVENTORY_AUTHORIZATION_REVOKED'
                        job.error_message = str(exc)
                        job.finished_at = now
                        job.save(update_fields=['status', 'error_code', 'error_message', 'finished_at', 'updated_at'])
                        create_audit_event(event_type='job.cancelled', title='Consulta de impressoras cancelada',
                            description='A identidade, permissão, flag ou capability mudou antes do despacho.',
                            severity=AuditEvent.SEVERITY_WARNING, actor_type=AuditEvent.ACTOR_SYSTEM,
                            actor_name='Sistema', endpoint=machine,
                            metadata={'job_id': str(job.pk), 'job_type': job.job_type,
                                      'reason_code': str(exc)[:100]})
                        continue
                if job.job_type == 'collect_services':
                    from django.contrib.auth import get_user_model
                    from config.authz import has_homologated_operations_access
                    actor = get_user_model().objects.filter(username=job.created_by, is_active=True).first()
                    identity_unique = bool(machine.machine_id) and AgentMachine.objects.filter(
                        machine_id__iexact=machine.machine_id).count() == 1
                    if (not has_homologated_operations_access(actor) or (flag and not getattr(settings, flag, False))
                            or not identity_unique
                            or machine.has_terminal_lifecycle):
                        job.status = AgentJob.STATUS_CANCELLED
                        job.error_code = 'SERVICE_COLLECTION_AUTHORIZATION_REVOKED'
                        job.finished_at = now
                        job.save(update_fields=['status', 'error_code', 'finished_at', 'updated_at'])
                        create_audit_event(event_type='job.cancelled', title='Consulta de serviços cancelada',
                            description='A autorização da consulta de serviços foi revogada antes do despacho.',
                            severity=AuditEvent.SEVERITY_WARNING, actor_type=AuditEvent.ACTOR_SYSTEM,
                            actor_name='Sistema', endpoint=machine,
                            metadata={'job_id': str(job.pk), 'job_type': job.job_type,
                                      'reason_code': 'service_collection_authorization_revoked'})
                        continue
                try:
                    if ((flag and not getattr(settings, flag, False)) or
                            not internal_capability(machine,required_internal_capability(job.job_type,job.payload))):
                        raise ValueError('internal_job_disabled')
                    from .lifecycle_jobs import job_contract_parameters
                    validate_internal_payload(job.job_type, job_contract_parameters(job))
                except ValueError:
                    job.status=AgentJob.STATUS_UNSUPPORTED
                    job.error_code='INTERNAL_CAPABILITY_DISABLED'
                    job.finished_at=now
                    job.save(update_fields=['status','error_code','finished_at','updated_at'])
                    create_audit_event(event_type='job.unsupported',title='Capacidade interna bloqueada',
                        description='Flag, capacidade ou contrato invalido.',endpoint=machine,
                        severity=AuditEvent.SEVERITY_WARNING,actor_type=AuditEvent.ACTOR_AGENT,actor_name='NightOwlAgent',
                        metadata={'job_id':str(job.pk),'job_type':job.job_type})
                    continue
            if job.job_type == AgentJob.TYPE_CONFIGURE_TELEMETRY:
                from .telemetry_configuration import telemetry_capability, validate_configuration
                try:
                    compatible, _ = telemetry_capability(machine)
                    from .lifecycle_jobs import job_contract_parameters
                    validate_configuration(job_contract_parameters(job))
                    if not compatible:
                        raise ValueError('Unsupported telemetry configuration.')
                except ValueError:
                    job.status = AgentJob.STATUS_UNSUPPORTED
                    job.error_code = 'TELEMETRY_CONFIGURATION_UNSUPPORTED'
                    job.finished_at = now
                    job.save(update_fields=['status', 'error_code', 'finished_at', 'updated_at'])
                    create_audit_event(
                        event_type='job.unsupported', title='Configuracao de telemetria bloqueada',
                        description='Agente sem capacidade ou payload de telemetria invalido.',
                        severity=AuditEvent.SEVERITY_WARNING, actor_type=AuditEvent.ACTOR_AGENT,
                        actor_name='NightOwlAgent', endpoint=machine,
                        metadata={'job_id': str(job.id), 'job_type': job.job_type},
                    )
                    continue
            job.status = AgentJob.STATUS_SENT
            job.dispatched_at = now
            job.started_at = None if protocol_v2 else now
            job.save(update_fields=['status', 'dispatched_at', 'started_at', 'updated_at'])
            if job.job_type == AgentJob.TYPE_SYNC_SOFTWARE_PUBLISHER_POLICY:
                from .models import SoftwarePublisherPolicyRevision
                revision = getattr(job, 'software_publisher_policy_revision', None)
                if revision:
                    revision.status = SoftwarePublisherPolicyRevision.STATUS_SENT
                    revision.save(update_fields=['status'])
            if job.job_type == AgentJob.TYPE_UNINSTALL_AGENT:
                uninstall_request = getattr(job, 'uninstall_request', None)
                if uninstall_request and uninstall_request.status in {
                    AgentUninstallRequest.STATUS_REQUESTED,
                    AgentUninstallRequest.STATUS_WAITING_FOR_AGENT,
                }:
                    uninstall_request.status = AgentUninstallRequest.STATUS_DISPATCHED
                    uninstall_request.dispatched_at = now
                    uninstall_request.save(update_fields=['status', 'dispatched_at', 'updated_at'])
                    create_audit_event(
                        event_type='agent.uninstall.dispatched',
                        title='Desinstalacao enviada ao agente',
                        description=f'Desinstalacao enviada para {machine.hostname}.',
                        severity=AuditEvent.SEVERITY_WARNING,
                        actor_type=AuditEvent.ACTOR_AGENT,
                        actor_name='NightOwlAgent',
                        endpoint=machine,
                        metadata={'request_id': str(uninstall_request.id), 'job_id': str(job.id), 'source': uninstall_request.source},
                    )
            parameters = agent_job_parameters(job)
            if removal:
                from .agent_removal import removal_receipt_token
                parameters['removal_receipt_token'] = removal_receipt_token(removal)
            job_payload = job.payload if isinstance(job.payload, dict) else {}
            is_software_v2 = (
                job.job_type == AgentJob.TYPE_INSTALL_SOFTWARE
                and job_payload.get('schema_version') == 2
            )
            if is_software_v2:
                # EXE stores its approved operation timeout on the job row so
                # the immutable v2 payload remains unchanged. MSI v2 retains
                # its historical 1800-second pull default when that column is null.
                pull_timeout_seconds = job.timeout_seconds or job_payload.get('timeout_seconds') or 1800
            else:
                # Native jobs use the catalog timeout only when materialized to
                # that exact contract; older queued jobs retain their wire default.
                from .native_actions import materialized_action_timeout
                pull_timeout_seconds = (materialized_action_timeout(job)
                    or job_payload.get('timeout_seconds') or 300)
            response_jobs.append({
                'id': str(job.id),
                'job_id': str(job.id),
                'type': job.job_type,
                'job_type': job.job_type,
                'payload': parameters,
                'parameters': parameters,
                'created_at': job.created_at.isoformat(),
                'timeout_seconds': pull_timeout_seconds,
                'attempt': job.attempt or 1,
                'max_attempts': job.payload.get('max_attempts') or 1,
                'priority': job.payload.get('priority') or 0,
                'correlation_id': job.correlation_id or '',
                'expires_at': job.expires_at.isoformat() if job.expires_at else None,
            })
            create_audit_event(
                event_type='job.dispatched_to_agent',
                title='Job enviado ao agente',
                description=f'Job {job.job_type} enviado para {machine.hostname}.',
                severity=AuditEvent.SEVERITY_INFO,
                actor_type=AuditEvent.ACTOR_AGENT,
                actor_name='NightOwlAgent',
                endpoint=machine,
                metadata={'job_id': str(job.id), 'job_type': job.job_type},
            )
            create_audit_event(
                event_type='job.dispatched',
                title='Job despachado',
                description=f'Job {job.job_type} despachado para {machine.hostname}.',
                severity=AuditEvent.SEVERITY_INFO,
                actor_type=AuditEvent.ACTOR_AGENT,
                actor_name='NightOwlAgent',
                endpoint=machine,
                metadata={'job_id': str(job.id), 'job_type': job.job_type},
            )
            create_audit_event(
                event_type='job.delivered',
                title='Job entregue; inicio ainda nao confirmado',
                description=f'Job {job.job_type} entregue a {machine.hostname}.',
                severity=AuditEvent.SEVERITY_INFO,
                actor_type=AuditEvent.ACTOR_AGENT,
                actor_name='NightOwlAgent',
                endpoint=machine,
                metadata={'job_id': str(job.id), 'job_type': job.job_type},
            )
            logger.info(
                'job.dispatched endpoint_id=%s job_id=%s job_type=%s hostname=%s',
                machine.id,
                job.id,
                job.job_type,
                machine.hostname,
            )
            if removal:
                break

        # Empty polls are routine transport traffic, not operational audit
        # events. Heartbeats remain the communication/last-seen signal, while
        # every effective delivery is recorded above with its job identity.
        if response_jobs:
            create_audit_event(
                event_type='job.pull_requested',
                title='Agente consultou fila de jobs',
                description=f'{machine.hostname} consultou fila e recebeu jobs.',
                severity=AuditEvent.SEVERITY_DEBUG,
                actor_type=AuditEvent.ACTOR_AGENT,
                actor_name='NightOwlAgent',
                endpoint=machine,
                metadata={'jobs_returned': len(response_jobs)},
            )
        return Response({'jobs': response_jobs}, status=status.HTTP_200_OK)


class AgentJobsResultView(APIView):
    authentication_classes = []
    permission_classes = []

    @transaction.atomic
    def post(self, request):
        payload = request.data if isinstance(request.data, dict) else {}
        job_id = payload.get('job_id') or payload.get('id') or ''
        result_id = _result_id_from_request(request, payload)
        payload_hash = _payload_sha256(payload)
        job_status = _normalize_job_status(payload.get('status'))
        removal_token = request.headers.get('X-NightOwl-Removal-Receipt', '')
        if removal_token:
            from .agent_removal import receive_removal_receipt
            result, response_status = receive_removal_receipt(job_id, result_id, payload, payload_hash, removal_token)
            return Response(result, status=response_status)
        machine = authenticate_agent_token(request)
        lock_identity_registry()
        job = None
        if job_id:
            job = AgentJob.objects.select_for_update().filter(pk=job_id, endpoint=machine).first()
        # Timeout reconciliation locks job before endpoint; preserve that order.
        machine = AgentMachine.objects.select_for_update().filter(pk=machine.pk).first()
        if machine is None:
            return Response({'error': 'endpoint_removed'}, status=status.HTTP_404_NOT_FOUND)
        try:
            validate_runtime_identity(machine, payload)
            if job is not None and job_status == AgentJob.STATUS_COMPLETED:
                if job.job_type in {AgentJob.TYPE_FORCE_INVENTORY, AgentJob.TYPE_COLLECT_DISKS,
                                    AgentJob.TYPE_COLLECT_SOFTWARE, AgentJob.TYPE_COLLECT_SECURITY,
                                    AgentJob.TYPE_WINDOWS_UPDATE_SCAN, AgentJob.TYPE_COLLECT_PRINTERS}:
                    result = _payload_result(payload)
                    validate_runtime_identity(machine, result)
                    if isinstance(result.get('output'), dict):
                        validate_runtime_identity(machine, result['output'])
                try:
                    collection = _collection_payload_from_job_result(job, _payload_result(payload))
                except ValueError:
                    collection = None  # Preserve existing handling of malformed/non-collection results.
                if collection is not None:
                    validate_runtime_identity(machine, collection)
        except IdentityConflict as exc:
            return _identity_conflict_response(machine, exc, 'job_result', request)
        if (job and job.job_type == AgentJob.TYPE_UNINSTALL_AGENT and job.payload.get('verified_removal') is True
                and job_status == AgentJob.STATUS_COMPLETED):
            return Response({'error': 'verified_removal_receipt_required'}, status=status.HTTP_409_CONFLICT)
        if (
            job is not None
            and job.job_type == AgentJob.TYPE_UPDATE_AGENT
            and job_status == AgentJob.STATUS_FAILED
            and _result_stage(_payload_result(payload)) == AgentJob.STATUS_ROLLBACK_FAILED
        ):
            job_status = AgentJob.STATUS_ROLLBACK_FAILED
            payload = {**payload, 'status': job_status}
            payload_hash = _payload_sha256(payload)
        if job_id and job is None:
            create_audit_event(
                event_type='job.result_rejected',
                title='Resultado de job rejeitado',
                description=f'Resultado recebido para job desconhecido em {machine.hostname}.',
                severity=AuditEvent.SEVERITY_WARNING,
                actor_type=AuditEvent.ACTOR_AGENT,
                actor_name='NightOwlAgent',
                endpoint=machine,
                metadata={'job_id': str(job_id), 'status': job_status},
            )
            return Response(
                {
                    'error': 'job_not_found',
                    'detail': 'Job nao encontrado para este endpoint.',
                    'machine_id': machine.machine_id or str(machine.id),
                    'job_id': str(job_id),
                },
                status=status.HTTP_404_NOT_FOUND,
            )
        expected_update_restart = _is_expected_update_restart_interruption(job, job_status, payload)
        if expected_update_restart:
            payload = _coerce_expected_update_restart_payload(payload)
            job_status = AgentJob.STATUS_RUNNING
            create_audit_event(
                event_type='update.awaiting_reconciliation',
                title='Update aguardando reconciliacao',
                description=f'{machine.hostname} reiniciou durante update_agent; aguardando resultado final do updater.',
                severity=AuditEvent.SEVERITY_INFO,
                actor_type=AuditEvent.ACTOR_AGENT,
                actor_name='NightOwlAgent',
                endpoint=machine,
                metadata={
                    'job_id': str(job_id),
                    'result_id': result_id,
                    'previous_status': 'interrupted',
                    'error_code': 'JOB_INTERRUPTED',
                },
            )
        receipt = None
        late_rollback = _is_late_update_rollback_resolution(job, job_status, payload)
        late_timed_out_update_completion = _is_late_timed_out_update_completion(
            job, job_status, payload, result_id,
        )
        if (
            late_timed_out_update_completion
            and AgentJobResultReceipt.objects.filter(job=job, conflict_count__gt=0).exists()
        ):
            late_timed_out_update_completion = False
        windows_update_late_resolution = False
        printer_operation_late_resolution = False
        if (job is not None and job.job_type == AgentJob.TYPE_OPERATIONAL_ACTION
                and isinstance(job.payload, dict)
                and job.payload.get('action_id') in {'windows_update_install', 'disk_cleanup'}
                and job_status == AgentJob.STATUS_COMPLETED):
            from .operational_actions import validate_completion
            try:
                validate_completion(job, _payload_result(payload))
            except ValueError:
                return Response({'error': 'action_confirmation_invalid'}, status=400)
            windows_update_late_resolution = bool(
                result_id and (job.dispatched_at or job.started_at)
                and job.status in {AgentJob.STATUS_TIMED_OUT, AgentJob.STATUS_INTERRUPTED,
                                   AgentJob.STATUS_EXPIRED, AgentJob.STATUS_FAILED,
                                   AgentJob.STATUS_CANCELLED})
        if (job is not None and job.job_type == AgentJob.TYPE_OPERATIONAL_ACTION
                and isinstance(job.payload, dict)
                and job.payload.get('action_id') == 'printer_profile_operation'
                and job_status == AgentJob.STATUS_COMPLETED):
            from .operational_actions import validate_completion
            from .printer_operations import can_accept_late_result
            try:
                validate_completion(job, _payload_result(payload))
            except ValueError:
                return Response({'error': 'action_confirmation_invalid'}, status=400)
            printer_operation_late_resolution = bool(
                result_id and can_accept_late_result(job, _payload_result(payload)))
        if result_id:
            receipt = AgentJobResultReceipt.objects.filter(result_id=result_id).select_related('job', 'endpoint').first()
            if receipt:
                receipt.last_seen_at = timezone.now()
                if (
                    late_timed_out_update_completion
                    and (
                        receipt.job_id != job.id
                        or receipt.conflict_count
                        or receipt.last_conflict_at
                        or AgentJobResultReceipt.objects.filter(job=job, conflict_count__gt=0).exists()
                    )
                ):
                    late_timed_out_update_completion = False
                if receipt.payload_sha256 != payload_hash:
                    progression_exists = receipt.progressions.filter(payload_sha256=payload_hash).exists()
                    if progression_exists and not late_timed_out_update_completion:
                        return Response(
                            {
                                'status': 'ok', 'duplicate': True, 'result_id': result_id,
                                'machine_id': machine.machine_id or str(machine.id),
                                'job_id': str(job.id), 'job_status': job.status, 'updated': False,
                            },
                            status=status.HTTP_200_OK,
                        )
                    same_job_progression = (
                        job is not None
                        and receipt.job_id == job.id
                        and receipt.conflict_count == 0
                        and receipt.last_conflict_at is None
                        and (
                            job.status not in RESULT_FINAL_STATUSES
                            or _is_update_interrupted_resolution(job, job_status)
                            or late_rollback
                            or late_timed_out_update_completion
                            or windows_update_late_resolution
                            or printer_operation_late_resolution
                        )
                        and job_status in RESULT_FINAL_STATUSES
                    )
                    if same_job_progression:
                        if not progression_exists:
                            AgentJobResultReceiptProgression.objects.create(
                                receipt=receipt,
                                payload_sha256=payload_hash,
                                payload=_sanitize_agent_payload(payload),
                                job_status=job_status,
                                update_id=str(_payload_result(payload).get('update_id') or ''),
                            )
                        receipt.save(update_fields=['last_seen_at'])
                    else:
                        receipt.conflict_count += 1
                        receipt.last_conflict_at = timezone.now()
                        receipt.save(update_fields=['last_seen_at', 'conflict_count', 'last_conflict_at'])
                        create_audit_event(
                            event_type='job.result_conflict',
                            title='Conflito de idempotencia em resultado de job',
                            description=f'Resultado {result_id} reenviado com payload diferente.',
                            severity=AuditEvent.SEVERITY_CRITICAL,
                            actor_type=AuditEvent.ACTOR_AGENT,
                            actor_name='NightOwlAgent',
                            endpoint=machine,
                            metadata={'job_id': str(job_id), 'result_id': result_id},
                        )
                        return Response(
                            {
                                'error': 'idempotency_conflict',
                                'detail': 'result_id ja recebido com payload diferente.',
                                'result_id': result_id,
                                'job_id': str(job_id),
                            },
                            status=status.HTTP_409_CONFLICT,
                        )
                else:
                    receipt.save(update_fields=['last_seen_at'])
                    if not late_timed_out_update_completion:
                        return Response(
                            {
                                'status': 'ok',
                                'duplicate': True,
                                'result_id': result_id,
                                'machine_id': machine.machine_id or str(machine.id),
                                'job_id': str(receipt.job_id or job_id),
                                'job_status': receipt.job.status if receipt.job else job_status,
                                'updated': False,
                            },
                            status=status.HTTP_200_OK,
                        )
        if (job is not None and job.job_type == AgentJob.TYPE_INSTALL_SOFTWARE
                and isinstance(job.payload, dict) and job.payload.get('schema_version') == 2
                and job.status not in {AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING}):
            create_audit_event(
                event_type='job.result_rejected',
                title='Resultado de operacao de software rejeitado',
                description='Resultado recebido antes do despacho ou fora do estado operacional permitido.',
                severity=AuditEvent.SEVERITY_WARNING,
                actor_type=AuditEvent.ACTOR_AGENT,
                actor_name='NightOwlAgent',
                endpoint=machine,
                metadata={'job_id': str(job.id), 'status': job_status,
                          'job_status': job.status, 'reason': 'software_operation_not_dispatched'},
            )
            return Response({'error': 'software_operation_not_dispatched'}, status=status.HTTP_409_CONFLICT)
        software_operation_error_code = ''
        if (job is not None and job.job_type == AgentJob.TYPE_INSTALL_SOFTWARE
                and isinstance(job.payload, dict) and job.payload.get('schema_version') == 2):
            freeform = ('stdout', 'stderr', 'error_message')
            result = _payload_result(payload)
            if any(payload.get(field) not in (None, '') for field in freeform):
                return Response({'error': 'software_operation_result_invalid'}, status=400)
            if job_status in {
                AgentJob.STATUS_FAILED, AgentJob.STATUS_TIMED_OUT, AgentJob.STATUS_INTERRUPTED,
                AgentJob.STATUS_UNSUPPORTED, AgentJob.STATUS_INVALID_PARAMETERS,
                AgentJob.STATUS_EXPIRED, AgentJob.STATUS_CANCELLED,
            }:
                from .software_operation_contract import validate_software_operation_failure
                try:
                    software_operation_error_code = validate_software_operation_failure(job, result)
                except ValueError:
                    return Response({'error': 'software_operation_result_invalid'}, status=400)
        if job:
            incoming_status = job_status if job_status in dict(AgentJob.STATUS_CHOICES) else AgentJob.STATUS_FAILED
            if job.job_type == 'operational_action' and incoming_status == AgentJob.STATUS_COMPLETED:
                from .operational_actions import validate_completion
                try:
                    validate_completion(job, _payload_result(payload))
                except ValueError:
                    return Response({'error': 'action_confirmation_invalid'}, status=400)
            if job.job_type in ('collect_services', AgentJob.TYPE_COLLECT_PRINTERS, 'install_software') and incoming_status == AgentJob.STATUS_COMPLETED:
                from .internal_jobs import validate_internal_completion
                try:
                    validate_internal_completion(job,_payload_result(payload))
                except ValueError:
                    return Response({'error':'internal_confirmation_invalid'},status=400)
            if job.job_type == AgentJob.TYPE_CONFIGURE_TELEMETRY and incoming_status == AgentJob.STATUS_COMPLETED:
                from .telemetry_configuration import validate_completion
                try:
                    validate_completion(job, _payload_result(payload))
                except ValueError:
                    return Response({'error': 'telemetry_confirmation_invalid'}, status=status.HTTP_400_BAD_REQUEST)
            if job.status in RESULT_FINAL_STATUSES and not (
                _is_update_interrupted_resolution(job, incoming_status) or late_rollback
                or late_timed_out_update_completion
                or windows_update_late_resolution or printer_operation_late_resolution
            ):
                logger.info(
                    'job.result.ignored_final_job endpoint_id=%s job_id=%s current_status=%s incoming_status=%s',
                    machine.id,
                    job.id,
                    job.status,
                    incoming_status,
                )
                if result_id:
                    AgentJobResultReceipt.objects.create(
                        result_id=result_id,
                        job=job,
                        endpoint=machine,
                        payload_sha256=payload_hash,
                        first_payload=_sanitize_agent_payload(payload),
                    )
                return Response(
                    {
                        'status': 'ok',
                        'ignored': True,
                        'reason': 'job_already_final',
                        'result_id': result_id,
                        'machine_id': machine.machine_id or str(machine.id),
                        'job_id': str(job.id),
                        'job_status': job.status,
                    },
                    status=status.HTTP_200_OK,
                )
            previous_status = job.status
            previous_error_code = str(job.error_code or '').upper()
            previous_finished_at = job.finished_at
            previous_stage = _result_stage(job.result if isinstance(job.result, dict) else {})
            if (
                job.job_type == AgentJob.TYPE_UPDATE_AGENT
                and incoming_status == AgentJob.STATUS_COMPLETED
                and (
                    previous_status == AgentJob.STATUS_INTERRUPTED
                    or (previous_status == AgentJob.STATUS_FAILED and str(job.error_code or '').upper() == 'JOB_INTERRUPTED')
                    or previous_stage in {'awaiting_reconciliation', 'restarting'}
                )
                and not _update_completion_health_confirmed(job, payload)
            ):
                payload = _coerce_expected_update_restart_payload(payload)
                job_status = AgentJob.STATUS_RUNNING
                incoming_status = AgentJob.STATUS_RUNNING
                create_audit_event(
                    event_type='update.reconciliation_waiting_health_check',
                    title='Update aguardando health check',
                    description=f'Resultado completed de update_agent recebido sem confirmacao de versao/saude para {machine.hostname}.',
                    severity=AuditEvent.SEVERITY_WARNING,
                    actor_type=AuditEvent.ACTOR_AGENT,
                    actor_name='NightOwlAgent',
                    endpoint=machine,
                    metadata={
                        'job_id': str(job.id),
                        'result_id': result_id,
                        'previous_status': previous_status,
                        'previous_stage': previous_stage,
                    },
                )
            if job.job_type == AgentJob.TYPE_UPDATE_AGENT and incoming_status == AgentJob.STATUS_COMPLETED:
                payload, target_not_installed = _coerce_update_target_not_installed_payload(job, payload)
                if target_not_installed:
                    job_status = AgentJob.STATUS_FAILED
                    incoming_status = AgentJob.STATUS_FAILED
                    create_audit_event(
                        event_type='update.target_not_installed',
                        title='Update finalizado sem instalar versao solicitada',
                        description=f'Updater terminou sem instalar a versao solicitada em {machine.hostname}.',
                        severity=AuditEvent.SEVERITY_WARNING,
                        actor_type=AuditEvent.ACTOR_AGENT,
                        actor_name='NightOwlAgent',
                        endpoint=machine,
                        metadata={
                            'job_id': str(job.id),
                            'result_id': result_id,
                            'target_version': _explicit_update_target(job),
                            'installed_version': _update_installed_version(payload),
                            'reason': (_payload_result(payload) or {}).get('original_reason', ''),
                            'available_version': (_payload_result(payload) or {}).get('available_version', ''),
                        },
                    )
            job.status = job_status if job_status in dict(AgentJob.STATUS_CHOICES) else AgentJob.STATUS_FAILED
            job.started_at = _parse_agent_datetime(payload.get('started_at'), job.started_at)
            if job.status in RESULT_FINAL_STATUSES:
                job.finished_at = _parse_agent_datetime(payload.get('finished_at'), timezone.now())
            job.duration_seconds = payload.get('duration_seconds')
            job.exit_code = payload.get('exit_code')
            cleanup_job = (job.job_type == AgentJob.TYPE_OPERATIONAL_ACTION
                           and isinstance(job.payload, dict)
                           and job.payload.get('action_id') == 'disk_cleanup')
            sanitized_payload = _sanitize_agent_payload(payload, max_list_items=200 if cleanup_job else 100)
            job.stdout = _sanitize_agent_text(payload.get('stdout'))
            job.stderr = _sanitize_agent_text(payload.get('stderr'))
            job.result = sanitized_payload.get('result') or {}
            job.error_message = _sanitize_agent_text(payload.get('error_message'))
            job.result_id = result_id or job.result_id
            job.correlation_id = payload.get('correlation_id') or job.correlation_id
            job.attempt = payload.get('attempt') or job.attempt or 1
            job.timeout_seconds = payload.get('timeout_seconds') or job.timeout_seconds
            nested_output = job.result.get('output') if isinstance(job.result, dict) else None
            job.error_code = (
                payload.get('error_code')
                or (job.result.get('error_code') if isinstance(job.result, dict) else '')
                or (nested_output.get('error_code') if isinstance(nested_output, dict) else '')
                or software_operation_error_code
                or ''
            )
            job.output_truncated = bool(payload.get('output_truncated') or (job.result.get('output_truncated') if isinstance(job.result, dict) else False))
            job.result_received_at = timezone.now()
            job.save(update_fields=[
                'status',
                'started_at',
                'finished_at',
                'duration_seconds',
                'exit_code',
                'stdout',
                'stderr',
                'result',
                'result_id',
                'correlation_id',
                'attempt',
                'timeout_seconds',
                'error_code',
                'output_truncated',
                'error_message',
                'result_received_at',
                'updated_at',
            ])
            if (job.job_type == AgentJob.TYPE_OPERATIONAL_ACTION and isinstance(job.payload, dict)
                    and job.payload.get('action_id') == 'windows_restart'
                    and isinstance(job.payload.get('restart_context'), dict)):
                from .restart_management import reconcile_restart_job, reconcile_restart_job_failure
                if job.status == AgentJob.STATUS_COMPLETED:
                    reconcile_restart_job(job, job.result)
                elif job.status in {AgentJob.STATUS_FAILED, AgentJob.STATUS_TIMED_OUT,
                                    AgentJob.STATUS_INTERRUPTED, AgentJob.STATUS_CANCELLED}:
                    reconcile_restart_job_failure(job)
            if (job.job_type == AgentJob.TYPE_OPERATIONAL_ACTION and job.status == AgentJob.STATUS_COMPLETED
                    and isinstance(job.payload, dict) and job.payload.get('action_id') in {'windows_update_install', 'disk_cleanup'}
                    and isinstance(job.payload.get('policy_context'), dict)):
                from .execution_policies import record_local_condition_result
                record_local_condition_result(job, job.result)
            elif (job.job_type == AgentJob.TYPE_OPERATIONAL_ACTION
                    and job.status in {AgentJob.STATUS_FAILED, AgentJob.STATUS_TIMED_OUT,
                                       AgentJob.STATUS_INTERRUPTED, AgentJob.STATUS_CANCELLED}
                    and isinstance(job.payload, dict) and job.payload.get('action_id') in {'windows_update_install', 'disk_cleanup'}
                    and isinstance(job.payload.get('policy_context'), dict)):
                from .execution_policies import record_windows_update_policy_job_failure
                record_windows_update_policy_job_failure(job)
            if job.job_type == AgentJob.TYPE_SYNC_SOFTWARE_PUBLISHER_POLICY and job.status in RESULT_FINAL_STATUSES:
                from .software_publisher_policy import record_policy_sync_result
                record_policy_sync_result(job, payload)
            if job.status == AgentJob.STATUS_COMPLETED and isinstance(job.result, dict):
                collection_type = {
                    AgentJob.TYPE_FORCE_INVENTORY: 'full_inventory',
                    AgentJob.TYPE_COLLECT_DISKS: 'disk',
                    AgentJob.TYPE_COLLECT_SECURITY: 'security',
                    AgentJob.TYPE_COLLECT_SOFTWARE: 'software',
                    AgentJob.TYPE_WINDOWS_UPDATE_SCAN: 'patches',
                    AgentJob.TYPE_COLLECT_PRINTERS: 'printer_inventory',
                }.get(job.job_type)
                if collection_type:
                    try:
                        collection_payload = _collection_payload_from_job_result(job, payload.get('result'))
                    except ValueError as exc:
                        logger.warning(
                            'job.result.collection_skipped job_id=%s job_type=%s reason=%s',
                            job.id, job.job_type, exc,
                        )
                    else:
                        try:
                            collected = record_collection(machine=machine, collection_type=collection_type,
                                                          payload=collection_payload)
                            if job.payload.get('asset_validation') is True:
                                from .models import AssetHardwareObservation
                                validation = AssetHardwareObservation.objects.filter(
                                    endpoint=machine, snapshot_id=collected.pk,
                                ).values_list('state', flat=True).first()
                                job.result = {**job.result, 'asset_validation': validation or 'inventory_not_observed'}
                                job.save(update_fields=['result'])
                        except Exception:
                            logger.exception('Failed to persist job result collection for job_id=%s', job.id)
            if job.job_type == AgentJob.TYPE_UPDATE_AGENT:
                logger.info(
                    'update_agent job result endpoint_id=%s job_id=%s status=%s exit_code=%s',
                    machine.id,
                    job.id,
                    job.status,
                    job.exit_code,
                )
                if job.status == AgentJob.STATUS_COMPLETED:
                    installed_version = _update_installed_version(payload)
                    if installed_version and installed_version != (machine.agent_version or ''):
                        old_agent_version = machine.agent_version or ''
                        machine.agent_version = installed_version
                        if not machine.agent_mode:
                            machine.agent_mode = 'dotnet-service'
                        machine.save(update_fields=['agent_version', 'agent_mode', 'updated_at'])
                        create_audit_event(
                            event_type='agent.version.updated_from_update_result',
                            title='Versao do agente atualizada pelo resultado de update',
                            description=f'Versao do agente em {machine.hostname} mudou de {old_agent_version or "-"} para {installed_version}.',
                            severity=AuditEvent.SEVERITY_INFO,
                            actor_type=AuditEvent.ACTOR_AGENT,
                            actor_name='NightOwlAgent',
                            endpoint=machine,
                            metadata={
                                'job_id': str(job.id),
                                'result_id': result_id,
                                'old_version': old_agent_version,
                                'new_version': installed_version,
                            },
                        )
                if late_rollback:
                    if job.status == AgentJob.STATUS_ROLLED_BACK:
                        restored_version = _update_installed_version(payload)
                        if restored_version != (machine.agent_version or ''):
                            machine.agent_version = restored_version
                            machine.save(update_fields=['agent_version', 'updated_at'])
                    create_audit_event(
                        event_type='agent.update.late_rollback_reconciled',
                        title='Rollback tardio reconciliado',
                        description=f'Resultado de rollback de update_agent reconciliado para {machine.hostname}.',
                        severity=AuditEvent.SEVERITY_WARNING,
                        actor_type=AuditEvent.ACTOR_AGENT,
                        actor_name='NightOwlAgent',
                        endpoint=machine,
                        metadata={
                            'job_id': str(job.id),
                            'update_id': str(job.result.get('update_id') or ''),
                            'from_version': str(job.result.get('previous_version') or ''),
                            'target_version': str(job.result.get('target_version') or ''),
                            'active_version': _update_installed_version(payload),
                            'error_code': job.error_code,
                            'final_status': job.status,
                        },
                    )
                if (
                    job.status in {
                        AgentJob.STATUS_COMPLETED,
                        AgentJob.STATUS_FAILED,
                        AgentJob.STATUS_ROLLED_BACK,
                        AgentJob.STATUS_ROLLBACK_FAILED,
                    }
                    and (
                        previous_status == AgentJob.STATUS_INTERRUPTED
                        or (previous_status == AgentJob.STATUS_FAILED and previous_error_code == 'JOB_INTERRUPTED')
                        or previous_stage in {'awaiting_reconciliation', 'restarting'}
                        or (previous_status == AgentJob.STATUS_TIMED_OUT and late_timed_out_update_completion)
                    )
                ):
                    create_audit_event(
                        event_type='update.reconciled',
                        title=(
                            'Update reconciliado apos timeout'
                            if previous_status == AgentJob.STATUS_TIMED_OUT and late_timed_out_update_completion
                            else 'Update reconciliado apos restart'
                        ),
                        description=f'Resultado final de update_agent reconciliado para {machine.hostname}.',
                        severity=AuditEvent.SEVERITY_SUCCESS if job.status == AgentJob.STATUS_COMPLETED else AuditEvent.SEVERITY_WARNING,
                        actor_type=AuditEvent.ACTOR_AGENT,
                        actor_name='NightOwlAgent',
                        endpoint=machine,
                        metadata={
                            'job_id': str(job.id),
                            'result_id': result_id,
                            'previous_status': previous_status,
                            'previous_error_code': previous_error_code,
                            'previous_finished_at': previous_finished_at.isoformat() if previous_finished_at else None,
                            'previous_stage': previous_stage,
                            'reconciliation_source': 'authenticated_late_result' if late_timed_out_update_completion else 'agent_final_result',
                            'final_status': job.status,
                            'error_code': job.error_code,
                            'target_version': job.payload.get('target_version', '') if isinstance(job.payload, dict) else '',
                            'installed_version': job.result.get('installed_version', '') if isinstance(job.result, dict) else '',
                            'health_check_confirmed': bool(job.result.get('health_check_confirmed')) if isinstance(job.result, dict) else False,
                        },
                    )
            if job.job_type == AgentJob.TYPE_UNINSTALL_AGENT and job.status in RESULT_FINAL_STATUSES:
                mode = ''
                result_payload = job.result if isinstance(job.result, dict) else {}
                if isinstance(job.result, dict):
                    mode = str(job.result.get('mode') or '')
                uninstall_request = getattr(job, 'uninstall_request', None)
                if uninstall_request:
                    if uninstall_request.mode == AgentUninstallRequest.MODE_PURGE:
                        from .agent_removal import record_purge_result
                        record_purge_result(job, result_id)
                    if job.status == AgentJob.STATUS_COMPLETED:
                        uninstall_request.mark_completed(AgentUninstallRequest.STATUS_COMPLETED)
                    else:
                        uninstall_request.mark_completed(AgentUninstallRequest.STATUS_FAILED, job.error_code, job.error_message)
                create_audit_event(
                    event_type='agent.uninstall.result_received',
                    title='Resultado de uninstall_agent recebido',
                    description=f'Resultado {job.status} de uninstall_agent recebido para {machine.hostname}.',
                    severity=AuditEvent.SEVERITY_SUCCESS if job.status == AgentJob.STATUS_COMPLETED else AuditEvent.SEVERITY_WARNING,
                    actor_type=AuditEvent.ACTOR_AGENT,
                    actor_name='NightOwlAgent',
                    endpoint=machine,
                    metadata={
                        'job_id': str(job.id),
                        'result_id': result_id,
                        'mode': mode,
                        'status': job.status,
                        'error_code': job.error_code,
                        'request_id': str(uninstall_request.id) if uninstall_request else '',
                    },
                )
                if job.status == AgentJob.STATUS_COMPLETED and mode == 'uninstall':
                    previous_version = machine.agent_version or ''
                    machine.last_installed_agent_version = previous_version
                    machine.agent_lifecycle_status = AgentMachine.STATUS_UNINSTALLED
                    machine.status = AgentMachine.STATUS_UNINSTALLED
                    machine.agent_uninstalled_at = timezone.now()
                    machine.agent_uninstalled_by = uninstall_request.authorized_by if uninstall_request else ''
                    machine.agent_uninstall_source = uninstall_request.source if uninstall_request else 'unknown'
                    machine.save(update_fields=[
                        'last_installed_agent_version',
                        'agent_lifecycle_status',
                        'status',
                        'agent_uninstalled_at',
                        'agent_uninstalled_by',
                        'agent_uninstall_source',
                        'updated_at',
                    ])
                    create_audit_event(
                        event_type='agent.uninstall.completed',
                        title='Agente desinstalado',
                        description=f'Agente NightOwl desinstalado em {machine.hostname}.',
                        severity=AuditEvent.SEVERITY_SUCCESS,
                        actor_type=AuditEvent.ACTOR_AGENT,
                        actor_name='NightOwlAgent',
                        endpoint=machine,
                        metadata={
                            'job_id': str(job.id),
                            'result_id': result_id,
                            'request_id': str(uninstall_request.id) if uninstall_request else '',
                            'source': uninstall_request.source if uninstall_request else '',
                            'authorized_by': uninstall_request.authorized_by if uninstall_request else '',
                            'previous_version': previous_version,
                            'binary_removed': bool(result_payload.get('binary_removed')),
                            'persistent_data_preserved': bool(result_payload.get('persistent_data_preserved')),
                        },
                    )
                if job.status == AgentJob.STATUS_COMPLETED and mode == 'purge':
                    previous_version = machine.agent_version or ''
                    machine.last_installed_agent_version = previous_version
                    machine.status = AgentMachine.STATUS_UNINSTALLED
                    machine.agent_lifecycle_status = 'purged'
                    machine.agent_uninstalled_at = timezone.now()
                    machine.agent_uninstalled_by = uninstall_request.authorized_by if uninstall_request else ''
                    machine.agent_uninstall_source = uninstall_request.source if uninstall_request else 'unknown'
                    machine.save(update_fields=[
                        'last_installed_agent_version',
                        'status',
                        'agent_lifecycle_status',
                        'agent_uninstalled_at',
                        'agent_uninstalled_by',
                        'agent_uninstall_source',
                        'updated_at',
                    ])
                    create_audit_event(
                        event_type='agent.purge.confirmed',
                        title='Purge do agente confirmado',
                        description=f'Endpoint {machine.hostname} marcado como purgado apos confirmacao do agente.',
                        severity=AuditEvent.SEVERITY_WARNING,
                        actor_type=AuditEvent.ACTOR_SYSTEM,
                        actor_name='Sistema',
                        endpoint=machine,
                        metadata={
                            'job_id': str(job.id),
                            'result_id': result_id,
                            'request_id': str(uninstall_request.id) if uninstall_request else '',
                            'source': uninstall_request.source if uninstall_request else '',
                            'authorized_by': uninstall_request.authorized_by if uninstall_request else '',
                            'previous_version': previous_version,
                            'binary_removed': bool(result_payload.get('binary_removed')),
                            'persistent_data_preserved': bool(result_payload.get('persistent_data_preserved')),
                        },
                    )
            if job.job_type == AgentJob.TYPE_REPAIR_AGENT and job.status in RESULT_FINAL_STATUSES:
                result_payload = job.result if isinstance(job.result, dict) else {}
                create_audit_event(
                    event_type='agent.repair.result_received',
                    title='Resultado de repair_agent recebido',
                    description=f'Resultado {job.status} de repair_agent recebido para {machine.hostname}.',
                    severity=AuditEvent.SEVERITY_SUCCESS if job.status == AgentJob.STATUS_COMPLETED else AuditEvent.SEVERITY_WARNING,
                    actor_type=AuditEvent.ACTOR_AGENT,
                    actor_name='NightOwlAgent',
                    endpoint=machine,
                    metadata={
                        'job_id': str(job.id),
                        'result_id': result_id,
                        'status': job.status,
                        'error_code': job.error_code,
                        'installed_version': result_payload.get('installed_version', ''),
                        'previous_version': result_payload.get('previous_version', ''),
                        'identity_preserved': bool(result_payload.get('identity_preserved')),
                        'enrollment_performed': bool(result_payload.get('enrollment_performed')),
                        'health_ok': bool(result_payload.get('health_ok')),
                    },
                )
            logger.info(
                'job.result.received endpoint_id=%s job_id=%s job_type=%s status=%s exit_code=%s',
                machine.id,
                job.id,
                job.job_type,
                job.status,
                job.exit_code,
            )
            if job.status == AgentJob.STATUS_FAILED:
                logger.warning(
                    'job.failed endpoint_id=%s job_id=%s job_type=%s error=%s',
                    machine.id,
                    job.id,
                    job.job_type,
                    job.error_message,
                )
        if result_id and receipt is None:
            AgentJobResultReceipt.objects.create(
                result_id=result_id,
                job=job,
                endpoint=machine,
                payload_sha256=payload_hash,
                first_payload=_sanitize_agent_payload(payload),
            )
        event_type = (
            'job.completed' if job_status == 'completed'
            else 'job.interrupted' if job_status == 'interrupted'
            else 'update.rolled_back' if job_status == 'rolled_back'
            else 'update.rollback_failed' if job_status == 'rollback_failed'
            else 'job.failed' if job_status in {'failed', 'timed_out', 'expired', 'unsupported', 'invalid_parameters'}
            else 'job.result_received'
        )
        severity = (
            AuditEvent.SEVERITY_SUCCESS if job_status in {'completed', 'duplicate'}
            else AuditEvent.SEVERITY_CRITICAL if job_status in {'rollback_failed'}
            else AuditEvent.SEVERITY_WARNING if job_status in {'failed', 'expired', 'timed_out', 'interrupted', 'rolled_back', 'unsupported', 'invalid_parameters'}
            else AuditEvent.SEVERITY_INFO
        )
        create_audit_event(
            event_type=event_type,
            title='Resultado de job recebido',
            description=f'Resultado {job_status} recebido de {machine.hostname}.',
            severity=severity,
            actor_type=AuditEvent.ACTOR_AGENT,
            actor_name='NightOwlAgent',
            endpoint=machine,
            metadata={
                'job_id': str(job_id),
                'result_id': result_id,
                'correlation_id': payload.get('correlation_id') or '',
                'job_type': payload.get('job_type') or '',
                'status': job_status,
                'attempt': payload.get('attempt'),
                'timeout_seconds': payload.get('timeout_seconds'),
                'duration_seconds': payload.get('duration_seconds'),
                'exit_code': payload.get('exit_code'),
                'error_code': payload.get('error_code') or '',
                'output_truncated': bool(payload.get('output_truncated')),
                'result': (_sanitize_agent_payload(payload).get('result') or {}),
                'error_message': _sanitize_agent_text(payload.get('error_message')),
            },
        )
        return Response(
            {
                'status': 'ok',
                'machine_id': machine.machine_id or str(machine.id),
                'job_id': str(job_id),
                'result_id': result_id,
                'job_status': job.status if job else job_status,
                'updated': bool(job),
                'finished_at': job.finished_at.isoformat() if job and job.finished_at else None,
            },
            status=status.HTTP_200_OK,
        )


class AgentEnrollView(APIView):
    authentication_classes = []
    permission_classes = []

    def _log_enrollment(self, request, payload, enrollment_token=None, endpoint=None, status_value='error', message='', metadata=None):
        return AgentEnrollmentLog.objects.create(
            enrollment_token=enrollment_token,
            endpoint=endpoint,
            hostname=(payload or {}).get('hostname', ''),
            domain=(payload or {}).get('domain', ''),
            serial_number=(payload or {}).get('serial_number', ''),
            ip_address=get_client_ip(request),
            status=status_value,
            message=message,
            metadata=metadata or {},
        )

    def _error(self, request, payload, status_value, error_code, detail, http_status, enrollment_token=None, endpoint=None, metadata=None):
        self._log_enrollment(
            request=request,
            payload=payload,
            enrollment_token=enrollment_token,
            endpoint=endpoint,
            status_value=status_value,
            message=str(detail),
            metadata=metadata,
        )
        body = {'error': error_code, 'detail': detail}
        if metadata and metadata.get('reason'):
            body['reason'] = metadata['reason']
        return Response(body, status=http_status)

    def _find_machine(self, machine_id, hostname, domain, serial_number):
        return find_enrollment_machine(machine_id, hostname, domain)

    def _identity_error(self, request, payload, error, enrollment_token=None, endpoint=None):
        create_audit_event(
            event_type='endpoint.identity_conflict', title='Enrollment de identidade rejeitado',
            description='Identidade nao comprovada; credenciais e endpoint preservados.',
            severity=AuditEvent.SEVERITY_WARNING, actor_type=AuditEvent.ACTOR_AGENT,
            actor_name='NightOwlAgent installer', endpoint=endpoint,
            metadata={'code': error.code, 'source': 'enrollment'}, request=request,
        )
        return self._error(request, payload, AgentEnrollmentLog.STATUS_DENIED,
                           error.code, 'Identidade nao comprovada; revisao necessaria.',
                           status.HTTP_409_CONFLICT, enrollment_token=enrollment_token,
                           endpoint=endpoint, metadata={'code': error.code})

    def _validate_enrollment_token(self, request, payload, token_value):
        if not token_value.startswith('enroll_'):
            return None, self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_INVALID_TOKEN,
                'invalid_enrollment_token',
                'Enrollment token invalido.',
                status.HTTP_401_UNAUTHORIZED,
            )

        token_hash = hash_enrollment_token(token_value)
        enrollment_token = AgentEnrollmentToken.objects.select_for_update().filter(token_hash=token_hash).first()
        if enrollment_token is None:
            return None, self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_INVALID_TOKEN,
                'invalid_enrollment_token',
                'Enrollment token invalido.',
                status.HTTP_401_UNAUTHORIZED,
            )

        token_error = self._validate_enrollment_token_state(request, payload, enrollment_token)
        if token_error:
            return None, token_error
        return enrollment_token, None

    def _validate_deployment_token(self, request, payload, token_value):
        if not token_value.startswith('deploy_'):
            return None, self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_INVALID_TOKEN,
                'invalid_deployment_token',
                'Deployment token invalido.',
                status.HTTP_401_UNAUTHORIZED,
            )
        deployment_token = AgentDeploymentToken.objects.select_for_update().filter(
            token_hash=hash_enrollment_token(token_value),
        ).first()
        if deployment_token is None:
            return None, self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_INVALID_TOKEN,
                'invalid_deployment_token',
                'Deployment token invalido.',
                status.HTTP_401_UNAUTHORIZED,
            )
        if deployment_token.is_expired:
            if deployment_token.status != AgentDeploymentToken.STATUS_EXPIRED:
                deployment_token.status = AgentDeploymentToken.STATUS_EXPIRED
                deployment_token.save(update_fields=['status'])
            return None, self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_EXPIRED,
                'deployment_token_expired',
                'Deployment token expirado.',
                status.HTTP_403_FORBIDDEN,
                metadata={'deployment_id': str(deployment_token.id), 'token_prefix': deployment_token.prefix},
            )
        if deployment_token.status not in {AgentDeploymentToken.STATUS_WAITING, AgentDeploymentToken.STATUS_INSTALLING}:
            return None, self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_USAGE_LIMIT_REACHED,
                'deployment_token_used',
                'Deployment token ja utilizado.',
                status.HTTP_403_FORBIDDEN,
                metadata={'deployment_id': str(deployment_token.id), 'token_prefix': deployment_token.prefix},
            )
        if deployment_token.is_used:
            return None, self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_USAGE_LIMIT_REACHED,
                'deployment_token_used',
                'Deployment token ja utilizado.',
                status.HTTP_403_FORBIDDEN,
                metadata={'deployment_id': str(deployment_token.id), 'token_prefix': deployment_token.prefix},
            )
        if deployment_token.platform != AgentDeploymentToken.PLATFORM_WINDOWS:
            return None, self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_DENIED,
                'deployment_platform_invalid',
                'Deployment token nao autorizado para esta plataforma.',
                status.HTTP_403_FORBIDDEN,
                metadata={'deployment_id': str(deployment_token.id), 'platform': deployment_token.platform},
            )
        metadata = deployment_token.metadata or {}
        if metadata.get('manual_install_kind') or metadata.get('batch_id'):
            from dashboard.views import _deployment_release_is_usable, _usable_deployment_trust_bundle
            trust = _usable_deployment_trust_bundle()
            if (not trust or deployment_token.release.status not in ('published', 'paused') or
                    not _deployment_release_is_usable(deployment_token.release, trust)):
                return None, self._error(request, payload, AgentEnrollmentLog.STATUS_DENIED,
                    'deployment_release_unavailable', 'Release ou trust indisponivel.', status.HTTP_403_FORBIDDEN)
            if str(payload.get('agent_version') or '') != deployment_token.release.version:
                return None, self._error(request, payload, AgentEnrollmentLog.STATUS_DENIED,
                    'deployment_release_mismatch', 'Release do deployment nao corresponde ao instalador.', status.HTTP_403_FORBIDDEN)
            if metadata.get('allowed_domain') and normalized_domain(payload.get('domain')) != normalized_domain(metadata['allowed_domain']):
                return None, self._error(request, payload, AgentEnrollmentLog.STATUS_DENIED,
                    'deployment_domain_mismatch', 'Dominio informado nao corresponde ao lote.', status.HTTP_403_FORBIDDEN)
        target = deployment_token.metadata.get('target_fqdn') if deployment_token.metadata.get('remote_install_job_id') else None
        if target:
            hostname = str(payload.get('hostname') or '').strip().rstrip('.').casefold()
            domain = str(payload.get('domain') or '').strip().rstrip('.').casefold()
            reported = hostname if '.' in hostname else f'{hostname}.{domain}'
            expected_hostname = str(deployment_token.metadata.get('target_hostname') or '').casefold()
            fqdn = str(payload.get('fqdn') or '').strip().rstrip('.').casefold()
            if (reported != str(target).rstrip('.').casefold() or
                    hostname.split('.', 1)[0] != expected_hostname or
                    (fqdn and fqdn != str(target).rstrip('.').casefold()) or
                    str(payload.get('agent_version') or '') != deployment_token.release.version):
                return None, self._error(request, payload, AgentEnrollmentLog.STATUS_DENIED,
                    'deployment_target_mismatch', 'Deployment target mismatch.', status.HTTP_403_FORBIDDEN)
        return deployment_token, None

    def _validate_enrollment_token_state(self, request, payload, enrollment_token):
        if not enrollment_token.is_active:
            return self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_INACTIVE,
                'enrollment_token_inactive',
                'Enrollment token inativo.',
                status.HTTP_403_FORBIDDEN,
                enrollment_token=enrollment_token,
            )

        if enrollment_token.is_expired:
            return self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_EXPIRED,
                'enrollment_token_expired',
                'Enrollment token expirado.',
                status.HTTP_403_FORBIDDEN,
                enrollment_token=enrollment_token,
            )

        if enrollment_token.usage_limit_reached:
            return self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_USAGE_LIMIT_REACHED,
                'enrollment_token_usage_limit_reached',
                'Enrollment token atingiu o limite de uso.',
                status.HTTP_403_FORBIDDEN,
                enrollment_token=enrollment_token,
            )
        return None

    def _validate_manual_token(self, request, payload, manual_token_value, enrollment_token=None, domain_reason='domain_not_allowed', deployment_token=None):
        if not manual_token_value.startswith('manual_'):
            return None, self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_INVALID_MANUAL_VALIDATION_TOKEN,
                'invalid_manual_validation_token',
                'Token de validacao manual invalido.',
                status.HTTP_403_FORBIDDEN,
                enrollment_token=enrollment_token,
                metadata={'reason': domain_reason},
            )

        manual_validation_token = AgentManualValidationToken.objects.select_for_update().filter(
            token_hash=hash_manual_validation_token(manual_token_value),
        ).first()
        if manual_validation_token is None:
            return None, self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_INVALID_MANUAL_VALIDATION_TOKEN,
                'invalid_manual_validation_token',
                'Token de validacao manual invalido.',
                status.HTTP_403_FORBIDDEN,
                enrollment_token=enrollment_token,
                metadata={'reason': domain_reason},
            )

        bound = manual_validation_token.deployment or AgentDeploymentToken.objects.filter(
            metadata__manual_validation_id=str(manual_validation_token.pk)).first()
        if bound and (deployment_token is None or bound.pk != deployment_token.pk):
            return None, self._error(request, payload, AgentEnrollmentLog.STATUS_INVALID_MANUAL_VALIDATION_TOKEN,
                'invalid_manual_validation_token', 'Token manual pertence a outro deployment.', status.HTTP_403_FORBIDDEN)

        if enrollment_token and manual_validation_token.enrollment_token_id and manual_validation_token.enrollment_token_id != enrollment_token.id:
            return None, self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_INVALID_MANUAL_VALIDATION_TOKEN,
                'invalid_manual_validation_token',
                'Token de validacao manual nao pertence a este enrollment token.',
                status.HTTP_403_FORBIDDEN,
                enrollment_token=enrollment_token,
                metadata={'reason': domain_reason, 'manual_validation_token_prefix': manual_validation_token.prefix[:10]},
            )

        if not enrollment_token and manual_validation_token.enrollment_token_id:
            enrollment_token = manual_validation_token.enrollment_token
            token_error = self._validate_enrollment_token_state(request, payload, enrollment_token)
            if token_error:
                return None, token_error

        if not manual_validation_token.is_active:
            return None, self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_INVALID_MANUAL_VALIDATION_TOKEN,
                'invalid_manual_validation_token',
                'Token de validacao manual inativo.',
                status.HTTP_403_FORBIDDEN,
                enrollment_token=enrollment_token,
                metadata={'reason': domain_reason, 'manual_validation_token_prefix': manual_validation_token.prefix[:10]},
            )

        if manual_validation_token.is_expired:
            return None, self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_MANUAL_VALIDATION_TOKEN_EXPIRED,
                'manual_validation_token_expired',
                'Token de validacao manual expirado.',
                status.HTTP_403_FORBIDDEN,
                enrollment_token=enrollment_token,
                metadata={'reason': domain_reason, 'manual_validation_token_prefix': manual_validation_token.prefix[:10]},
            )

        if manual_validation_token.is_used:
            return None, self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_MANUAL_VALIDATION_TOKEN_USED,
                'manual_validation_token_used',
                'Token de validacao manual ja utilizado.',
                status.HTTP_403_FORBIDDEN,
                enrollment_token=enrollment_token,
                metadata={'reason': domain_reason, 'manual_validation_token_prefix': manual_validation_token.prefix[:10]},
            )
        return (manual_validation_token, enrollment_token), None

    @transaction.atomic
    def post(self, request):
        serializer = AgentEnrollmentSerializer(data=request.data)
        if not serializer.is_valid():
            logger.warning('Invalid enrollment payload: %s', serializer.errors)
            payload = request.data if isinstance(request.data, dict) else {}
            return self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_DENIED,
                'invalid_payload',
                serializer.errors,
                status.HTTP_400_BAD_REQUEST,
            )

        payload = serializer.validated_data
        domain = normalized_domain(payload.get('domain'))
        hostname = normalized_hostname(payload['hostname'], domain).upper()
        serial_number = payload.get('serial_number', '').strip()
        try:
            machine_id = normalized_machine_id(payload.get('machine_id'))
        except IdentityConflict as exc:
            return self._identity_error(request, payload, exc)
        lock_identity_registry()
        token_value = payload.get('enrollment_token', '').strip()
        manual_token_value = payload.get('manual_validation_token', '').strip()
        manual_validation_token = None
        domain_validation = 'not_required'
        enrollment_token = None
        deployment_token = None

        if token_value:
            if token_value.startswith('deploy_'):
                deployment_token, token_error = self._validate_deployment_token(request, payload, token_value)
                domain_validation = 'deployment'
            else:
                enrollment_token, token_error = self._validate_enrollment_token(request, payload, token_value)
            if token_error:
                return token_error
            if deployment_token is not None and deployment_token.metadata.get('manual_validation_id'):
                if not manual_token_value:
                    return self._error(request, payload, AgentEnrollmentLog.STATUS_MANUAL_VALIDATION_REQUIRED,
                        'manual_validation_required', 'Informe o token manual desta instalacao.', status.HTTP_403_FORBIDDEN)
                manual_result, manual_error = self._validate_manual_token(request, payload, manual_token_value, deployment_token=deployment_token)
                if manual_error:
                    return manual_error
                manual_validation_token, linked_enrollment = manual_result
                if linked_enrollment is not None or str(manual_validation_token.pk) != deployment_token.metadata['manual_validation_id']:
                    return self._error(request, payload, AgentEnrollmentLog.STATUS_INVALID_MANUAL_VALIDATION_TOKEN,
                        'invalid_manual_validation_token', 'Token manual nao corresponde ao deployment.', status.HTTP_403_FORBIDDEN)
                domain_validation = 'manual'
        elif manual_token_value:
            manual_result, manual_error = self._validate_manual_token(
                request,
                payload,
                manual_token_value,
                enrollment_token=None,
                domain_reason='manual_validation',
            )
            if manual_error:
                return manual_error
            manual_validation_token, enrollment_token = manual_result
            domain_validation = 'manual'
        else:
            bearer_machine, _ = _authenticated_bearer_machine(request)
            if bearer_machine is None:
                return self._error(
                    request, payload, AgentEnrollmentLog.STATUS_MANUAL_VALIDATION_REQUIRED,
                    'manual_validation_required', 'Informe uma autorizacao valida para esta instalacao.',
                    status.HTTP_403_FORBIDDEN, metadata={'reason': 'authorization_required'},
                )
            domain_validation = 'authenticated_agent'

        if enrollment_token and enrollment_token.name.casefold().startswith('nightowlgpo-'):
            expected_hostname = enrollment_token.name[len('NightOwlGpo-'):].strip().casefold()
            if not expected_hostname or expected_hostname != hostname.casefold():
                return self._identity_error(request, payload, IdentityConflict('enrollment_target_mismatch'), enrollment_token=enrollment_token)

        if enrollment_token and enrollment_token.allowed_domain:
            allowed_domain = enrollment_token.allowed_domain.lower()
            domain_reason = 'domain_allowed'
            if domain == allowed_domain:
                domain_validation = 'domain'
            else:
                domain_reason = 'domain_not_allowed'
                if not manual_token_value:
                    return self._error(
                        request,
                        payload,
                        AgentEnrollmentLog.STATUS_MANUAL_VALIDATION_REQUIRED,
                        'manual_validation_required',
                        'Esta maquina nao esta no dominio autorizado. Informe um token de validacao manual.',
                        status.HTTP_403_FORBIDDEN,
                        enrollment_token=enrollment_token,
                        metadata={
                            'reason': domain_reason,
                            'allowed_domain': enrollment_token.allowed_domain,
                            'reported_domain': domain,
                        },
                    )

                manual_result, manual_error = self._validate_manual_token(
                    request,
                    payload,
                    manual_token_value,
                    enrollment_token=enrollment_token,
                    domain_reason=domain_reason,
                )
                if manual_error:
                    return manual_error
                manual_validation_token, enrollment_token = manual_result

                domain_validation = 'manual'

        machine = None
        try:
            with transaction.atomic():
                machine, should_create, identity_source = self._find_machine(machine_id, hostname, domain, serial_number)
                bearer_machine, bearer_token = _authenticated_bearer_machine(request)
                agent_token = ''
                now = timezone.now()
                if deployment_token is not None and deployment_token.endpoint_id and (machine is None or deployment_token.endpoint_id != machine.id):
                    return self._error(
                        request,
                        payload,
                        AgentEnrollmentLog.STATUS_DENIED,
                        'deployment_machine_mismatch',
                        'Deployment token ja esta vinculado a outro endpoint.',
                        status.HTTP_409_CONFLICT,
                        endpoint=machine,
                        metadata={'deployment_id': str(deployment_token.id)},
                    )
                if bearer_machine is not None and (machine is None or bearer_machine.id != machine.id):
                    raise IdentityConflict('deployment_bearer_mismatch' if deployment_token else 'bearer_identity_mismatch')
                if should_create:
                    if not machine_id:
                        raise IdentityConflict('machine_id_required')
                    agent_token = AgentMachine.generate_token()
                    machine = AgentMachine(
                        machine_id=machine_id,
                        hostname=hostname,
                        domain=domain,
                        fqdn=build_fqdn(hostname, domain),
                        serial_number=serial_number,
                        first_seen_at=now,
                        is_active=True,
                    )
                    identity = validate_runtime_identity(machine, payload)
                    machine.set_agent_token(agent_token)
                    created_or_existing = 'created'
                else:
                    if bearer_machine is None or bearer_machine.id != machine.id:
                        raise IdentityConflict('existing_identity_proof_required')
                    identity = validate_runtime_identity(machine, payload)
                    if machine_id and not machine.machine_id:
                        machine.machine_id = machine_id
                    agent_token = bearer_token
                    created_or_existing = 'existing_preserved'

                previous_hostname = machine.hostname
                hostname, domain = identity['hostname'], identity['domain']
                machine.hostname = hostname
                machine.domain = domain
                machine.fqdn = build_fqdn(hostname, domain)
                if serial_number:
                    machine.serial_number = preserve_serial_evidence(machine.serial_number, serial_number)
                if payload.get('os_name'):
                    machine.os_name = payload.get('os_name', '')
                machine.agent_version = payload.get('agent_version', '')
                machine.agent_mode = payload.get('agent_mode', '')
                machine.agent_install_path = payload.get('install_path', '')
                machine.agent_task_name = payload.get('task_name', '')
                machine.agent_reported_at = now
                if machine.first_seen_at is None:
                    machine.first_seen_at = now
                machine.save()

                if identity['renamed']:
                    create_audit_event(event_type='endpoint.identity_renamed',
                        title='Hostname atualizado com identidade autenticada', endpoint=machine,
                        actor_type=AuditEvent.ACTOR_AGENT, actor_name='NightOwlAgent installer',
                        metadata={'source': 'enrollment', 'previous_hostname': previous_hostname,
                                  'hostname': hostname, 'machine_id': machine.machine_id}, request=request)

                if enrollment_token is not None:
                    enrollment_token.mark_used()
                if deployment_token is not None:
                    deployment_token.mark_enrolled(machine)
                if manual_validation_token is not None:
                    manual_validation_token.mark_used(hostname, domain)
                self._log_enrollment(
                    request=request,
                    payload=payload,
                    enrollment_token=enrollment_token,
                    endpoint=machine,
                    status_value=AgentEnrollmentLog.STATUS_SUCCESS,
                    message='Enrollment realizado com sucesso.',
                    metadata={
                        'created_or_existing': created_or_existing,
                        'identity_source': identity_source,
                        'machine_id': machine.machine_id,
                        'domain_validation': domain_validation,
                        'manual_validation_used': manual_validation_token is not None,
                        'manual_validation_token_prefix': manual_validation_token.prefix[:10] if manual_validation_token else '',
                        'domain_reason': 'domain_not_allowed' if manual_validation_token else 'domain_allowed',
                        'deployment_id': str(deployment_token.id) if deployment_token else '',
                        'deployment_release_id': str(deployment_token.release_id) if deployment_token else '',
                        'deployment_release_version': deployment_token.release.version if deployment_token else '',
                    },
                )
                if deployment_token is not None:
                    create_audit_event(
                        event_type='agent.deployment.enrolled',
                        title='Deployment de agente vinculado',
                        description=f'Deployment Windows iniciou enrollment em {hostname}.',
                        severity=AuditEvent.SEVERITY_INFO,
                        actor_type=AuditEvent.ACTOR_AGENT,
                        actor_name='NightOwlAgent installer',
                        endpoint=machine,
                        metadata={
                            'deployment_id': str(deployment_token.id),
                            'release_id': str(deployment_token.release_id),
                            'release_version': deployment_token.release.version,
                            'platform': deployment_token.platform,
                            'channel': deployment_token.channel,
                            'token_prefix': deployment_token.prefix,
                            'credential_handoff': created_or_existing,
                        },
                        request=request,
                    )
                enrolled_event = create_audit_event(
                    event_type='agent.enrolled',
                    title='Agente cadastrado via enrollment',
                    description=f'{hostname} foi cadastrado pelo fluxo de enrollment.',
                    severity=AuditEvent.SEVERITY_INFO,
                    actor_type=AuditEvent.ACTOR_AGENT,
                    actor_name='RmmAgent installer',
                    endpoint=machine,
                    metadata={
                        'hostname': hostname,
                        'domain': domain,
                        'created_or_existing': created_or_existing,
                        'identity_source': identity_source,
                        'machine_id': machine.machine_id,
                        'enrollment_token_prefix': enrollment_token.prefix if enrollment_token else '',
                        'domain_validation': domain_validation,
                        'manual_validation_used': manual_validation_token is not None,
                        'manual_validation_token_prefix': manual_validation_token.prefix[:10] if manual_validation_token else '',
                        'deployment_id': str(deployment_token.id) if deployment_token else '',
                        'deployment_release_version': deployment_token.release.version if deployment_token else '',
                    },
                    request=request,
                )
                if enrolled_event is None or transaction.get_rollback():
                    raise RuntimeError('enrollment_audit_failed')
        except IdentityConflict as exc:
            return self._identity_error(request, payload, exc, enrollment_token=enrollment_token,
                                        endpoint=machine if machine and machine.pk and not should_create else None)
        except Exception:
            logger.error('Enrollment failed; changes rolled back')
            return self._error(
                request,
                payload,
                AgentEnrollmentLog.STATUS_ERROR,
                'enrollment_failed',
                'Enrollment nao concluido; nenhuma alteracao aplicada.',
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                enrollment_token=enrollment_token,
            )

        heartbeat_url = request.build_absolute_uri(reverse('agent-heartbeat'))
        server_time = timezone.now()
        return Response(
            {
                'status': 'ok',
                'endpoint_id': str(machine.id),
                'machine_id': machine.machine_id or str(machine.id),
                'agent_token': agent_token,
                'heartbeat_url': heartbeat_url,
                'server_time': server_time.isoformat(),
                'config': {
                    'heartbeat_seconds': 300,
                    'jobs_seconds': 10,
                    'collect_seconds': 3600,
                },
                'recommended_interval_minutes': 15,
            },
            status=status.HTTP_200_OK,
        )
