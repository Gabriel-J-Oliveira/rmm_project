"""Session-authenticated management API for declarative printer profiles."""
import json

from django.contrib.auth.decorators import login_required
from django.db.models import F
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from agents.models import PrinterProfile, PrinterProfileRevision, SoftwarePackageRecord
from agents.printer_profiles import (PrinterProfileError, approve_printer_profile_revision,
    create_printer_profile_revision, revoke_printer_profile_revision)
from config.authz import is_nightowl_technical_user

_UNSET = object()

def _authorized(request, permission):
    user = request.user
    return bool(user.is_authenticated and user.is_active and is_nightowl_technical_user(user)
                and (user.is_superuser or user.has_perm(permission)))


def _deny():
    return JsonResponse({'error': 'forbidden'}, status=403)


def _body(request):
    if len(request.body) > 64 * 1024:
        raise PrinterProfileError('request_too_large', 413)
    try:
        payload = json.loads(request.body or b'{}')
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PrinterProfileError('invalid_json') from None
    if not isinstance(payload, dict):
        raise PrinterProfileError('invalid_request')
    return payload


def _revision_data(revision, *, current=False):
    package = revision.software_package if revision.software_package_id else None
    package_snapshot = (revision.configuration.get('driver') or {}).get('package') or {}
    package_binding_matches = bool(package and package.approval_status == SoftwarePackageRecord.STATUS_APPROVED
        and package.artifact_key and str(package.pk) == package_snapshot.get('id')
        and package.package_type == package_snapshot.get('package_type')
        and package.revision == package_snapshot.get('package_revision')
        and package.artifact_revision == package_snapshot.get('artifact_revision')
        and package.sha256 == package_snapshot.get('sha256')
        and package.size_bytes == package_snapshot.get('size_bytes')) if revision.software_package_id else None
    return {
        'id': str(revision.pk), 'revision': revision.revision,
        'friendly_name': revision.friendly_name, 'description': revision.description,
        'change_reason': revision.change_reason,
        'configuration': revision.configuration, 'configuration_sha256': revision.configuration_sha256,
        'status': revision.status, 'is_current': current,
        'created_by': revision.created_by_snapshot,
        'created_at': revision.created_at.isoformat(),
        'approved_by': revision.approved_by_snapshot,
        'approved_at': revision.approved_at.isoformat() if revision.approved_at else None,
        'approval_reason': revision.approval_reason,
        'revoked_by': revision.revoked_by_snapshot,
        'revoked_at': revision.revoked_at.isoformat() if revision.revoked_at else None,
        'revocation_reason': revision.revocation_reason,
        'superseded_at': revision.superseded_at.isoformat() if revision.superseded_at else None,
        'software_package_id': str(revision.software_package_id) if revision.software_package_id else None,
        'software_package_current_status': package.approval_status if package else ('missing' if revision.software_package_id else None),
        'software_package_binding_matches': package_binding_matches,
    }


def _profile_data(profile, *, current=_UNSET, include_history=False):
    if current is _UNSET:
        current = PrinterProfileRevision.objects.select_related('software_package').filter(
            profile=profile, revision=profile.current_revision).first()
    result = {
        'id': str(profile.pk), 'friendly_name': profile.friendly_name,
        'current_revision': profile.current_revision, 'status': profile.status,
        'created_by': profile.created_by_snapshot, 'created_at': profile.created_at.isoformat(),
        'updated_at': profile.updated_at.isoformat(),
        'current': _revision_data(current, current=True) if current else None,
    }
    if include_history:
        history = PrinterProfileRevision.objects.select_related('software_package', 'created_by', 'approved_by', 'revoked_by').filter(
            profile=profile).order_by('-revision')[:100]
        result['revisions'] = [_revision_data(row, current=row.revision == profile.current_revision)
                               for row in history]
    return result


def _run(action):
    try:
        return JsonResponse({'item': action()})
    except PrinterProfileError as exc:
        return JsonResponse({'error': exc.code}, status=exc.status)


@login_required
@require_GET
@never_cache
def printer_profiles(request):
    if not _authorized(request, 'agents.view_printerprofile'):
        return _deny()
    profiles = list(PrinterProfile.objects.order_by('friendly_name', 'id')[:501])
    page_profiles = profiles[:500]
    current_by_profile = {}
    if page_profiles:
        current_rows = PrinterProfileRevision.objects.select_related('software_package').filter(
            profile_id__in=[profile.pk for profile in page_profiles],
            revision=F('profile__current_revision'))
        current_by_profile = {row.profile_id: row for row in current_rows}
    packages = SoftwarePackageRecord.objects.filter(
        approval_status=SoftwarePackageRecord.STATUS_APPROVED,
        package_type__in=[SoftwarePackageRecord.TYPE_MSI, SoftwarePackageRecord.TYPE_EXE],
    ).exclude(artifact_key='').exclude(sha256='').order_by('friendly_name').values(
        'id', 'friendly_name', 'package_type', 'revision', 'artifact_revision', 'sha256', 'size_bytes'
    )[:500]
    return JsonResponse({'items': [_profile_data(profile, current=current_by_profile.get(profile.pk)) for profile in page_profiles],
                         'truncated': len(profiles) > 500,
                         'driver_packages': list(packages)})


@login_required
@require_GET
@never_cache
def printer_profile_detail(request, pk):
    if not _authorized(request, 'agents.view_printerprofile'):
        return _deny()
    profile = get_object_or_404(PrinterProfile, pk=pk)
    return JsonResponse({'item': _profile_data(profile, include_history=True)})


@login_required
@require_POST
@never_cache
def printer_profile_create(request):
    if not _authorized(request, 'agents.add_printerprofile'):
        return _deny()
    def action():
        payload = _body(request)
        profile, revision = create_printer_profile_revision(request.user,
            friendly_name=payload.get('friendly_name'), description=payload.get('description', ''),
            reason=payload.get('reason'), configuration=payload.get('configuration'))
        return _profile_data(profile, include_history=True)
    return _run(action)


@login_required
@require_POST
@never_cache
def printer_profile_revise(request, pk):
    if not _authorized(request, 'agents.change_printerprofile'):
        return _deny()
    def action():
        payload = _body(request)
        profile, revision = create_printer_profile_revision(request.user,
            friendly_name=payload.get('friendly_name'), description=payload.get('description', ''),
            reason=payload.get('reason'), configuration=payload.get('configuration'), profile_id=pk,
            expected_revision=payload.get('expected_revision'))
        return _profile_data(profile, include_history=True)
    return _run(action)


@login_required
@require_POST
@never_cache
def printer_profile_approve(request, pk, revision):
    if not _authorized(request, 'agents.approve_printerprofile'):
        return _deny()
    def action():
        payload = _body(request)
        profile, _row = approve_printer_profile_revision(request.user, pk, revision, payload.get('reason'))
        return _profile_data(profile, include_history=True)
    return _run(action)


@login_required
@require_POST
@never_cache
def printer_profile_revoke(request, pk, revision):
    if not _authorized(request, 'agents.revoke_printerprofile'):
        return _deny()
    def action():
        payload = _body(request)
        profile, _row = revoke_printer_profile_revision(request.user, pk, revision, payload.get('reason'))
        return _profile_data(profile, include_history=True)
    return _run(action)
