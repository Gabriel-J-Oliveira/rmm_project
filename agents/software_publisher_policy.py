"""Signed, identity-bound Authenticode trust snapshots for MSI and EXE jobs."""
from __future__ import annotations

import base64
import hashlib
import json
import re
from datetime import timedelta

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.x509 import load_der_x509_certificate, load_pem_x509_certificate
from cryptography.x509.oid import ExtendedKeyUsageOID
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import (AgentJob, AgentMachine, AuditEvent, InventorySnapshot,
                     SoftwarePublisherGrant, SoftwarePublisherPolicyRevision,
                     SoftwarePublisherRecord)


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
    validity = int(getattr(settings, 'NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_VALID_HOURS', 24))
    renewal = int(getattr(settings, 'NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_RENEW_HOURS', 6))
    if not (1 <= validity <= 24 and 1 <= renewal <= 12 and renewal < validity):
        raise PublisherPolicyError('publisher_policy_timing_invalid')
    return timedelta(hours=validity), timedelta(hours=renewal)


def _signer():
    key_id = str(getattr(settings, 'NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SIGNING_KEY_ID', '') or '').strip()
    pem = str(getattr(settings, 'NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PEM', '') or '').strip()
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
    if (not report.get('endpoint_uuid') and not report.get('sequence') and not report.get('policy_sha256')
            and report.get('state') in (None, 'not_managed')):
        state = 'not_managed'
    elif (report.get('endpoint_uuid') != str(endpoint.pk)
            or type(report.get('sequence')) is not int or report.get('sequence', 0) < 1
            or not re.fullmatch(r'[0-9a-f]{64}', str(report.get('policy_sha256', '')))):
        state = 'invalid'
    elif report.get('expires_at'):
        try:
            from django.utils.dateparse import parse_datetime
            expiry = parse_datetime(report['expires_at'])
            state = 'current' if expiry and expiry > now else 'expired'
        except (TypeError, ValueError):
            state = 'invalid'
    else:
        state = 'invalid'
    if latest:
        if (report.get('sequence') != latest.sequence or report.get('policy_sha256') != latest.policy_sha256
                or latest.status != SoftwarePublisherPolicyRevision.STATUS_APPLIED
                or latest.applied_sha256 != latest.policy_sha256
                or not expiry or expiry != latest.expires_at):
            state = 'pending'
        elif state == 'current' and _publisher_entries(endpoint, now=now) != (
                latest.envelope.get('payload', {}).get('publishers') if isinstance(latest.envelope, dict) else None):
            # Dispatch is blocked as soon as a live grant changes; status also
            # reports that the endpoint still needs the replacement snapshot.
            state = 'pending'
    elif state == 'current':
        state = 'invalid'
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
    if package_type not in {'msi', 'exe'} or operation not in {'install', 'update', 'uninstall'}:
        return []
    required = f'{package_type}:{operation}'
    now = timezone.now()
    grants = SoftwarePublisherGrant.objects.select_related('publisher').filter(
        status=SoftwarePublisherGrant.STATUS_APPROVED,
        publisher__status=SoftwarePublisherRecord.STATUS_APPROVED,
        publisher__not_before__lte=now, publisher__not_after__gt=now,
    ).filter(Q(scope=SoftwarePublisherGrant.SCOPE_GLOBAL) | Q(
        scope=SoftwarePublisherGrant.SCOPE_ENDPOINT,
        endpoint_uuid_snapshot=endpoint.pk, machine_id_snapshot=endpoint.machine_id,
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


def reconcile_publisher_policy_sync(limit=200, now=None, dry_run=False):
    """Called from existing maintenance; no dedicated timer or scheduler is added."""
    if not getattr(settings, 'NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED', False):
        return {'enabled': False, 'queued': 0, 'skipped': 0, 'failed': 0}
    now = now or timezone.now()
    _validity, renewal = _policy_clock()
    targets = _policy_scope_targets()[:max(1, min(int(limit), 1000))]
    queued = skipped = failed = 0
    for endpoint in targets:
        if endpoint.status != AgentMachine.STATUS_ONLINE:
            skipped += 1
            continue
        latest = SoftwarePublisherPolicyRevision.objects.filter(
            endpoint_uuid_snapshot=endpoint.pk, machine_id_snapshot=endpoint.machine_id,
        ).order_by('-sequence').first()
        desired = _publisher_entries(endpoint, now=now)
        applied_publishers = (latest.envelope.get('payload', {}).get('publishers')
                              if latest and isinstance(latest.envelope, dict) else None)
        material_change = latest is not None and applied_publishers != desired
        if latest and latest.status == SoftwarePublisherPolicyRevision.STATUS_APPLIED and not material_change and latest.expires_at - now > renewal:
            skipped += 1
            continue
        if latest and latest.status in {SoftwarePublisherPolicyRevision.STATUS_QUEUED, SoftwarePublisherPolicyRevision.STATUS_SENT} and not material_change and latest.expires_at - now > renewal:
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
    return {'enabled': True, 'dry_run': bool(dry_run), 'queued': queued, 'skipped': skipped, 'failed': failed}


def validate_policy_job_for_dispatch(job, endpoint):
    if (not getattr(settings, 'NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED', False)
            or job.endpoint_id != endpoint.pk or not isinstance(job.payload, dict)):
        raise PublisherPolicyError('publisher_policy_sync_revoked')
    from .internal_jobs import internal_capability, validate_internal_payload
    try:
        validate_internal_payload(job.job_type, job.payload)
    except ValueError:
        raise PublisherPolicyError('publisher_policy_payload_invalid') from None
    payload = job.payload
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
    if not revision:
        return
    payload = result.get('result') if isinstance(result, dict) else None
    payload = payload if isinstance(payload, dict) else result
    output = payload.get('output') if isinstance(payload, dict) else None
    if (job.status == AgentJob.STATUS_COMPLETED and isinstance(output, dict)
            and output.get('status') == 'applied'
            and output.get('sequence') == revision.sequence
            and output.get('policy_sha256') == revision.policy_sha256
            and output.get('machine_id') == revision.machine_id_snapshot):
        revision.status = SoftwarePublisherPolicyRevision.STATUS_APPLIED
        revision.applied_at = timezone.now()
        revision.applied_sha256 = output.get('policy_sha256', '')
        revision.failure_code = ''
        revision.save(update_fields=['status', 'applied_at', 'applied_sha256', 'failure_code'])
    else:
        revision.status = SoftwarePublisherPolicyRevision.STATUS_FAILED
        revision.failure_code = str(job.error_code or 'publisher_policy_sync_failed')[:80]
        revision.save(update_fields=['status', 'failure_code'])
