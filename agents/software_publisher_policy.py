"""Signed, identity-bound Authenticode trust snapshots for MSI and EXE jobs."""
from __future__ import annotations

import base64
import hashlib
import json
import re
from datetime import timedelta
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.x509 import load_der_x509_certificate, load_pem_x509_certificate
from cryptography.x509.oid import ExtendedKeyUsageOID
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import (AgentJob, AgentMachine, AuditEvent, InventorySnapshot,
                     SoftwarePublisherGrant, SoftwarePublisherPolicyReconciliationState,
                     SoftwarePublisherPolicyRevision,
                     SoftwarePublisherRecord)
from .lifecycle_jobs import job_contract_parameters


POLICY_PURPOSE = 'nightowl.software-publisher-trust-policy'
POLICY_DOMAIN = b'NightOwl Software Publisher Trust Policy v1\0'
SYNC_CAPABILITY = 'software_publisher_policy_sync:1'


class PublisherPolicyError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def certificate_from_bytes(data):
    if not isinstance(data, bytes) or not data or len(data) > 64 * 1024:
        raise PublisherPolicyError('publisher_certificate_invalid')
    try:
        cert = load_pem_x509_certificate(data) if data.lstrip().startswith(b'-----BEGIN CERTIFICATE-----') else load_der_x509_certificate(data)
    except Exception:
        raise PublisherPolicyError('publisher_certificate_invalid') from None
    try:
        usages = cert.extensions.get_extension_for_class(__import__('cryptography.x509', fromlist=['ExtendedKeyUsage']).ExtendedKeyUsage).value
        if ExtendedKeyUsageOID.CODE_SIGNING not in usages:
            raise PublisherPolicyError('publisher_certificate_not_code_signing')
    except PublisherPolicyError:
        raise
    except Exception:
        raise PublisherPolicyError('publisher_certificate_usage_missing') from None
    public_key = cert.public_key()
    supported_key = ((isinstance(public_key, rsa.RSAPublicKey) and public_key.key_size >= 2048)
                     or (isinstance(public_key, ec.EllipticCurvePublicKey) and public_key.key_size >= 256))
    if not supported_key:
        raise PublisherPolicyError('publisher_certificate_key_unsupported')
    fingerprint = cert.fingerprint(hashes.SHA256()).hex()
    pem = cert.public_bytes(serialization.Encoding.PEM).decode('ascii')
    return cert, {
        'certificate_pem': pem,
        'fingerprint_sha256': fingerprint,
        'subject': cert.subject.rfc4514_string()[:1000],
        'issuer': cert.issuer.rfc4514_string()[:1000],
        'serial_number': format(cert.serial_number, 'x')[:160],
        'not_before': cert.not_valid_before_utc,
        'not_after': cert.not_valid_after_utc,
    }


def _policy_clock():
    validity = int(getattr(settings, 'NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_VALIDITY_HOURS',
                           getattr(settings, 'NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_VALID_HOURS', 24)))
    renewal = int(getattr(settings, 'NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_RENEWAL_HOURS',
                          getattr(settings, 'NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_RENEW_HOURS', 6)))
    if not (1 <= validity <= 24 and 1 <= renewal <= 12 and renewal < validity):
        raise PublisherPolicyError('publisher_policy_timing_invalid')
    return timedelta(hours=validity), timedelta(hours=renewal)


def _signer():
    key_id = str(getattr(settings, 'NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SIGNING_KEY_ID', '') or '').strip()
    key_path = str(getattr(settings, 'NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PATH', '') or '').strip()
    pem = str(getattr(settings, 'NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PEM', '') or '').strip()
    if key_path:
        try:
            pem = Path(key_path).read_text(encoding='ascii').strip()
        except Exception:
            raise PublisherPolicyError('publisher_policy_signer_invalid') from None
    # django-environ intentionally preserves escaped newlines in quoted .env
    # values. This lets the protected runtime environment store a PEM as one
    # quoted value without putting a multiline secret into the file parser.
    pem = pem.replace('\\r\\n', '\n').replace('\\n', '\n').replace('\\r', '\r')
    if not key_id or not re.fullmatch(r'[A-Za-z0-9._-]{1,100}', key_id) or not pem:
        raise PublisherPolicyError('publisher_policy_signer_unconfigured')
    try:
        key = serialization.load_pem_private_key(pem.encode('utf-8'), password=None)
    except Exception:
        raise PublisherPolicyError('publisher_policy_signer_invalid') from None
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
        raise PublisherPolicyError('publisher_policy_signer_invalid')
    return key_id, key


def _endpoint_identity(endpoint):
    if (not endpoint.is_active or endpoint.has_terminal_lifecycle or not endpoint.machine_id
            or AgentMachine.objects.filter(machine_id__iexact=endpoint.machine_id).exclude(pk=endpoint.pk).exists()):
        raise PublisherPolicyError('publisher_policy_endpoint_identity_invalid')
    return {'endpoint_uuid': str(endpoint.pk), 'machine_id': endpoint.machine_id}


