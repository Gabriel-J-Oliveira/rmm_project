from datetime import timedelta

from django.http import HttpResponseForbidden, JsonResponse
from django.conf import settings
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from agents.models import AgentMachine, SoftwarePackageRecord
from agents.software_execution_profiles import package_profile_binding_matches, package_operation_is_ready
from config.authz import has_homologated_operations_access, is_nightowl_operator


def _authorized(request):
    return bool(request.user.is_authenticated and request.user.is_active and is_nightowl_operator(request.user))


@never_cache
def software_center(request):
    if not _authorized(request):
        return HttpResponseForbidden('Acesso restrito a operadores técnicos.')
    return render(request, 'dashboard/software_inventory.html', {
        'active_nav': 'software',
        'inventory_api_url': reverse('software-inventory-data'),
        'packages_api_url': reverse('software-packages-data'),
        'publishers_api_url': reverse('software-publishers-data'),
        'publisher_create_url': reverse('software-publisher-create'),
        'publisher_reconcile_url': reverse('software-publisher-reconcile'),
        'package_create_url': reverse('software-package-create'),
        'package_max_upload_bytes': getattr(settings, 'NIGHTOWL_SOFTWARE_PACKAGE_MAX_UPLOAD_BYTES', 1024 * 1024 * 1024),
        'can_upload_packages': request.user.is_superuser or request.user.has_perm('agents.add_softwarepackagerecord'),
        'can_edit_packages': request.user.is_superuser or request.user.has_perm('agents.change_softwarepackagerecord'),
        'can_approve_packages': request.user.is_superuser or request.user.has_perm('agents.approve_softwarepackage'),
        'can_revoke_packages': request.user.is_superuser or request.user.has_perm('agents.revoke_softwarepackage'),
        'can_delete_packages': request.user.is_superuser or request.user.has_perm('agents.delete_softwarepackagerecord'),
        'can_download_packages': request.user.is_superuser or request.user.has_perm('agents.download_softwarepackage'),
        'can_configure_software_profiles': request.user.is_superuser or request.user.has_perm('agents.configure_softwarepackageprofile'),
        'can_approve_software_profiles': request.user.is_superuser or request.user.has_perm('agents.approve_softwarepackageprofile'),
        # Manual one-endpoint operations use the permanent homologated-operations
        # authorization checked by software_operation_create. Do not expose an
        # enabled UI from the legacy per-operation permission alone; campaigns
        # retain their own execution permission and controls below.
        'can_execute_software_operations': bool(request.user.is_superuser
            or has_homologated_operations_access(request.user)),
        'software_operation_dispatch_enabled': bool(getattr(settings, 'NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED', False)),
        'software_campaigns_enabled': bool(getattr(settings, 'NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED', False)),
        'software_campaign_dispatch_enabled': bool(getattr(settings, 'NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED', False)
            and getattr(settings, 'NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED', False)),
        'software_campaign_dry_run': bool(getattr(settings, 'NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN', True)),
        'software_campaign_default_concurrency': int(getattr(settings, 'NIGHTOWL_SOFTWARE_DEPLOYMENT_DEFAULT_CONCURRENCY', 5)),
        'software_campaign_global_concurrency': int(getattr(settings, 'NIGHTOWL_SOFTWARE_DEPLOYMENT_GLOBAL_CONCURRENCY', 25)),
        'software_campaign_default_timezone': str(getattr(settings, 'NIGHTOWL_SOFTWARE_DEPLOYMENT_TIMEZONE', 'America/Sao_Paulo')),
        'can_manage_publishers': request.user.is_superuser or request.user.has_perm('agents.add_softwarepublisherrecord'),
        'can_view_printer_profiles': (has_homologated_operations_access(request.user)
            or request.user.is_superuser or request.user.has_perm('agents.view_printerprofile')),
        'can_create_printer_profiles': request.user.is_superuser or request.user.has_perm('agents.add_printerprofile'),
        'can_edit_printer_profiles': request.user.is_superuser or request.user.has_perm('agents.change_printerprofile'),
        'can_approve_printer_profiles': request.user.is_superuser or request.user.has_perm('agents.approve_printerprofile'),
        'can_revoke_printer_profiles': request.user.is_superuser or request.user.has_perm('agents.revoke_printerprofile'),
        'can_run_printer_campaigns': request.user.is_superuser or request.user.has_perm('agents.execute_printeroperationcampaign'),
        'can_verify_printer_campaigns': (request.user.is_superuser or (
            request.user.has_perm('agents.view_agentmachine')
            and request.user.has_perm('agents.view_agentjob')
            and request.user.has_perm('agents.view_printerprofile'))),
        'printer_campaigns_enabled': bool(getattr(settings, 'NIGHTOWL_PRINTER_CAMPAIGNS_ENABLED', False)),
        'printer_campaign_dispatch_enabled': bool(getattr(settings, 'NIGHTOWL_PRINTER_CAMPAIGNS_DISPATCH_ENABLED', False)
            and getattr(settings, 'NIGHTOWL_PRINTER_OPERATIONS_ENABLED', False)
            and getattr(settings, 'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED', False)),
        'printer_campaign_dry_run': bool(getattr(settings, 'NIGHTOWL_PRINTER_CAMPAIGNS_DRY_RUN', True)),
        'printer_campaign_default_concurrency': int(getattr(settings, 'NIGHTOWL_PRINTER_CAMPAIGNS_DEFAULT_CONCURRENCY', 5)),
        'printer_campaign_global_concurrency': int(getattr(settings, 'NIGHTOWL_PRINTER_CAMPAIGNS_GLOBAL_CONCURRENCY', 25)),
        'printer_campaign_timezone': str(getattr(settings, 'NIGHTOWL_PRINTER_CAMPAIGNS_TIMEZONE', 'America/Sao_Paulo')),
    })


