from django.urls import path

from .views import (
    AgentEnrollView,
    AgentDeploymentBootstrapScriptView,
    AgentDeploymentCompleteView,
    AgentDeploymentMetadataView,
    AgentSelfUninstallAuthorizeView,
    AgentSelfUninstallConsumeView,
    AgentHeartbeatView,
    AgentInventoryCollectionView,
    AgentJobsPullView,
    AgentJobsResultView,
    AgentStatusView,
    AgentUpdatePolicyView,
)
from .telemetry_views import AgentTelemetryView, EndpointTelemetrySummaryView, EndpointTelemetryView
from .telemetry_live import LiveOperatorView, LiveAgentControlView, LiveAgentPointsView
from .job_control import AgentJobSignalView, AgentJobStartedView
from .terminal_sessions import TerminalOperatorView, TerminalCancelView, TerminalAgentPollView, TerminalOperatorStatusView, TerminalOperatorConnectView, TerminalAgentConsentView
from .operational_actions import OperationalActionView
from .native_actions import NativeActionCatalogView
from .script_library import (ApprovedScriptBatchExecuteView, ApprovedScriptCatalogView,
                             ApprovedScriptEndpointsView, ApprovedScriptHistoryView)
from .service_manager import ServiceManagerAvailabilityView, ServiceManagerJobView, ServiceManagerActionView
from .software_operation_views import (AgentSoftwareOperationArtifactView,
                                       AgentSoftwareOperationReconciliationView,
                                       AgentSoftwareOperationProfileView,
                                       software_operation_reconcile)
from .printer_inventory import PrinterInventoryView
from .printer_operations import PrinterOperationView
from .windows_update import WindowsUpdateView
from .disk_cleanup import DiskCleanupView
from .restart_management import RestartManagementView, RestartApprovalView, RestartIntentControlView