def _publisher_entries(endpoint, now=None):
    now = now or timezone.now()
    identity = _endpoint_identity(endpoint)
    grants = SoftwarePublisherGrant.objects.select_related('publisher').filter(
        status=SoftwarePublisherGrant.STATUS_APPROVED,
        publisher__status=SoftwarePublisherRecord.STATUS_APPROVED,
        publisher__not_before__lte=now,
        publisher__not_after__gt=now,
    ).filter(
        Q(scope=SoftwarePublisherGrant.SCOPE_GLOBAL)
        | Q(scope=SoftwarePublisherGrant.SCOPE_ENDPOINT,
            endpoint_uuid_snapshot=identity['endpoint_uuid'],
            machine_id_snapshot=identity['machine_id'])
    ).order_by('publisher__fingerprint_sha256', 'id')
    merged = {}
    for grant in grants:
        pin = grant.publisher.fingerprint_sha256
        item = merged.setdefault(pin, {'certificate_sha256': pin, 'operations': set()})
        item['operations'].update(grant.operation_scopes)
    return [
        {'certificate_sha256': pin, 'operations': sorted(item['operations'])}
        for pin, item in sorted(merged.items()) if item['operations']
    ]


def build_policy_payload(endpoint, sequence, issued_at=None):
    issued_at = issued_at or timezone.now()
    validity, _renewal = _policy_clock()
    return {
        'schema_version': 1,
        'purpose': POLICY_PURPOSE,
        'sequence': int(sequence),
        'target': _endpoint_identity(endpoint),
        'issued_at': issued_at.isoformat(),
        'expires_at': (issued_at + validity).isoformat(),
        'publishers': _publisher_entries(endpoint, now=issued_at),
    }


def sign_policy_payload(payload):
    key_id, key = _signer()
    serialized = canonical_json(payload)
    digest = hashlib.sha256(serialized).hexdigest()
    signature = key.sign(POLICY_DOMAIN + serialized, padding.PSS(
        mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256().digest_size), hashes.SHA256())
    return {
        'key_id': key_id,
        'algorithm': 'rsa-pss-sha256',
        'payload': payload,
        'policy_sha256': digest,
        'signature': base64.b64encode(signature).decode('ascii'),
    }


def verify_policy_signature(envelope, public_key_pem):
    """Used by backend tests and admin diagnostics; agent verification is independent."""
    try:
        public_key = serialization.load_pem_public_key(public_key_pem.encode('ascii'))
        payload = envelope['payload']
        serialized = canonical_json(payload)
        digest = hashlib.sha256(serialized).hexdigest()
        if envelope['algorithm'] != 'rsa-pss-sha256' or digest != envelope['policy_sha256']:
            return False
        public_key.verify(base64.b64decode(envelope['signature'], validate=True), POLICY_DOMAIN + serialized,
                          padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256().digest_size),
                          hashes.SHA256())
        return True
    except Exception:
        return False