@require_GET
@never_cache
def software_inventory_data(request):
    if not _authorized(request):
        return JsonResponse({'error': 'forbidden'}, status=403)
    from dashboard.views import build_software_inventory, latest_snapshot_rows

    latest_rows = latest_snapshot_rows(active_only=True)
    rows, _summary = build_software_inventory(snapshot_rows=latest_rows)
    now = timezone.now()
    stale_after = timedelta(hours=max(1, int(getattr(settings, 'NIGHTOWL_SOFTWARE_INVENTORY_STALE_HOURS', 24))))
    endpoints_by_id = {}
    for endpoint, snapshot in latest_rows:
        age = now - snapshot.collected_at
        if age < timedelta(0):
            inventory_state = 'unknown'
        else:
            inventory_state = 'stale' if age > stale_after else 'current'
        endpoints_by_id[str(endpoint.id)] = {
            'id': str(endpoint.id),
            'hostname': endpoint.hostname,
            'inventory_at': snapshot.collected_at.isoformat(),
            'received_at': snapshot.received_at.isoformat(),
            'inventory_state': inventory_state,
        }

    query = str(request.GET.get('q', '')).strip().casefold()
    publisher_filter = str(request.GET.get('publisher', '')).strip().casefold()
    items = []
    for row in rows:
        related_endpoints = []
        for related in row['endpoints']:
            endpoint_id = str(related['endpoint'].id)
            related_endpoints.append({
                **endpoints_by_id.get(endpoint_id, {
                    'id': endpoint_id,
                    'hostname': related['endpoint'].hostname,
                    'inventory_at': related['snapshot'].collected_at.isoformat(),
                    'received_at': related['snapshot'].received_at.isoformat(),
                    'inventory_state': 'unknown',
                }),
                'version': related['version'] or None,
            })
        haystack = ' '.join([
            row['name'], row['publisher'], *row['versions'],
            *(endpoint['hostname'] for endpoint in related_endpoints),
        ]).casefold()
        if query and query not in haystack:
            continue
        if publisher_filter and publisher_filter != row['publisher'].casefold():
            continue
        freshness = [endpoint['inventory_state'] for endpoint in related_endpoints]
        items.append({
            'key': row['key'],
            'name': row['name'],
            'publisher': row['publisher'],
            'versions': row['versions'],
            'endpoint_count': row['endpoint_count'],
            'latest_seen_at': row['latest_seen_at'].isoformat(),
            'latest_collected_at': row['latest_collected_at'].isoformat(),
            'current_count': freshness.count('current'),
            'stale_count': freshness.count('stale'),
            'unknown_count': freshness.count('unknown'),
            'endpoints': sorted(related_endpoints, key=lambda item: item['hostname'].casefold()),
        })

    active_endpoint_count = AgentMachine.objects.filter(is_active=True).count()
    return JsonResponse({
        'items': items,
        'summary': {
            'software_count': len(items),
            'install_count': sum(item['endpoint_count'] for item in items),
            'endpoint_count': active_endpoint_count,
            'endpoints_with_inventory': sum(1 for endpoint, _ in latest_rows if endpoint.is_active),
            'without_inventory_count': max(0, active_endpoint_count - sum(1 for endpoint, _ in latest_rows if endpoint.is_active)),
            'stale_endpoint_count': sum(
                1 for endpoint, _ in latest_rows
                if endpoint.is_active and endpoints_by_id[str(endpoint.id)]['inventory_state'] == 'stale'
            ),
            'unknown_endpoint_count': sum(
                1 for endpoint, _ in latest_rows
                if endpoint.is_active and endpoints_by_id[str(endpoint.id)]['inventory_state'] == 'unknown'
            ),
            'updated_at': now.isoformat(),
        },
    })


