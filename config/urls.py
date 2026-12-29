"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.conf import settings
from django.conf.urls.static import static
from django.urls import include, path
from dashboard import automation_views
from dashboard import alert_policy_views, noc_actions, noc_notifications

from dashboard import views as dashboard_views
from dashboard import ad_install_views
from dashboard import agent_recovery_views
from dashboard import remote_install_batch_views
from dashboard import asset_record_views
from dashboard import capacity_views
from dashboard import software_center_views
from dashboard import software_package_views
from dashboard import software_publisher_views
from dashboard import software_campaign_views
from dashboard import printer_profile_views
from dashboard import printer_campaign_views
from dashboard import approved_script_views
from agents import software_operation_views
from dashboard import fleet_views
from dashboard import stable_coverage_views
from config import views as config_views
from tickets import views as ticket_views

urlpatterns = [
    path('', dashboard_views.index, name='home'),
    path('admin/', admin.site.urls),
    path('accounts/login/', config_views.NightOwlLoginView.as_view(), name='login'),
    path('accounts/logout/', config_views.nightowl_logout, name='logout'),
    path('accounts/', include('django.contrib.auth.urls')),
    path('api/agent/', include('agents.urls')),
    path('api/agent/releases/<uuid:pk>/rollout-preview/', fleet_views.rollout_preview, name='api-rollout-preview'),
    path('api/agent/releases/<uuid:pk>/rollout-preview/validate/', fleet_views.rollout_preview, {'validate': True}, name='api-rollout-preview-validate'),
    path('api/endpoints/bulk-policy/', fleet_views.bulk_policy, name='api-endpoints-bulk-policy'),
    path('api/agent/releases/<uuid:pk>/rollout-campaigns/', fleet_views.rollout_campaign_create, name='api-rollout-campaign-create'),
    path('api/agent/rollout-campaigns/<uuid:pk>/', fleet_views.rollout_detail, name='api-rollout-detail'),
    path('api/agent/rollout-campaigns/<uuid:pk>/actions/', fleet_views.rollout_control, name='api-rollout-actions'),
    path('api/agent/rollout-campaigns/<uuid:pk>/waves/<uuid:wave_id>/actions/', fleet_views.rollout_control, name='api-rollout-wave-actions'),
    path('api/agent/stable-coverage/', stable_coverage_views.stable_coverage_data, name='api-stable-coverage'),
    path('api/agent/stable-coverage/<uuid:release_id>/rounds/', stable_coverage_views.stable_coverage_rounds, name='api-stable-coverage-rounds'),
    path('api/agent/stable-coverage/<uuid:release_id>/targets/<uuid:target_id>/attempts/', stable_coverage_views.stable_coverage_attempts, name='api-stable-coverage-attempts'),
    path('agent-rollouts/', fleet_views.rollout_operations, name='agent-rollouts'),
    path('approved-scripts/', approved_script_views.approved_script_library, name='approved-script-library'),
    path('api/endpoints/<str:pk>/', dashboard_views.endpoint_detail_data, name='api-endpoint-detail'),
    path('api/deployments/windows/', dashboard_views.deployment_create, name='api-deployment-create'),
    path('api/deployments/windows/history/', dashboard_views.deployment_history, name='api-deployment-history'),
    path('api/deployments/windows/batches/<uuid:pk>/issue/', dashboard_views.deployment_batch_issue, name='api-deployment-batch-issue'),
    path('api/deployments/windows/batches/<uuid:pk>/revoke/', dashboard_views.deployment_batch_revoke, name='api-deployment-batch-revoke'),
    path('api/deployments/windows/<uuid:pk>/', dashboard_views.deployment_status, name='api-deployment-status'),
    path('api/endpoints/<str:pk>/jobs/', dashboard_views.endpoint_job_create, name='api-endpoint-job-create'),
    path('api/endpoints/<uuid:endpoint_id>/asset-records/', asset_record_views.endpoint_asset_records,
         name='api-endpoint-asset-records'),
    path('api/software/packages/<uuid:package_id>/operations/<uuid:endpoint_id>/',
         software_operation_views.software_operation_create, name='api-software-operation-create'),
    path('api/software/endpoints/<uuid:endpoint_id>/operation-options/',
         software_operation_views.software_operation_options, name='api-software-operation-options'),
    path('api/software/operation-endpoints/', software_operation_views.software_operation_endpoints,
         name='api-software-operation-endpoints'),
    path('api/endpoints/<str:pk>/jobs/<uuid:job_id>/mark-failed/', dashboard_views.endpoint_job_mark_failed, name='api-endpoint-job-mark-failed'),
    path('api/endpoints/<str:pk>/uninstall/', dashboard_views.endpoint_uninstall_request, name='api-endpoint-uninstall'),
    path('api/endpoints/<uuid:pk>/remove-status/', dashboard_views.endpoint_removal_status, name='api-endpoint-removal-status'),
    path('api/endpoints/<str:pk>/uninstall/<uuid:request_id>/cancel/', dashboard_views.endpoint_uninstall_cancel, name='api-endpoint-uninstall-cancel'),
    path('api/endpoints/<str:pk>/update-policy/', dashboard_views.endpoint_update_policy_update, name='api-endpoint-update-policy'),
    path('api/access-inventory/', include('access_inventory.api_urls')),
    path('access-inventory/', include('access_inventory.urls')),
    path('dashboard/', include('dashboard.urls')),
    path('tickets/', include('tickets.urls')),
    path('meus-chamados/', ticket_views.ticket_requester_list, name='requester-ticket-list'),
    path('meus-chamados/abrir/', ticket_views.ticket_requester_create, name='requester-ticket-create'),
    path('meus-chamados/<int:number>/', ticket_views.ticket_requester_detail, name='requester-ticket-detail'),
    path('meus-chamados/<int:number>/responder/', ticket_views.ticket_requester_comment, name='requester-ticket-comment'),
    path('meus-chamados/<int:number>/reabrir/', ticket_views.ticket_requester_reopen, name='requester-ticket-reopen'),
    path('portal/chamados/', ticket_views.ticket_portal_list, name='ticket-portal-list'),
    path('portal/chamados/<int:number>/', ticket_views.ticket_portal_detail, name='ticket-portal-detail'),
    path('portal/chamados/<int:number>/comment/', ticket_views.ticket_portal_comment, name='ticket-portal-comment'),
    path('portal/chamados/<int:number>/reopen/', ticket_views.ticket_portal_reopen, name='ticket-portal-reopen'),
    path('noc/', dashboard_views.noc_view, name='noc'),
    path('noc/notifications/', noc_notifications.noc_notifications, name='noc-notifications'),
    path('noc/alerts/<uuid:pk>/<slug:action>/', noc_actions.noc_alert_action, name='noc-alert-action'),
    path('alerts/', dashboard_views.alerts_list, name='alerts-list'),
    path('capacity/', capacity_views.capacity_page, name='capacity-page'),
    path('hardware-inventory/', capacity_views.hardware_inventory_page, name='hardware-inventory'),
    path('api/hardware-inventory/overview/', capacity_views.hardware_inventory_overview, name='api-hardware-inventory-overview'),
    path('api/hardware-inventory/<uuid:pk>/', capacity_views.hardware_inventory_detail, name='api-hardware-inventory-detail'),
    path('api/capacity/overview/', capacity_views.capacity_overview, name='api-capacity-overview'),
    path('api/capacity/<uuid:pk>/', capacity_views.capacity_detail, name='api-capacity-detail'),
    path('api/capacity/<uuid:pk>/series/', capacity_views.capacity_series, name='api-capacity-series'),
    path('events/', dashboard_views.events_list, name='events-list'),
    path('jobs/', dashboard_views.jobs_list, name='jobs-list'),
    path('jobs/data/', dashboard_views.jobs_data, name='jobs-data'),
    path('jobs/automations/policies/signals/', automation_views.intelligent_policy_signals,
         name='job-intelligent-policy-signals'),
    path('jobs/automations/policies/scope-catalog/', automation_views.intelligent_policy_scope_catalog,
         name='job-intelligent-policy-scope-catalog'),
    path('jobs/automations/policies/scope-bindings/', automation_views.intelligent_policy_scope_binding,
         name='job-intelligent-policy-scope-binding'),
    path('jobs/automations/policies/preview/', automation_views.intelligent_policies,
         name='job-intelligent-policy-preview'),
    path('jobs/automations/policies/', automation_views.intelligent_policies,
         name='job-intelligent-policies'),
    path('jobs/automations/policies/<uuid:policy_id>/', automation_views.intelligent_policies,
         name='job-intelligent-policy-detail'),
    path('jobs/automations/policies/<uuid:policy_id>/run/', automation_views.intelligent_policy_run,
         name='job-intelligent-policy-run'),
    path('jobs/automations/', automation_views.automations, name='job-automations'),
    path('api/endpoints/<uuid:endpoint_id>/automation-policies/', automation_views.endpoint_policies, name='api-endpoint-automation-policies'),
    path('api/endpoints/<uuid:endpoint_id>/automation-policies/<uuid:definition_id>/run/', automation_views.endpoint_policy_run, name='api-endpoint-automation-policy-run'),
    path('jobs/automations/telemetry-health/', automation_views.telemetry_analysis_scheduler_health,
         name='telemetry-analysis-scheduler-health'),
    path('jobs/automations/targets/', automation_views.targets, name='job-automation-targets'),
    path('jobs/automations/<uuid:definition_id>/', automation_views.automations, name='job-automation-detail'),
    path('jobs/occurrences/<uuid:occurrence_id>/cancel/', automation_views.occurrence_cancel, name='job-occurrence-cancel'),
    path('maintenance/', dashboard_views.maintenance_list, name='maintenance-list'),
    path('maintenance/email-outbox/', dashboard_views.email_outbox_list, name='email-outbox-list'),
    path('maintenance/email-outbox/process/', dashboard_views.email_outbox_process, name='email-outbox-process'),
    path('maintenance/email-outbox/retry-failed/', dashboard_views.email_outbox_retry_all, name='email-outbox-retry-all'),
    path('maintenance/email-outbox/<uuid:pk>/retry/', dashboard_views.email_outbox_retry, name='email-outbox-retry'),
    path('maintenance/email-outbox/<uuid:pk>/cancel/', dashboard_views.email_outbox_cancel, name='email-outbox-cancel'),
    path('maintenance/email-outbox/<uuid:pk>/pending/', dashboard_views.email_outbox_pending, name='email-outbox-pending'),
    path('agent-install/', dashboard_views.agent_install, name='agent-install'),
    path('agent-install/ad-computers/scan/', ad_install_views.scan_ad_computers, name='agent-install-ad-scan'),
    path('agent-install/ad-computers/preflight/', ad_install_views.preflight_ad_computer, name='agent-install-ad-preflight'),
    path('agent-install/ad-computers/install/', ad_install_views.install_ad_computer, name='agent-install-ad-install'),
    path('agent-install/endpoints/<uuid:pk>/recover/', agent_recovery_views.recover, name='agent-offline-recovery'),
    path('agent-install/endpoints/<uuid:pk>/diagnose/', agent_recovery_views.diagnose, name='agent-offline-diagnose'),
    path('agent-install/endpoints/<uuid:pk>/winrm-check/', agent_recovery_views.connectivity, name='agent-winrm-check'),
    path('agent-install/endpoints/<uuid:pk>/recovery-status/', agent_recovery_views.recovery_status, name='agent-recovery-status'),
    path('agent-install/install-jobs/<uuid:pk>/', ad_install_views.remote_install_status, name='agent-install-job-status'),
    path('agent-install/install-batches/', remote_install_batch_views.batches, name='agent-install-batches'),
    path('agent-install/install-batches/<uuid:pk>/', remote_install_batch_views.batch_detail, name='agent-install-batch-detail'),
    path('agent-install/install-batches/<uuid:pk>/retry/', remote_install_batch_views.batch_retry, name='agent-install-batch-retry'),
    path('agent-install/install-batches/<uuid:pk>/mark-stalled/', remote_install_batch_views.batch_mark_stalled, name='agent-install-batch-mark-stalled'),
    path('agents/download/', dashboard_views.agent_install, name='agent-download'),
    path('agent-releases/', dashboard_views.agent_releases, name='agent-releases'),
    path('agent-releases/<uuid:pk>/action/', dashboard_views.agent_release_action, name='agent-release-action'),
    path('agent-install/enrollment/<uuid:pk>/revoke/', dashboard_views.agent_enrollment_revoke, name='agent-enrollment-revoke'),
    path('software/', software_center_views.software_center, name='software-inventory'),
    path('software/data/inventory/', software_center_views.software_inventory_data, name='software-inventory-data'),
    path('software/data/packages/', software_center_views.software_packages_data, name='software-packages-data'),
    path('software/packages/create/', software_package_views.software_package_create, name='software-package-create'),
    path('software/packages/<uuid:pk>/', software_package_views.software_package_detail, name='software-package-detail'),
    path('software/packages/<uuid:pk>/analyze/', software_package_views.software_package_analyze, name='software-package-analyze'),
    path('software/packages/<uuid:pk>/update/', software_package_views.software_package_update, name='software-package-update'),
    path('software/packages/<uuid:pk>/replace/', software_package_views.software_package_replace, name='software-package-replace'),
    path('software/packages/<uuid:pk>/profile/', software_package_views.software_package_profile, name='software-package-profile'),
    path('software/packages/<uuid:pk>/profile/approve/', software_package_views.software_package_profile_approve, name='software-package-profile-approve'),
    path('software/packages/<uuid:pk>/approve/', software_package_views.software_package_approve, name='software-package-approve'),
    path('software/packages/<uuid:pk>/revoke/', software_package_views.software_package_revoke, name='software-package-revoke'),
    path('software/packages/<uuid:pk>/delete/', software_package_views.software_package_delete, name='software-package-delete'),
    path('software/packages/<uuid:pk>/download/', software_package_views.software_package_download, name='software-package-download'),
    path('software/data/publishers/', software_publisher_views.software_publishers_data, name='software-publishers-data'),
    path('software/publishers/create/', software_publisher_views.software_publisher_create, name='software-publisher-create'),
    path('software/publishers/<uuid:pk>/approve/', software_publisher_views.software_publisher_approve, name='software-publisher-approve'),
    path('software/publishers/<uuid:pk>/revoke/', software_publisher_views.software_publisher_revoke, name='software-publisher-revoke'),
    path('software/publishers/<uuid:pk>/grants/', software_publisher_views.software_publisher_grant_create, name='software-publisher-grant-create'),
    path('software/publisher-grants/<uuid:pk>/approve/', software_publisher_views.software_publisher_grant_approve, name='software-publisher-grant-approve'),
    path('software/publisher-grants/<uuid:pk>/revoke/', software_publisher_views.software_publisher_grant_revoke, name='software-publisher-grant-revoke'),
    path('software/campaigns/endpoints/', software_campaign_views.software_campaign_endpoints, name='software-campaign-endpoints'),
    path('software/campaigns/preview/', software_campaign_views.software_campaign_preview, name='software-campaign-preview'),
    path('software/campaigns/', software_campaign_views.software_campaign_list, name='software-campaign-list'),
    path('software/campaigns/create/', software_campaign_views.software_campaign_create, name='software-campaign-create'),
    path('software/campaigns/<uuid:campaign_id>/', software_campaign_views.software_campaign_detail, name='software-campaign-detail'),
    path('software/campaigns/<uuid:campaign_id>/<slug:action>/', software_campaign_views.software_campaign_action, name='software-campaign-action'),
    path('software/publishers/sync/<uuid:endpoint_id>/', software_publisher_views.software_publisher_sync_endpoint, name='software-publisher-sync-endpoint'),
    path('software/publishers/reconcile/', software_publisher_views.software_publisher_reconcile, name='software-publisher-reconcile'),
    path('software/printer-profiles/', printer_profile_views.printer_profiles, name='printer-profiles'),
    path('software/printer-profiles/create/', printer_profile_views.printer_profile_create, name='printer-profile-create'),
    path('software/printer-profiles/<uuid:pk>/', printer_profile_views.printer_profile_detail, name='printer-profile-detail'),
    path('software/printer-profiles/<uuid:pk>/revise/', printer_profile_views.printer_profile_revise, name='printer-profile-revise'),
    path('software/printer-profiles/<uuid:pk>/revisions/<int:revision>/approve/', printer_profile_views.printer_profile_approve, name='printer-profile-approve'),
    path('software/printer-profiles/<uuid:pk>/revisions/<int:revision>/revoke/', printer_profile_views.printer_profile_revoke, name='printer-profile-revoke'),
    path('software/printer-campaigns/endpoints/', printer_campaign_views.printer_campaign_endpoints, name='printer-campaign-endpoints'),
    path('software/printer-campaigns/preview/', printer_campaign_views.printer_campaign_preview_view, name='printer-campaign-preview'),
    path('software/printer-campaigns/create/', printer_campaign_views.printer_campaign_create_view, name='printer-campaign-create'),
    path('software/printer-campaigns/', printer_campaign_views.printer_campaign_list_view, name='printer-campaign-list'),
    path('software/printer-campaigns/<uuid:campaign_id>/', printer_campaign_views.printer_campaign_detail_view, name='printer-campaign-detail'),
    path('software/printer-campaigns/<uuid:campaign_id>/<slug:action>/', printer_campaign_views.printer_campaign_action_view, name='printer-campaign-action'),
    path('software/printer-campaigns/<uuid:campaign_id>/targets/<uuid:target_id>/verify/', printer_campaign_views.printer_campaign_target_verify_view, name='printer-campaign-target-verify'),
    path('policies/alerts/', alert_policy_views.alert_policies, name='alert-policies'),
    path('policies/alerts/<slug:key>/', alert_policy_views.edit_alert_policy, name='alert-policy-edit'),
    path('software-policies/', dashboard_views.software_policies, name='software-policies'),
    path('software-policies/create/', dashboard_views.software_policy_create, name='software-policy-create'),
    path('software-policies/<uuid:pk>/update/', dashboard_views.software_policy_update, name='software-policy-update'),
    path('software-policies/<uuid:pk>/toggle-active/', dashboard_views.software_policy_toggle_active, name='software-policy-toggle-active'),
    path('software-policies/<uuid:pk>/delete/', dashboard_views.software_policy_delete, name='software-policy-delete'),
    path('software-policies/<uuid:pk>/exceptions/add/', dashboard_views.software_policy_exception_add, name='software-policy-exception-add'),
    path('software-policies/exceptions/<uuid:pk>/remove/', dashboard_views.software_policy_exception_remove, name='software-policy-exception-remove'),
    path('software/detail/', dashboard_views.software_detail, name='software-detail'),
    path('software/export/', dashboard_views.software_export, name='software-export'),
    path('alerts/<uuid:pk>/acknowledge/', dashboard_views.alert_acknowledge, name='alert-acknowledge'),
    path('alerts/<uuid:pk>/resolve/', dashboard_views.alert_resolve, name='alert-resolve'),
    path('alerts/<uuid:pk>/mute/', dashboard_views.alert_mute, name='alert-mute'),
    path('alerts/<uuid:pk>/comment/', dashboard_views.alert_comment, name='alert-comment'),
    path('endpoints/', dashboard_views.endpoint_list, name='endpoint-list'),
    path('endpoints/<str:pk>/', dashboard_views.endpoint_detail, name='endpoint-detail'),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