def endpoint_policy_sync_status(endpoint, now=None, *, heartbeat=None, latest=None):
    now = now or timezone.now()
    heartbeat_cutoff = now - timedelta(minutes=15)
    if heartbeat is None:
        heartbeat = InventorySnapshot.objects.filter(
            machine=endpoint, raw_payload__snapshot_source='heartbeat',
            received_at__gte=heartbeat_cutoff,
            raw_payload__machine_id=endpoint.machine_id,
        ).order_by('-received_at').first()
    elif heartbeat.received_at < heartbeat_cutoff:
        heartbeat = None
    agent = (heartbeat.raw_payload.get('agent') if heartbeat and isinstance(heartbeat.raw_payload, dict) else {})
    agent = agent if isinstance(agent, dict) else {}
    report = agent.get('software_publisher_policy')
    report = report if isinstance(report, dict) else {}
    if latest is None:
        latest = SoftwarePublisherPolicyRevision.objects.filter(
            endpoint_uuid_snapshot=endpoint.pk,
            machine_id_snapshot=endpoint.machine_id,
        ).order_by('-sequence').first()
    if not heartbeat:
        return {'state': 'offline', 'sequence': report.get('sequence'), 'policy_sha256': report.get('policy_sha256'),
                'expires_at': report.get('expires_at'), 'last_heartbeat_at': None}
    heartbeat_payload = heartbeat.raw_payload if isinstance(heartbeat.raw_payload, dict) else {}
    if heartbeat_payload.get('machine_id') != endpoint.machine_id:
        return {'state': 'invalid', 'sequence': report.get('sequence'),
                'policy_sha256': report.get('policy_sha256'), 'expires_at': report.get('expires_at'),
                'last_heartbeat_at': heartbeat.received_at.isoformat(), 'sync_capability_confirmed': False}
    sync_capability_confirmed = bool(
        endpoint.is_active and not endpoint.has_terminal_lifecycle
        and heartbeat_payload.get('agent_version') == endpoint.agent_version
        and isinstance(agent.get('capabilities'), list) and SYNC_CAPABILITY in agent['capabilities']
    )
    expiry = None
    fields_empty = (not report.get('endpoint_uuid') and not report.get('sequence')
                    and not report.get('policy_sha256'))
    # Older agents do not emit this report at all. Treat the absence of an
    # empty report as "not managed" only; operation_policy_snapshot() still
    # blocks the legacy path once a central grant/revision exists. An explicit
    # invalid/unknown report remains fail-closed below.
    if fields_empty and report.get('state') in {None, 'not_managed'}:
        state = 'not_managed'
    elif report.get('state') == 'expired':
        state = 'expired'
    elif report.get('state') != 'current':
        # Matching sequence/hash metadata is not proof that the agent considers
        # its stored signature and watermark valid. Honor its explicit status.
        state = 'invalid'
    elif (report.get('endpoint_uuid') != str(endpoint.pk)
            or type(report.get('sequence')) is not int or report.get('sequence', 0) < 1
            or not re.fullmatch(r'[0-9a-f]{64}', str(report.get('policy_sha256', '')))):
        state = 'invalid'
    else:
        try:
            from django.utils.dateparse import parse_datetime
            expiry = parse_datetime(report.get('expires_at', ''))
            if not expiry or expiry <= now:
                state = 'expired'
            elif not sync_capability_confirmed:
                state = 'invalid'
            else:
                applied = SoftwarePublisherPolicyRevision.objects.filter(
                    endpoint_uuid_snapshot=endpoint.pk, machine_id_snapshot=endpoint.machine_id,
                    sequence=report['sequence'], policy_sha256=report['policy_sha256'],
                    status=SoftwarePublisherPolicyRevision.STATUS_APPLIED,
                    applied_sha256=report['policy_sha256'], expires_at=expiry,
                ).first()
                if not applied:
                    state = 'pending'
                else:
                    signed_payload = applied.envelope.get('payload', {}) if isinstance(applied.envelope, dict) else {}
                    if _publisher_entries(endpoint, now=now) != signed_payload.get('publishers'):
                        # A grant change/revocation blocks dispatch immediately,
                        # even before the replacement snapshot reaches the agent.
                        state = 'pending'
                    else:
                        # A newer queued renewal with identical trust does not
                        # invalidate the still-valid policy already applied.
                        state = 'current'
        except (TypeError, ValueError, OverflowError):
            state = 'invalid'
    if state == 'not_managed' and latest:
        state = 'pending'
    if state == 'current' and latest is None:
        latest = SoftwarePublisherPolicyRevision.objects.filter(
            endpoint_uuid_snapshot=endpoint.pk,
        ).order_by('-sequence').first()
    return {'state': state, 'sequence': report.get('sequence'), 'policy_sha256': report.get('policy_sha256'),
            'expires_at': report.get('expires_at'), 'last_heartbeat_at': heartbeat.received_at.isoformat(),
            'sync_capability_confirmed': sync_capability_confirmed}


def publisher_authorized_for_operation(endpoint, fingerprint_sha256, package_type, operation):
    """Backend-side gate: the grant and the endpoint's applied signed revision must both match."""
    if not re.fullmatch(r'[0-9a-f]{64}', str(fingerprint_sha256 or '')):
        return False
    status = endpoint_policy_sync_status(endpoint)
    if status['state'] != 'current' or not status.get('sequence'):
        return False
    now = timezone.now()
    required = f'{package_type}:{operation}'
    publisher = SoftwarePublisherRecord.objects.filter(
        fingerprint_sha256=fingerprint_sha256, status=SoftwarePublisherRecord.STATUS_APPROVED,
        not_before__lte=now, not_after__gt=now,
    ).first()
    if not publisher:
        return False
    matching = SoftwarePublisherGrant.objects.filter(
        publisher=publisher, status=SoftwarePublisherGrant.STATUS_APPROVED,
    ).filter(
        Q(scope=SoftwarePublisherGrant.SCOPE_GLOBAL)
        | Q(scope=SoftwarePublisherGrant.SCOPE_ENDPOINT,
            endpoint_uuid_snapshot=str(endpoint.pk), machine_id_snapshot=endpoint.machine_id)
    ).values_list('operation_scopes', flat=True)
    # JSONField __contains is unsupported by SQLite and backend semantics vary;
    # evaluate the small, endpoint-scoped grant set consistently.
    return any(isinstance(scopes, list) and required in scopes for scopes in matching)


def authorized_publishers_for_operation(endpoint, package_type, operation):
    """Current, approved pins; operation dispatch still requires an applied policy heartbeat."""
    if endpoint_policy_sync_status(endpoint).get('state') != 'current':
        return []
    return _approved_publisher_pins_for_operation(endpoint, package_type, operation)