urlpatterns = [
    path('terminal/status/<uuid:session_id>/', TerminalOperatorStatusView.as_view(), name='terminal-session-status'),
    path('terminal/connect/<uuid:session_id>/', TerminalOperatorConnectView.as_view(), name='terminal-session-connect'),
    path('terminal/consent/<uuid:session_id>/', TerminalAgentConsentView.as_view(), name='terminal-agent-consent'),
    path('terminal/sessions/<uuid:endpoint_id>/', TerminalOperatorView.as_view(), name='terminal-session-request'),
    path('terminal/cancel/<uuid:session_id>/', TerminalCancelView.as_view(), name='terminal-session-cancel'),
    path('terminal/poll/', TerminalAgentPollView.as_view(), name='terminal-agent-poll'),
    path('approved-scripts/', ApprovedScriptCatalogView.as_view(), name='approved-script-catalog'),
    path('approved-scripts/execute/', ApprovedScriptBatchExecuteView.as_view(), name='approved-script-batch-execute'),
    path('approved-scripts/endpoints/', ApprovedScriptEndpointsView.as_view(), name='approved-script-endpoints'),
    path('approved-scripts/history/', ApprovedScriptHistoryView.as_view(), name='approved-script-history'),
    path('service-manager/<uuid:endpoint_id>/availability/', ServiceManagerAvailabilityView.as_view(), name='service-manager-availability'),
    path('service-manager/<uuid:endpoint_id>/', ServiceManagerJobView.as_view(), name='service-manager-create'),
    path('service-manager/<uuid:endpoint_id>/jobs/<uuid:job_id>/', ServiceManagerJobView.as_view(), name='service-manager-job'),
    path('service-manager/<uuid:endpoint_id>/actions/', ServiceManagerActionView.as_view(), name='service-manager-action-create'),
    path('service-manager/<uuid:endpoint_id>/actions/<uuid:job_id>/', ServiceManagerActionView.as_view(), name='service-manager-action-status'),
    path('printer-inventory/<uuid:endpoint_id>/', PrinterInventoryView.as_view(), name='printer-inventory'),
    path('printer-inventory/<uuid:endpoint_id>/jobs/<uuid:job_id>/', PrinterInventoryView.as_view(), name='printer-inventory-job'),
    path('printer-operations/<uuid:endpoint_id>/', PrinterOperationView.as_view(), name='printer-operation-create'),
    path('printer-operations/<uuid:endpoint_id>/jobs/<uuid:job_id>/', PrinterOperationView.as_view(), name='printer-operation-job'),
    path('windows-update/<uuid:endpoint_id>/', WindowsUpdateView.as_view(), name='windows-update'),
    path('windows-update/<uuid:endpoint_id>/jobs/<uuid:job_id>/', WindowsUpdateView.as_view(), name='windows-update-job'),
    path('disk-cleanup/<uuid:endpoint_id>/', DiskCleanupView.as_view(), name='disk-cleanup'),
    path('disk-cleanup/<uuid:endpoint_id>/jobs/<uuid:job_id>/', DiskCleanupView.as_view(), name='disk-cleanup-job'),
    path('restart-management/<uuid:endpoint_id>/', RestartManagementView.as_view(), name='restart-management'),
    path('restart-management/intents/<uuid:intent_id>/approve/', RestartApprovalView.as_view(), name='restart-management-approve'),
    path('restart-management/intents/<uuid:intent_id>/cancel/', RestartIntentControlView.as_view(), name='restart-management-cancel'),
    path('operational-actions/<uuid:endpoint_id>/', OperationalActionView.as_view(), name='operational-action-create'),
    path('native-actions/', NativeActionCatalogView.as_view(), name='native-action-catalog'),
    path('native-actions/<uuid:endpoint_id>/', NativeActionCatalogView.as_view(), name='native-action-catalog-endpoint'),
    path('jobs/signal/', AgentJobSignalView.as_view(), name='agent-jobs-signal'),
    path('jobs/<uuid:job_id>/started/', AgentJobStartedView.as_view(), name='agent-jobs-started'),
    path('telemetry/control/', LiveAgentControlView.as_view(), name='agent-telemetry-control'),
    path('telemetry/live/', LiveAgentPointsView.as_view(), name='agent-telemetry-live'),
    path('telemetry/live/<uuid:endpoint_id>/', LiveOperatorView.as_view(), name='endpoint-telemetry-live'),
    path('telemetry/', AgentTelemetryView.as_view(), name='agent-telemetry'),
    path('telemetry/<uuid:endpoint_id>/', EndpointTelemetryView.as_view(), name='endpoint-telemetry'),
    path('telemetry/<uuid:endpoint_id>/summary/', EndpointTelemetrySummaryView.as_view(), name='endpoint-telemetry-summary'),
    path('deployments/bootstrap.ps1', AgentDeploymentBootstrapScriptView.as_view(), name='agent-deployment-bootstrap'),
    path('deployments/metadata/', AgentDeploymentMetadataView.as_view(), name='agent-deployment-metadata'),
    path('deployments/complete/', AgentDeploymentCompleteView.as_view(), name='agent-deployment-complete'),
    path('self-uninstall/authorize/', AgentSelfUninstallAuthorizeView.as_view(), name='agent-self-uninstall-authorize'),
    path('self-uninstall/consume/', AgentSelfUninstallConsumeView.as_view(), name='agent-self-uninstall-consume'),
    path('enroll/', AgentEnrollView.as_view(), name='agent-enroll'),
    path('heartbeat/', AgentHeartbeatView.as_view(), name='agent-heartbeat'),
    path('status/', AgentStatusView.as_view(), name='agent-status'),
    path('update-policy/', AgentUpdatePolicyView.as_view(), name='agent-update-policy'),
    path('inventory/', AgentInventoryCollectionView.as_view(collection_type='full_inventory'), name='agent-inventory'),
    path('inventory/system/', AgentInventoryCollectionView.as_view(collection_type='system'), name='agent-inventory-system'),
    path('inventory/hardware/', AgentInventoryCollectionView.as_view(collection_type='hardware'), name='agent-inventory-hardware'),
    path('inventory/network/', AgentInventoryCollectionView.as_view(collection_type='network'), name='agent-inventory-network'),
    path('inventory/disks/', AgentInventoryCollectionView.as_view(collection_type='disk'), name='agent-inventory-disks'),
    path('inventory/security/', AgentInventoryCollectionView.as_view(collection_type='security'), name='agent-inventory-security'),
    path('inventory/software/', AgentInventoryCollectionView.as_view(collection_type='software'), name='agent-inventory-software'),
    path('inventory/patches/', AgentInventoryCollectionView.as_view(collection_type='patches'), name='agent-inventory-patches'),
    path('collect/', AgentInventoryCollectionView.as_view(collection_type='full_inventory'), name='agent-collect'),
    path('jobs/pull/', AgentJobsPullView.as_view(), name='agent-jobs-pull'),
    path('jobs/result/', AgentJobsResultView.as_view(), name='agent-jobs-result'),
    path('software-operations/jobs/<uuid:job_id>/artifact/',
         AgentSoftwareOperationArtifactView.as_view(), name='agent-software-operation-artifact'),
    path('software-operations/jobs/<uuid:job_id>/profile/',
         AgentSoftwareOperationProfileView.as_view(), name='agent-software-operation-profile'),
    path('software-operations/operations/<uuid:operation_id>/reconciliation/',
         AgentSoftwareOperationReconciliationView.as_view(), name='agent-software-operation-reconciliation'),
    path('software-operations/<uuid:operation_id>/reconcile/',
         software_operation_reconcile, name='software-operation-reconcile'),
]