@require_GET
@never_cache
def software_packages_data(request):
    if not _authorized(request) or not (has_homologated_operations_access(request.user)
            or request.user.is_superuser or request.user.has_perm('agents.view_softwarepackagerecord')):
        return JsonResponse({'error': 'forbidden'}, status=403)
    query = str(request.GET.get('q', '')).strip()
    packages = SoftwarePackageRecord.objects.all()
    if query:
        from django.db.models import Q
        packages = packages.filter(Q(friendly_name__icontains=query) | Q(original_filename__icontains=query))
    return JsonResponse({'items': [{
        'id': str(package.id),
        'friendly_name': package.friendly_name,
        'original_filename': package.original_filename,
        'description': package.description,
        'package_type': package.package_type,
        'version': package.version or None,
        'revision': package.revision,
        'has_file': bool(package.artifact_key),
        'artifact_uploaded_at': package.artifact_uploaded_at.isoformat() if package.artifact_uploaded_at else None,
        'uploaded_by': package.uploaded_by.get_username() if package.uploaded_by else None,
        'last_modified_by': package.last_modified_by.get_username() if package.last_modified_by else None,
        'size_bytes': package.size_bytes,
        'sha256': package.sha256 or None,
        'signature_status': package.signature_status,
        'signer': package.signer or None,
        'approval_status': package.approval_status,
        'artifact_revision': package.artifact_revision,
        'execution_profile_status': package.execution_profile_status,
        'execution_profile_revision': package.execution_profile_revision,
        'execution_profile_approved_at': package.execution_profile_approved_at.isoformat() if package.execution_profile_approved_at else None,
        'execution_profile_approved_by': package.execution_profile_approved_by.get_username() if package.execution_profile_approved_by else None,
        'profile_binding_current': package_profile_binding_matches(package),
        'operation_readiness': {
            operation: package_operation_is_ready(package, operation)
            for operation in ('install', 'update', 'uninstall')
        },
        'dispatch_available': False,
        'approved_at': package.approved_at.isoformat() if package.approved_at else None,
        'approved_by': package.approved_by.get_username() if package.approved_by else None,
        'revoked_at': package.revoked_at.isoformat() if package.revoked_at else None,
        'revoked_by': package.revoked_by.get_username() if package.revoked_by else None,
        'created_at': package.created_at.isoformat(),
        'created_by': package.created_by.get_username() if package.created_by else None,
        'updated_at': package.updated_at.isoformat(),
        'download_url': reverse('software-package-download', kwargs={'pk': package.pk}),
    } for package in packages.select_related(
        'approved_by', 'revoked_by', 'created_by', 'uploaded_by', 'last_modified_by',
        'execution_profile_approved_by',
    )]})