def _approved_publisher_pins_for_operation(endpoint, package_type, operation):
    """Resolve server-side grant pins without claiming they are applied locally."""
    if package_type not in {'msi', 'exe'} or operation not in {'install', 'update', 'uninstall'}:
        return []
    identity = _endpoint_identity(endpoint)
    required = f'{package_type}:{operation}'
    now = timezone.now()
    grants = SoftwarePublisherGrant.objects.select_related('publisher').filter(
        status=SoftwarePublisherGrant.STATUS_APPROVED,
        publisher__status=SoftwarePublisherRecord.STATUS_APPROVED,
        publisher__not_before__lte=now, publisher__not_after__gt=now,
    ).filter(Q(scope=SoftwarePublisherGrant.SCOPE_GLOBAL) | Q(
        scope=SoftwarePublisherGrant.SCOPE_ENDPOINT,
        endpoint_uuid_snapshot=identity['endpoint_uuid'], machine_id_snapshot=identity['machine_id'],
    ))
    return sorted({grant.publisher.fingerprint_sha256 for grant in grants
                   if isinstance(grant.operation_scopes, list) and required in grant.operation_scopes})


def operation_policy_snapshot(endpoint, package_type, operation):
    """Return central policy binding, or legacy mode only before central management starts."""
    status = endpoint_policy_sync_status(endpoint)
    has_revision = SoftwarePublisherPolicyRevision.objects.filter(
        endpoint_uuid_snapshot=endpoint.pk,
    ).exists()
    # An approved or revoked grant is a durable marker that central trust
    # management was assigned. Revocation must not silently restore the old
    # local-pin fallback, even if policy sync had not yet reached this agent.
    has_central_scope = SoftwarePublisherGrant.objects.filter(
        status__in=[SoftwarePublisherGrant.STATUS_APPROVED, SoftwarePublisherGrant.STATUS_REVOKED],
    ).filter(Q(scope=SoftwarePublisherGrant.SCOPE_GLOBAL) | Q(
        scope=SoftwarePublisherGrant.SCOPE_ENDPOINT,
        endpoint_uuid_snapshot=endpoint.pk, machine_id_snapshot=endpoint.machine_id,
    )).exists()
    # Older compatible agents may not report the policy field at all. They may
    # keep using their configured local pins only until central management has
    # been assigned or attempted for this endpoint identity.
    if status.get('state') in {'not_managed', 'offline'} and not has_revision and not has_central_scope:
        return {'mode': 'legacy'}
    if status.get('state') != 'current':
        raise PublisherPolicyError('publisher_policy_not_current')
    latest = SoftwarePublisherPolicyRevision.objects.filter(
        endpoint_uuid_snapshot=endpoint.pk, machine_id_snapshot=endpoint.machine_id,
    ).order_by('-sequence').first()
    pins = authorized_publishers_for_operation(endpoint, package_type, operation)
    if not latest or not pins:
        raise PublisherPolicyError('publisher_not_authorized_for_operation')
    return {'mode': 'central', 'sequence': latest.sequence, 'policy_sha256': latest.policy_sha256,
            'publisher_sha256': pins}


def campaign_operation_policy_snapshot(endpoint, package_type, operation):
    """Freeze the confirmed grant scope even when a selected endpoint is offline.

    Offline endpoints cannot prove which signed revision is applied. For them,
    capture only the currently approved server grant pins; dispatch still waits
    for a fresh, valid applied policy containing those pins.
    """
    status = endpoint_policy_sync_status(endpoint)
    try:
        return operation_policy_snapshot(endpoint, package_type, operation)
    except PublisherPolicyError:
        if status.get('state') != 'offline':
            raise
    has_revision = SoftwarePublisherPolicyRevision.objects.filter(
        endpoint_uuid_snapshot=endpoint.pk,
    ).exists()
    has_central_scope = SoftwarePublisherGrant.objects.filter(
        status__in=[SoftwarePublisherGrant.STATUS_APPROVED, SoftwarePublisherGrant.STATUS_REVOKED],
    ).filter(Q(scope=SoftwarePublisherGrant.SCOPE_GLOBAL) | Q(
        scope=SoftwarePublisherGrant.SCOPE_ENDPOINT,
        endpoint_uuid_snapshot=endpoint.pk, machine_id_snapshot=endpoint.machine_id,
    )).exists()
    if not has_revision and not has_central_scope:
        return {'mode': 'legacy'}
    pins = _approved_publisher_pins_for_operation(endpoint, package_type, operation)
    if not pins:
        raise PublisherPolicyError('publisher_not_authorized_for_operation')
    return {'mode': 'central_pending', 'publisher_sha256': pins}


def operation_policy_snapshot_still_authorized(endpoint, snapshot, package_type, operation):
    """Allow harmless signed renewal while refusing removed or newly unauthorized pins."""
    if not isinstance(snapshot, dict):
        return False
    mode = snapshot.get('mode')
    try:
        current = operation_policy_snapshot(endpoint, package_type, operation)
    except PublisherPolicyError:
        # A confirmed campaign keeps its originally approved publisher pins
        # while the endpoint is offline or waiting for its first/renewed
        # signed policy. This does not authorize dispatch: materialization and
        # pull still require a current applied policy. Invalid reported
        # policies and removed grants remain fail-closed.
        status = endpoint_policy_sync_status(endpoint).get('state')
        if mode not in {'central', 'central_pending'} or status == 'invalid':
            return False
        old_pins = snapshot.get('publisher_sha256')
        if (not isinstance(old_pins, list) or not old_pins
                or any(not re.fullmatch(r'[0-9a-f]{64}', str(pin)) for pin in old_pins)):
            return False
        current_pins = _approved_publisher_pins_for_operation(endpoint, package_type, operation)
        return set(old_pins).issubset(set(current_pins))
    if mode == current.get('mode') == 'legacy':
        return True
    if mode not in {'central', 'central_pending'} or current.get('mode') != 'central':
        return False
    old_pins = snapshot.get('publisher_sha256')
    current_pins = current.get('publisher_sha256')
    if (not isinstance(old_pins, list) or not old_pins
            or any(not re.fullmatch(r'[0-9a-f]{64}', str(pin)) for pin in old_pins)
            or not isinstance(current_pins, list)):
        return False
    # Sequence/hash change when a same-content policy is renewed. The applied
    # live policy and current grants are checked above; every pin captured by
    # the immutable operation must remain approved for this exact operation.
    return set(old_pins).issubset(set(current_pins))


def _policy_scope_targets():
    if SoftwarePublisherGrant.objects.filter(scope=SoftwarePublisherGrant.SCOPE_GLOBAL,
            status=SoftwarePublisherGrant.STATUS_APPROVED,
            publisher__status=SoftwarePublisherRecord.STATUS_APPROVED).exists():
        return AgentMachine.objects.filter(is_active=True).order_by('pk')
    assigned = SoftwarePublisherGrant.objects.filter(scope=SoftwarePublisherGrant.SCOPE_ENDPOINT,
        status=SoftwarePublisherGrant.STATUS_APPROVED,
        publisher__status=SoftwarePublisherRecord.STATUS_APPROVED).values_list('endpoint_uuid_snapshot', flat=True)
    previously_managed = SoftwarePublisherPolicyRevision.objects.values_list('endpoint_uuid_snapshot', flat=True)
    return AgentMachine.objects.filter(Q(pk__in=assigned) | Q(pk__in=previously_managed), is_active=True).order_by('pk')


def _policy_revision_status_for_job(job):
    """Keep the revision state aligned when pull/result processing terminates a job."""
    revision = getattr(job, 'software_publisher_policy_revision', None)
    if revision is None:
        revision = SoftwarePublisherPolicyRevision.objects.filter(job=job).first()
    if revision is None or revision.status == SoftwarePublisherPolicyRevision.STATUS_APPLIED:
        return
    target = {
        AgentJob.STATUS_QUEUED: SoftwarePublisherPolicyRevision.STATUS_QUEUED,
        AgentJob.STATUS_SENT: SoftwarePublisherPolicyRevision.STATUS_SENT,
        AgentJob.STATUS_RUNNING: SoftwarePublisherPolicyRevision.STATUS_SENT,
        AgentJob.STATUS_CANCELLED: SoftwarePublisherPolicyRevision.STATUS_CANCELLED,
        AgentJob.STATUS_EXPIRED: SoftwarePublisherPolicyRevision.STATUS_EXPIRED,
        AgentJob.STATUS_TIMED_OUT: SoftwarePublisherPolicyRevision.STATUS_EXPIRED,
    }.get(job.status, SoftwarePublisherPolicyRevision.STATUS_FAILED)
    revision.status = target
    if target in {SoftwarePublisherPolicyRevision.STATUS_FAILED,
                  SoftwarePublisherPolicyRevision.STATUS_EXPIRED,
                  SoftwarePublisherPolicyRevision.STATUS_CANCELLED}:
        revision.failure_code = str(job.error_code or f'job_{job.status}')[:80]
    revision.save(update_fields=['status', 'failure_code'])


def _reconcile_terminal_policy_jobs(limit=200):
    terminal_jobs = SoftwarePublisherPolicyRevision.objects.filter(
        status__in=[SoftwarePublisherPolicyRevision.STATUS_QUEUED,
                    SoftwarePublisherPolicyRevision.STATUS_SENT],
        job__status__in=[AgentJob.STATUS_CANCELLED, AgentJob.STATUS_EXPIRED, AgentJob.STATUS_TIMED_OUT,
                         AgentJob.STATUS_FAILED, AgentJob.STATUS_UNSUPPORTED,
                         AgentJob.STATUS_INVALID_PARAMETERS, AgentJob.STATUS_INTERRUPTED],
    ).select_related('job').order_by('created_at')[:max(1, min(int(limit), 5000))]
    reconciled = 0
    for revision in terminal_jobs:
        _policy_revision_status_for_job(revision.job)
        reconciled += 1
    return reconciled


@transaction.atomic
def create_policy_sync_job(endpoint_id, *, actor=None, reason='policy_sync', force=False):
    if not getattr(settings, 'NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED', False):
        raise PublisherPolicyError('publisher_policy_sync_disabled')
    endpoint = AgentMachine.objects.select_for_update().get(pk=endpoint_id)
    identity = _endpoint_identity(endpoint)
    if SoftwarePublisherPolicyRevision.objects.filter(endpoint_uuid_snapshot=endpoint.pk).exclude(
            machine_id_snapshot=endpoint.machine_id).exists():
        raise PublisherPolicyError('publisher_policy_identity_changed_requires_review')
    from .internal_jobs import internal_capability
    if not internal_capability(endpoint, SYNC_CAPABILITY):
        raise PublisherPolicyError('publisher_policy_sync_capability_unconfirmed')
    latest = SoftwarePublisherPolicyRevision.objects.filter(
        endpoint_uuid_snapshot=endpoint.pk, machine_id_snapshot=endpoint.machine_id,
    ).order_by('-sequence').first()
    if latest and latest.status in {SoftwarePublisherPolicyRevision.STATUS_QUEUED, SoftwarePublisherPolicyRevision.STATUS_SENT}:
        if latest.expires_at > timezone.now() and not force:
            return latest
        if latest.status == SoftwarePublisherPolicyRevision.STATUS_QUEUED and latest.job_id:
            latest.job.status = AgentJob.STATUS_CANCELLED
            latest.job.error_code = 'PUBLISHER_POLICY_REVISION_SUPERSEDED'
            latest.job.finished_at = timezone.now()
            latest.job.save(update_fields=['status', 'error_code', 'finished_at', 'updated_at'])
            latest.status = SoftwarePublisherPolicyRevision.STATUS_CANCELLED
            latest.failure_code = 'superseded'
            latest.save(update_fields=['status', 'failure_code'])
    validity, _renewal = _policy_clock()
    now = timezone.now()
    sequence = (latest.sequence if latest else 0) + 1
    payload = build_policy_payload(endpoint, sequence, now)
    envelope = sign_policy_payload(payload)
    revision = SoftwarePublisherPolicyRevision.objects.create(
        endpoint=endpoint, endpoint_uuid_snapshot=endpoint.pk, machine_id_snapshot=identity['machine_id'],
        sequence=sequence, envelope=envelope, policy_sha256=envelope['policy_sha256'],
        signature_b64=envelope['signature'], signing_key_id=envelope['key_id'],
        issued_at=now, expires_at=now + validity, created_by=actor,
        reason=str(reason or 'policy_sync')[:500],
    )
    job_payload = {
        'schema_version': 1, 'revision_id': str(revision.pk), 'sequence': sequence,
        'policy_sha256': revision.policy_sha256, 'envelope': envelope,
    }
    job = AgentJob.objects.create(
        endpoint=endpoint, job_type=AgentJob.TYPE_SYNC_SOFTWARE_PUBLISHER_POLICY,
        payload=job_payload, timeout_seconds=180, created_by=actor.get_username() if actor else 'publisher-policy-reconciler',
        correlation_id=f'publisher-policy:{endpoint.pk}:{sequence}', expires_at=revision.expires_at,
    )
    revision.job = job
    revision.save(update_fields=['job'])
    return revision


@transaction.atomic
def reconcile_publisher_policy_sync(limit=200, now=None, dry_run=False):
    """Called from existing maintenance; durable round-robin avoids blocked-row starvation."""
    if not getattr(settings, 'NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED', False):
        return {'enabled': False, 'queued': 0, 'skipped': 0, 'failed': 0}
    now = now or timezone.now()
    _validity, renewal = _policy_clock()
    limit = max(1, min(int(limit), 1000))
    reconciled_terminal = 0
    if not dry_run:
        # Bound terminal catch-up independently; a large backlog must not turn
        # one maintenance invocation into an unbounded database sweep.
        reconciled_terminal = _reconcile_terminal_policy_jobs(limit=limit)
    cursor_state = None
    cursor = None
    if not dry_run:
        cursor_state, _ = SoftwarePublisherPolicyReconciliationState.objects.get_or_create(key='fleet')
        cursor_state = SoftwarePublisherPolicyReconciliationState.objects.select_for_update().get(key='fleet')
        cursor = cursor_state.last_endpoint_uuid
    targets = _policy_scope_targets()
    page = targets.filter(pk__gt=cursor).order_by('pk') if cursor else targets.order_by('pk')
    candidates = list(page[:limit + 1])
    # If the cursor reached the end in a previous round, begin a new pass now.
    if cursor and not candidates:
        cursor = None
        candidates = list(targets.order_by('pk')[:limit + 1])
    has_more = len(candidates) > limit
    candidates = candidates[:limit]
    queued = skipped = failed = 0
    examined = 0
    last_examined = cursor
    for endpoint in candidates:
        if examined >= limit or queued + failed >= limit:
            break
        examined += 1
        last_examined = endpoint.pk
        try:
            if endpoint.status != AgentMachine.STATUS_ONLINE:
                skipped += 1
                continue
            _endpoint_identity(endpoint)
            from .internal_jobs import internal_capability
            if not internal_capability(endpoint, SYNC_CAPABILITY):
                skipped += 1
                continue
        except (PublisherPolicyError, AgentMachine.DoesNotExist):
            skipped += 1
            continue

        latest = SoftwarePublisherPolicyRevision.objects.filter(
            endpoint_uuid_snapshot=endpoint.pk,
        ).order_by('-sequence').first()
        desired = _publisher_entries(endpoint, now=now)
        latest_publishers = (latest.envelope.get('payload', {}).get('publishers')
                             if latest and isinstance(latest.envelope, dict) else None)
        material_change = latest is not None and latest_publishers != desired
        renewal_due = not latest or latest.issued_at + renewal <= now
        if latest and latest.status == SoftwarePublisherPolicyRevision.STATUS_APPLIED \
                and not material_change and not renewal_due and latest.expires_at > now:
            skipped += 1
            continue
        if latest and latest.status in {SoftwarePublisherPolicyRevision.STATUS_QUEUED,
                                        SoftwarePublisherPolicyRevision.STATUS_SENT} \
                and not material_change and latest.expires_at > now:
            skipped += 1
            continue
        if latest and latest.status == SoftwarePublisherPolicyRevision.STATUS_FAILED and latest.job_id:
            attempt = max(1, int(latest.job.attempt or 1))
            backoff_seconds = min(6 * 60 * 60, 5 * 60 * (2 ** min(attempt, 6)))
            if latest.created_at + timedelta(seconds=backoff_seconds) > now:
                skipped += 1
                continue
        if dry_run:
            queued += 1
            continue
        try:
            create_policy_sync_job(endpoint.pk, reason='scheduled_policy_reconciliation', force=material_change)
            queued += 1
        except (PublisherPolicyError, AgentMachine.DoesNotExist):
            failed += 1
    if cursor_state is not None and (last_examined is not None or cursor_state.last_endpoint_uuid is not None):
        cursor_state.last_endpoint_uuid = last_examined if has_more and last_examined is not None else None
        cursor_state.save(update_fields=['last_endpoint_uuid', 'updated_at'])
    return {'enabled': True, 'dry_run': bool(dry_run), 'queued': queued, 'skipped': skipped,
            'failed': failed, 'examined': examined, 'terminal_reconciled': reconciled_terminal,
            'cursor': str(last_examined) if last_examined else None}


def validate_policy_job_for_dispatch(job, endpoint):
    if (not getattr(settings, 'NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED', False)
            or job.endpoint_id != endpoint.pk or not isinstance(job.payload, dict)):
        raise PublisherPolicyError('publisher_policy_sync_revoked')
    from .internal_jobs import internal_capability, validate_internal_payload
    try:
        validate_internal_payload(job.job_type, job_contract_parameters(job))
    except ValueError:
        raise PublisherPolicyError('publisher_policy_payload_invalid') from None
    payload = job_contract_parameters(job)
    revision = SoftwarePublisherPolicyRevision.objects.filter(pk=payload['revision_id'], job=job).first()
    if (not revision or revision.sequence != payload['sequence'] or revision.expires_at <= timezone.now()
            or revision.endpoint_uuid_snapshot != endpoint.pk or revision.machine_id_snapshot != endpoint.machine_id
            or not internal_capability(endpoint, SYNC_CAPABILITY)):
        raise PublisherPolicyError('publisher_policy_sync_revoked')
    latest = SoftwarePublisherPolicyRevision.objects.filter(endpoint_uuid_snapshot=endpoint.pk).order_by('-sequence').first()
    if not latest or latest.pk != revision.pk:
        raise PublisherPolicyError('publisher_policy_revision_superseded')
    current_entries = _publisher_entries(endpoint)
    if current_entries != revision.envelope.get('payload', {}).get('publishers'):
        raise PublisherPolicyError('publisher_policy_changed_before_dispatch')
    return revision


def record_policy_sync_result(job, result):
    revision = getattr(job, 'software_publisher_policy_revision', None)
    if revision is None:
        revision = SoftwarePublisherPolicyRevision.objects.filter(job=job).first()
    if not revision:
        return
    payload = result.get('result') if isinstance(result, dict) else None
    payload = payload if isinstance(payload, dict) else result
    output = payload.get('output') if isinstance(payload, dict) else None
    if (job.status == AgentJob.STATUS_COMPLETED and isinstance(output, dict)
            and output.get('status') == 'applied'
            and output.get('sequence') == revision.sequence
            and output.get('policy_sha256') == revision.policy_sha256
            and output.get('endpoint_uuid') == str(revision.endpoint_uuid_snapshot)
            and output.get('machine_id') == revision.machine_id_snapshot):
        revision.status = SoftwarePublisherPolicyRevision.STATUS_APPLIED
        revision.applied_at = timezone.now()
        revision.applied_sha256 = output.get('policy_sha256', '')
        revision.failure_code = ''
        revision.save(update_fields=['status', 'applied_at', 'applied_sha256', 'failure_code'])
    else:
        _policy_revision_status_for_job(job)


@transaction.atomic
def reconcile_policy_sync_heartbeat(endpoint_id, snapshot_id):
    """Treat a fresh, authenticated agent heartbeat as proof when the job ACK was lost."""
    endpoint = AgentMachine.objects.filter(pk=endpoint_id).first()
    snapshot = InventorySnapshot.objects.filter(
        pk=snapshot_id, machine_id=endpoint_id, raw_payload__snapshot_source='heartbeat',
    ).first()
    if not endpoint or not snapshot or snapshot.received_at < timezone.now() - timedelta(minutes=15):
        return False
    raw = snapshot.raw_payload if isinstance(snapshot.raw_payload, dict) else {}
    agent = raw.get('agent') if isinstance(raw.get('agent'), dict) else {}
    report = agent.get('software_publisher_policy') if isinstance(agent, dict) else None
    report = report if isinstance(report, dict) else {}
    capabilities = agent.get('capabilities') if isinstance(agent, dict) else None
    if (not endpoint.is_active or endpoint.has_terminal_lifecycle
            or raw.get('machine_id') != endpoint.machine_id
            or raw.get('agent_version') != endpoint.agent_version
            or not isinstance(capabilities, list) or SYNC_CAPABILITY not in capabilities
            or report.get('state') != 'current'
            or report.get('endpoint_uuid') != str(endpoint.pk)
            or type(report.get('sequence')) is not int
            or not re.fullmatch(r'[0-9a-f]{64}', str(report.get('policy_sha256', '')))):
        return False
    from django.utils.dateparse import parse_datetime
    expiry = parse_datetime(report.get('expires_at', ''))
    if not expiry or expiry <= timezone.now():
        return False
    revision = SoftwarePublisherPolicyRevision.objects.filter(
        endpoint_uuid_snapshot=endpoint.pk, machine_id_snapshot=endpoint.machine_id,
        sequence=report['sequence'], policy_sha256=report['policy_sha256'], expires_at=expiry,
    ).first()
    if not revision:
        return False
    job = AgentJob.objects.select_for_update().filter(pk=revision.job_id).first() if revision.job_id else None
    revision = SoftwarePublisherPolicyRevision.objects.select_for_update().get(pk=revision.pk)
    if revision.status == SoftwarePublisherPolicyRevision.STATUS_APPLIED \
            and revision.applied_sha256 == revision.policy_sha256:
        return True
    now = timezone.now()
    revision.status = SoftwarePublisherPolicyRevision.STATUS_APPLIED
    revision.applied_at = now
    revision.applied_sha256 = revision.policy_sha256
    revision.failure_code = ''
    revision.save(update_fields=['status', 'applied_at', 'applied_sha256', 'failure_code'])
    if job and job.status != AgentJob.STATUS_COMPLETED:
        output = {'status': 'applied', 'endpoint_uuid': str(endpoint.pk), 'machine_id': endpoint.machine_id,
                  'sequence': revision.sequence, 'policy_sha256': revision.policy_sha256,
                  'expires_at': revision.expires_at.isoformat(), 'source': 'authenticated_heartbeat'}
        job.status = AgentJob.STATUS_COMPLETED
        job.started_at = job.started_at or job.dispatched_at or job.created_at
        job.finished_at = now
        job.result_received_at = now
        job.duration_seconds = max(0.0, (now - job.started_at).total_seconds()) if job.started_at else 0.0
        job.exit_code = 0
        job.error_code = ''
        job.error_message = ''
        job.result = {'output': output, 'reconciled_from_heartbeat': True}
        job.save(update_fields=['status', 'started_at', 'finished_at', 'result_received_at',
                                'duration_seconds', 'exit_code', 'error_code', 'error_message',
                                'result', 'updated_at'])
    AuditEvent.objects.create(
        event_type='software_publisher.sync_confirmed_by_heartbeat',
        title='Política de publishers confirmada pelo heartbeat',
        description='O heartbeat autenticado confirmou a revisão aplicada após ausência de ACK.',
        severity=AuditEvent.SEVERITY_INFO,
        actor_type=AuditEvent.ACTOR_AGENT, actor_name='NightOwlAgent', endpoint=endpoint,
        metadata={'revision_id': str(revision.pk), 'job_id': str(job.pk) if job else '',
                  'sequence': revision.sequence, 'policy_sha256': revision.policy_sha256,
                  'machine_id': endpoint.machine_id},
    )
    return True
