using System.Text.Json;
using NightOwl.Agent.Shared;
using NightOwl.Agent.Windows.Collectors;
using NightOwl.Agent.Windows.Jobs;
using NightOwl.Agent.Windows.Models;
using NightOwl.Agent.Windows.Services;

internal static class OperationalActionTests
{
    private static void Check(bool value, string message) { if (!value) throw new Exception(message); }
    private static AgentJobRequest Job(string action = "query_service", object? parameters = null, object? version = null) => new()
    {
        Id = Guid.NewGuid().ToString(), Type = "operational_action", TimeoutSeconds = 5,
        Payload = new() { ["action_id"] = action, ["action_version"] = version ?? 1,
            ["parameters"] = parameters ?? (action == "query_service" ? new { service_name = "EventLog" } : new { }) }
    };

    internal static async Task RunAsync()
    {
        Check(WindowsRestartNative.ResolveRebootState(new string?[] { "pending", "not_pending" }) == "pending",
            "A positive reboot-pending source must take precedence over a negative source.");
        Check(WindowsRestartNative.ResolveRebootState(new string?[] { "not_pending", "not_pending" }) == "not_pending",
            "Reboot absence requires every source to have been read successfully.");
        Check(WindowsRestartNative.ResolveRebootState(new string?[] { "not_pending", "indeterminate" }) == "indeterminate",
            "An unreadable reboot source must not be interpreted as no reboot pending.");
        Check(WindowsRestartNative.ResolveRebootState(Array.Empty<string?>()) == "indeterminate",
            "No reboot evidence must remain indeterminate.");
        Check(WindowsRestartNative.MessageByteLength("AΩ") == 4
            && WindowsRestartNative.MessageByteLength("🚀") == 4,
            "WTS Unicode string lengths must be measured in UTF-16 bytes.");
        Check(WindowsRestartNative.SessionInfoNativeSize == (IntPtr.Size == 8 ? 24 : 12),
            "WTS session rows must respect native pointer alignment on the current architecture.");
        var blockedRestartNative = new RestartNativeFake(sessionState: "users_present", rebootState: "pending");
        var blockedRestart = (Dictionary<string, object?>)RunRestart(blockedRestartNative,
            RestartJob("when_no_users", "execute", maintenanceAuthorized: true));
        Check((blockedRestart["output"] as Dictionary<string, object?>)?["state"]?.ToString() == "blocked"
            && blockedRestartNative.RestartCalls == 0,
            "A connected or unknown interactive user must prevent unattended restart.");
        var allowedRestartNative = new RestartNativeFake(sessionState: "none", rebootState: "indeterminate");
        var requestedRestart = (Dictionary<string, object?>)RunRestart(allowedRestartNative,
            RestartJob("when_no_users", "execute", maintenanceAuthorized: true));
        var restartOutput = requestedRestart["output"] as Dictionary<string, object?>;
        var restartEvidence = restartOutput?.GetValueOrDefault("evidence") as Dictionary<string, object?>;
        Check(restartOutput?.GetValueOrDefault("state")?.ToString() == "reboot_requested"
            && allowedRestartNative.RestartCalls == 1
            && Equals(restartEvidence?.GetValueOrDefault("force_apps_closed"), false),
            "Authorized maintenance did not request a non-forced reboot under the fake native executor.");
        var failedNotificationNative = new RestartNativeFake(sessionState: "users_present", rebootState: "pending")
            { NotificationDelivery = "failed", NotificationDecision = "restart" };
        var notification = (Dictionary<string, object?>)RunRestart(failedNotificationNative,
            RestartJob("notify_defer", "notify"));
        Check((notification["output"] as Dictionary<string, object?>)?["state"]?.ToString() == "no_response"
            && failedNotificationNative.RestartCalls == 0,
            "Undelivered notification must never authorize restart.");
        string restartRoot = Path.Combine(Path.GetTempPath(), "nightowl-restart-journal-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(restartRoot);
        try
        {
            string journal = Path.Combine(restartRoot, "restart.json");
            var onceOnlyNative = new RestartNativeFake("none", "pending");
            var onceOnlyAgent = new WindowsRestartAgent(onceOnlyNative, journal);
            AgentJobRequest onceOnlyJob = RestartJob("when_no_users", "execute", maintenanceAuthorized: true);
            _ = onceOnlyAgent.Execute(RestartConfig(), onceOnlyJob, CancellationToken.None);
            bool duplicateBlocked = false;
            try { _ = onceOnlyAgent.Execute(RestartConfig(), onceOnlyJob, CancellationToken.None); }
            catch (InvalidOperationException ex) when (ex.Message == "restart_result_reconciliation_required") { duplicateBlocked = true; }
            Check(onceOnlyNative.RestartCalls == 1 && duplicateBlocked,
                "A persisted restart intent must block repeating the OS reboot after service/job ambiguity.");
            RestartOperationGuard.MarkIntent(journal, "confirmed");
            bool confirmedJobReplayBlocked = false;
            try { RestartOperationGuard.EnsureNewIntent(journal, RestartConfig().MachineId, 10, onceOnlyJob.Id); }
            catch (InvalidOperationException ex) when (ex.Message == "restart_result_reconciliation_required")
            { confirmedJobReplayBlocked = true; }
            Check(confirmedJobReplayBlocked,
                "A reboot confirmed after the service returns must not let the same job request another reboot.");

            RestartOperationGuard.WriteIntent(journal, new RestartIntentRecord(1, Guid.NewGuid().ToString(),
                Guid.NewGuid().ToString(), RestartConfig().MachineId, "scheduled", DateTimeOffset.UtcNow,
                DateTimeOffset.UtcNow.AddMinutes(-5)));
            using (IDisposable? inventoryLease = await RestartOperationGuard.EnterJobAsync(RestartConfig(),
                new AgentJobRequest { Id = Guid.NewGuid().ToString(), Type = "force_inventory" },
                CancellationToken.None, journal))
                Check(inventoryLease is null,
                    "Read-only inventory needed to reconcile reboot evidence must not be blocked by the local journal.");
            using (IDisposable? inspectionLease = await RestartOperationGuard.EnterJobAsync(RestartConfig(),
                new AgentJobRequest { Id = Guid.NewGuid().ToString(), Type = "operational_action",
                    Payload = new Dictionary<string, object?> { ["action_id"] = "windows_restart",
                        ["restart_context"] = new { phase = "inspect" } } },
                CancellationToken.None, journal))
                Check(inspectionLease is null,
                    "A read-only restart inspection must be allowed to reconcile the pending local journal.");
            using (IDisposable? printerVerifyLease = await RestartOperationGuard.EnterJobAsync(RestartConfig(),
                new AgentJobRequest { Id = Guid.NewGuid().ToString(), Type = "operational_action",
                    Payload = new Dictionary<string, object?> { ["action_id"] = "printer_profile_operation",
                        ["parameters"] = new { operation = "verify" } } },
                CancellationToken.None, journal))
                Check(printerVerifyLease is null,
                    "Read-only printer verification must remain available while a reboot journal is pending.");
            bool printerMutationBlocked = false;
            try
            {
                using IDisposable? lease = await RestartOperationGuard.EnterJobAsync(RestartConfig(),
                    new AgentJobRequest { Id = Guid.NewGuid().ToString(), Type = "operational_action",
                        Payload = new Dictionary<string, object?> { ["action_id"] = "printer_profile_operation",
                            ["parameters"] = new { operation = "install" } } },
                    CancellationToken.None, journal);
            }
            catch (InvalidOperationException ex) when (ex.Message == "restart_result_reconciliation_required")
            { printerMutationBlocked = true; }
            Check(printerMutationBlocked,
                "Printer installation must remain blocked until the pending reboot journal is resolved.");
            bool mutationBlocked = false;
            try
            {
                using IDisposable? lease = await RestartOperationGuard.EnterJobAsync(RestartConfig(),
                    new AgentJobRequest { Id = Guid.NewGuid().ToString(), Type = "install_software" },
                    CancellationToken.None, journal);
            }
            catch (InvalidOperationException ex) when (ex.Message == "restart_result_reconciliation_required") { mutationBlocked = true; }
            Check(mutationBlocked, "A scheduled reboot countdown must exclude other mutating agent operations.");
            RestartOperationGuard.EnsureNoUnresolvedIntent(journal, RestartConfig().MachineId, 10);
            Check(!File.ReadAllText(journal).Contains("scheduled", StringComparison.Ordinal),
                "A boot newer than the persisted baseline must reconcile the local restart intent.");
        }
        finally { Directory.Delete(restartRoot, recursive: true); }
        string root = Path.Combine(Path.GetTempPath(), "nightowl-actions-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(root);
        try
        {
            AgentConfig config = new() { MachineId = Guid.NewGuid().ToString(), JobsPath = Path.Combine(root, "jobs"),
                StatePath = Path.Combine(root, "state.json"), PendingResultsPath = Path.Combine(root, "results"), LogPath = Path.Combine(root, "log.jsonl") };
            JobExecutionPolicy policy = new(new JobStore(config.JobsPath));
            Check(!policy.Prepare(config, Job()).ShouldExecute, "Disabled job type accepted");
            Check(!OperationalActions.Capabilities(new AgentConfig()).Contains("operational_action:printer_profile_operation:2"),
                "Printer operation capability was available on a default local configuration");
            Check(OperationalActions.Catalog["printer_profile_operation"].Version == 2,
                "Typed printer evidence contract was not versioned independently");
            string printerScript = PrinterProfileOperationAgent.ScriptForTests;
            Check(printerScript.Contains("Win32_TCPIPPrinterPort", StringComparison.Ordinal)
                && printerScript.Contains("expected_observation_json", StringComparison.Ordinal),
                "Printer executor does not revalidate provider protocol and pre-mutation observation");
            Check(!printerScript.Contains("Remove-PrinterPort", StringComparison.Ordinal)
                && !printerScript.Contains("Remove-PrinterDriver", StringComparison.Ordinal),
                "Printer executor must preserve shared or pre-existing ports and drivers");
            Check(printerScript.Contains("pending_install", StringComparison.Ordinal)
                && printerScript.Contains("pending_remove", StringComparison.Ordinal)
                && printerScript.Contains("session_effectiveness", StringComparison.Ordinal),
                "UNC printer state does not distinguish machine registration from user-session effectiveness");
            config.AllowedJobTypes.Add("operational_action");
            Check(policy.Prepare(config, Job()).ShouldExecute,
                "Manual action was blocked by the legacy local operations enablement flag");
            config.OperationalActionsEnabled = true;
            Check(!policy.Prepare(config, Job("unknown_action")).ShouldExecute, "Unknown action accepted");
            config.AllowedOperationalActions.AddRange(new[] { "flush_dns", "query_service" });
            var manualCapabilities = OperationalActions.Capabilities(config).ToHashSet(StringComparer.Ordinal);
            Check(manualCapabilities.Contains("operational_action:flush_dns:1")
                && manualCapabilities.Contains("operational_action:query_service:1"), "Versioned manual capabilities missing");
            var windowsUpdate = Job("windows_update_install", new {
                preview_job_id = Guid.NewGuid().ToString(), selected_updates = new[] {
                    new { update_id = Guid.NewGuid().ToString(), revision = 1, category = "security" } },
                confirm_install = true, reboot_behavior = "report_only"
            });
            Check(!policy.Prepare(config, windowsUpdate).ShouldExecute &&
                !OperationalActions.Capabilities(config).Contains("windows_update_install:1"),
                "Windows Update install gate is not closed by default");
            config.AllowedOperationalActions.Add("windows_update_install");
            config.WindowsUpdateInstallEnabled = true;
            Check(OperationalActions.Capabilities(config).Contains("windows_update_install:1"),
                "Versioned Windows Update capability was not advertised after explicit local enablement");
            string securityCategory = "0fa1201d-4330-4fa8-8ae9-b877473b6441";
            string criticalCategory = "e6cf1350-c01b-414d-a61f-263d14d133b4";
            string qualityCategory = "cd5ffd1e-e932-4e3a-bf74-18bf0b1bbd83";
            string driversCategory = "ebfc1fc5-71a4-4f7b-9aca-3b9a503104a0";
            string upgradesCategory = "3689bdc8-b205-4af4-8d4a-a63924c5e9d5";
            Check(WindowsUpdateAgent.TryClassifyUpdate(1, false, true, "Security update",
                    new[] { securityCategory }, out string classified) && classified == "security",
                "Security category was not classified");
            Check(WindowsUpdateAgent.TryClassifyUpdate(1, false, true, "Critical update",
                    new[] { criticalCategory }, out classified) && classified == "critical",
                "Critical category was not classified");
            Check(WindowsUpdateAgent.TryClassifyUpdate(1, false, true, "Quality update",
                    new[] { qualityCategory }, out classified) && classified == "quality",
                "Quality category was not classified");
            foreach (var excludedCategory in new[] { driversCategory, upgradesCategory })
                Check(!WindowsUpdateAgent.TryClassifyUpdate(1, false, true, "Update",
                        new[] { securityCategory, excludedCategory }, out _),
                    "Driver or OS upgrade category was admitted");
            foreach (var excludedTitle in new[] { "Preview update", "Feature update", "Version upgrade" })
                Check(!WindowsUpdateAgent.TryClassifyUpdate(1, false, true, excludedTitle,
                        new[] { qualityCategory }, out _), "Preview or feature upgrade was admitted");
            Check(!WindowsUpdateAgent.TryClassifyUpdate(2, false, true, "Security update",
                    new[] { securityCategory }, out _) &&
                !WindowsUpdateAgent.TryClassifyUpdate(1, true, true, "Security update",
                    new[] { securityCategory }, out _) &&
                !WindowsUpdateAgent.TryClassifyUpdate(1, false, false, "Security update",
                    new[] { securityCategory }, out _), "Unsupported, browse-only, or optional update was admitted");
            using (JsonDocument conditionContext = JsonDocument.Parse(JsonSerializer.Serialize(new {
                expires_at = DateTimeOffset.UtcNow.AddMinutes(5).ToString("O"),
                conditions = new { @operator = "all", rules = new[] {
                    new { signal = "inventory.disk_min_free_percent", comparator = "gte", value = 15d } } }
            })))
            {
                var currentSamples = new Dictionary<string, double?> { ["inventory.disk_min_free_percent"] = 20d };
                Check((string)WindowsUpdateAgent.EvaluatePolicyConditions(conditionContext.RootElement,
                        currentSamples)["state"]! == "met",
                    "Locally revalidated condition did not pass current evidence");
                currentSamples["inventory.disk_min_free_percent"] = null;
                Check((string)WindowsUpdateAgent.EvaluatePolicyConditions(conditionContext.RootElement,
                        currentSamples)["state"]! == "indeterminate",
                    "Missing local condition evidence did not fail closed");
                currentSamples["inventory.disk_min_free_percent"] = 10d;
                Check((string)WindowsUpdateAgent.EvaluatePolicyConditions(conditionContext.RootElement,
                        currentSamples)["state"]! == "not_met",
                    "Unsatisfied local condition was not blocked");
                var expiredEvaluation = WindowsUpdateAgent.EvaluatePolicyConditions(conditionContext.RootElement,
                    currentSamples, DateTimeOffset.UtcNow.AddMinutes(10));
                Check((string)expiredEvaluation["state"]! == "indeterminate" &&
                    (string)expiredEvaluation["reason"]! == "policy_window_expired" &&
                    (string)expiredEvaluation["operator"]! == "all",
                    "Expired policy window did not fail closed with the complete result envelope");
            }
            Check(WindowsUpdateAgent.IsCompleteSuccessfulSearch(2, 0) &&
                !WindowsUpdateAgent.IsCompleteSuccessfulSearch(2, 1) &&
                !WindowsUpdateAgent.IsCompleteSuccessfulSearch(3, 0) &&
                WindowsUpdateAgent.IsSuccessfulWuaOperation(2, "0x00000000") &&
                !WindowsUpdateAgent.IsSuccessfulWuaOperation(3, "0x00000000") &&
                !WindowsUpdateAgent.IsSuccessfulWuaOperation(2, "0x80244022"),
                "Partial or failed WUA search/operation was treated as complete");
            Check(WindowsUpdateAgent.SelectionMatches("b4821d3c-01a5-4b6d-a345-a245aaddffee", 4, "security",
                    "B4821D3C-01A5-4B6D-A345-A245AADDFFEE", 4, "security") &&
                !WindowsUpdateAgent.SelectionMatches("b4821d3c-01a5-4b6d-a345-a245aaddffee", 4, "security",
                    "B4821D3C-01A5-4B6D-A345-A245AADDFFEE", 4, "quality") &&
                !WindowsUpdateAgent.SelectionMatches("b4821d3c-01a5-4b6d-a345-a245aaddffee", 4, "security",
                    "B4821D3C-01A5-4B6D-A345-A245AADDFFEE", 5, "security"),
                "Authorized update category or revision was not immutable during final selection");
            Check(WindowsUpdateAgent.ClassifyItemResult(2, "0x00000000", "download_completed") == "download_completed" &&
                WindowsUpdateAgent.ClassifyItemResult(3, "0x00000000", "download_completed") == "result_unknown" &&
                WindowsUpdateAgent.ClassifyItemResult(4, "0x80244022", "download_completed") == "recoverable_failure" &&
                WindowsUpdateAgent.ClassifyItemResult(4, "0x8024FFFF", "download_completed") == "permanent_failure" &&
                WindowsUpdateAgent.ClassifyItemResult(1, "0x00000000", "download_completed") == "result_unknown",
                "Per-update ResultCode or exact transient HRESULT classification is unsafe");
            foreach (var invalid in new[] { Job("unknown"), Job(version: 2), Job(version: true), Job(version: "1"),
                Job(parameters: new { service_name = "EventLog;whoami" }), Job(parameters: new { service_name = "../secret" }),
                Job(parameters: new { service_name = "" }), Job(parameters: new { service_name = new string('x', 257) }),
                Job(parameters: new { service_name = "EventLog", command = "whoami" }), Job("flush_dns", new { script = "whoami" }) })
                Check(!policy.Prepare(config, invalid).ShouldExecute, "Invalid action accepted");
            var extra = Job(); extra.Payload["script"] = "whoami";
            Check(!policy.Prepare(config, extra).ShouldExecute, "Unknown envelope field accepted");
            var bounded = Job(); bounded.TimeoutSeconds = 999;
            Check(policy.Prepare(config, bounded).TimeoutSeconds == 15, "Action duration not capped");
            var explicitWindowsUpdateTimeout = Job("windows_update_install", new {
                preview_job_id = Guid.NewGuid().ToString(), selected_updates = new[] {
                    new { update_id = Guid.NewGuid().ToString(), revision = 1, category = "security" } },
                confirm_install = true, reboot_behavior = "report_only"
            });
            explicitWindowsUpdateTimeout.TimeoutSeconds = 14400;
            var defaultWindowsUpdateTimeout = Job("windows_update_install", explicitWindowsUpdateTimeout.Payload);
            defaultWindowsUpdateTimeout.TimeoutSeconds = 0;
            Check(JobExecutionPolicy.ResolveTimeoutSeconds(explicitWindowsUpdateTimeout) == 14400 &&
                JobExecutionPolicy.ResolveTimeoutSeconds(defaultWindowsUpdateTimeout) == 14400,
                "Windows Update timeout did not use the dedicated four-hour limit");
            var regularActionTimeout = Job("query_service"); regularActionTimeout.TimeoutSeconds = 999;
            Check(JobExecutionPolicy.ResolveTimeoutSeconds(regularActionTimeout) == 15,
                "Windows Update timeout leaked into other operational actions");

            var (printerConfig, printerJob) = PrinterFixture(root, "install");
            Check(JobExecutionPolicy.ResolveTimeoutSeconds(printerJob) == 120,
                "Printer operation did not use its bounded 120-second timeout");
            var printerRequest = OperationalActions.Validate(printerConfig, printerJob).PrinterOperation;
            Check(printerRequest is not null && printerRequest.Operation == "install"
                && printerRequest.RequestId.ToString("D") == printerJob.CorrelationId,
                "Typed printer profile operation envelope was not accepted");
            using (JsonDocument validSnapshot = JsonDocument.Parse(printerRequest!.ProfileSnapshotJson))
                PrinterProfileOperationAgent.ValidateSnapshot(validSnapshot.RootElement);
            var mismatchedCorrelation = PrinterFixture(root, "remove");
            mismatchedCorrelation.Job.CorrelationId = Guid.NewGuid().ToString("D");
            foreach (var (invalidConfig, invalidPrinterJob) in new[]
            {
                (printerConfig, Job("printer_profile_operation", new { operation = "install", command = "whoami" })),
                PrinterFixture(root, "install", scope: "user"),
                PrinterFixture(root, "install", corruptDigest: true),
                mismatchedCorrelation,
            })
            {
                bool rejected = false;
                try
                {
                    var invalidRequest = OperationalActions.Validate(invalidConfig, invalidPrinterJob).PrinterOperation;
                    using JsonDocument invalidSnapshot = JsonDocument.Parse(invalidRequest!.ProfileSnapshotJson);
                    PrinterProfileOperationAgent.ValidateSnapshot(invalidSnapshot.RootElement);
                }
                catch (InvalidOperationException) { rejected = true; }
                Check(rejected, "Invalid, user-scoped, digest-mismatched or unbound printer operation was accepted");
            }

            using var printerStarted = new ManualResetEventSlim();
            using var printerRelease = new ManualResetEventSlim();
            var printerFake = new PrinterOperationFake(printerStarted, printerRelease);
            var printerPolicy = new JobExecutionPolicy(new JobStore(printerConfig.JobsPath));
            var printerExecutor = new JobExecutor(new WindowsInventoryCollector(new JsonlLogger(printerConfig.LogPath), _ => throw new Exception()),
                new JsonlLogger(printerConfig.LogPath), printerPolicy,
                operationalActions: new OperationalActions(printerOperation: printerFake));
            using var printerCancellation = new CancellationTokenSource();
            Task<JobExecutionResult> printerLate = printerExecutor.ExecuteAsync(printerConfig, printerJob, printerCancellation.Token);
            Check(printerStarted.Wait(TimeSpan.FromSeconds(5)), "Printer operation did not enter the typed executor");
            printerCancellation.Cancel();
            try { Check(!printerLate.IsCompleted, "Printer job released its result ownership before the synchronous operation returned"); }
            finally { printerRelease.Set(); }
            Check((await printerLate).Status == "completed" && printerFake.Calls == 1,
                "Late printer operation result was discarded or executed more than once");

            Native native = new();
            JsonlLogger logger = new(config.LogPath);
            JobExecutor executor = new(new WindowsInventoryCollector(logger, _ => throw new Exception("No inventory")), logger, policy,
                operationalActions: new OperationalActions(native));
            var query = Job();
            var result = await executor.ExecuteAsync(config, query, CancellationToken.None);
            Check(result.Status == "completed" && native.Queries == 1, "Query not executed");
            string output = JsonSerializer.Serialize(result.Result);
            Check(output.Contains("Running") && output.Length < 1024 && !output.Contains("secret"), "Query output contract invalid");
            Check((await executor.ExecuteAsync(config, query, CancellationToken.None)).Status == "duplicate" && native.Queries == 1, "Duplicate reexecuted");
            Check(policy.Store.Load(query.Id)!.Status == "completed", "Final persistence missing");
            var denied = await executor.ExecuteAsync(config, Job("flush_dns"), CancellationToken.None);
            Check(denied.Status == "failed" && native.Flushes == 0 && denied.Stderr.Contains("action_admin_required"), "Admin protection missing");
            native.IsAdministrator = true;
            Check((await executor.ExecuteAsync(config, Job("flush_dns"), CancellationToken.None)).Status == "completed" && native.Flushes == 1, "Flush not dispatched");
            native.Throw = true;
            var failed = await executor.ExecuteAsync(config, Job(), CancellationToken.None);
            Check(failed.Status == "failed" && !JsonSerializer.Serialize(failed).Contains("secret"), "Native details leaked");
            native.Throw = false;

            AgentConfig updateConfig = new() { MachineId = Guid.NewGuid().ToString(), JobsPath = Path.Combine(root, "wu-jobs"),
                StatePath = Path.Combine(root, "wu-state.json"), PendingResultsPath = Path.Combine(root, "wu-results"),
                LogPath = Path.Combine(root, "wu-log.jsonl"), OperationalActionsEnabled = true,
                WindowsUpdateInstallEnabled = true };
            updateConfig.AllowedJobTypes.Add("operational_action");
            updateConfig.AllowedOperationalActions.Add("windows_update_install");
            var updateJob = Job("windows_update_install", new {
                preview_job_id = Guid.NewGuid().ToString(), selected_updates = new[] {
                    new { update_id = Guid.NewGuid().ToString(), revision = 2, category = "quality" } },
                confirm_install = true, reboot_behavior = "report_only"
            });
            updateJob.TimeoutSeconds = 14400;
            var updatePolicy = new JobExecutionPolicy(new JobStore(updateConfig.JobsPath));
            Check(updatePolicy.Prepare(updateConfig, updateJob).ShouldExecute,
                "Explicitly enabled Windows Update action was not accepted by its closed contract");
            var windowsUpdateFake = new WindowsUpdateFake();
            var updateExecutor = new JobExecutor(new WindowsInventoryCollector(new JsonlLogger(updateConfig.LogPath), _ => throw new Exception()),
                new JsonlLogger(updateConfig.LogPath), updatePolicy,
                operationalActions: new OperationalActions(windowsUpdate: windowsUpdateFake));
            Check((await updateExecutor.ExecuteAsync(updateConfig, updateJob, CancellationToken.None)).Status == "completed",
                "Manual Windows Update action did not reach the injected native executor");
            // Validation and policy-condition deferral are exercised without invoking Windows Update COM.
            string contextExpiry = DateTimeOffset.UtcNow.AddMinutes(10).ToString("O");
            var categoryPolicyJob = Job("windows_update_install", new {
                selection_mode = "categories", categories = new[] { "security" }, reboot_behavior = "report_only" });
            categoryPolicyJob.Payload["policy_context"] = JsonSerializer.Deserialize<Dictionary<string, object?>>(
                JsonSerializer.Serialize(new { occurrence_id = Guid.NewGuid().ToString(), revision = 1,
                    expires_at = contextExpiry, conditions = new { @operator = "all", rules = Array.Empty<object>() },
                    condition_handling = "wait" }))!;
            Check(updatePolicy.Prepare(updateConfig, categoryPolicyJob).ShouldExecute,
                "Policy Windows Update action did not pass local closed-context validation");
            Check((await updateExecutor.ExecuteAsync(updateConfig, categoryPolicyJob, CancellationToken.None)).Status == "completed",
                "Policy Windows Update action did not reach the injected executor");
            using var updateBlocked = new ManualResetEventSlim();
            windowsUpdateFake.Blocked = updateBlocked;
            var slowUpdateJob = Job("windows_update_install", new {
                preview_job_id = Guid.NewGuid().ToString(), selected_updates = new[] {
                    new { update_id = Guid.NewGuid().ToString(), revision = 1, category = "security" } },
                confirm_install = true, reboot_behavior = "report_only"
            });
            slowUpdateJob.TimeoutSeconds = 5;
            Task<JobExecutionResult> lateUpdate = updateExecutor.ExecuteAsync(updateConfig, slowUpdateJob, CancellationToken.None);
            try
            {
                await Task.Delay(5300);
                Check(!lateUpdate.IsCompleted, "Synchronous Windows Update ownership was released at the timeout signal");
            }
            finally { updateBlocked.Set(); }
            JobExecutionResult lateUpdateResult = await lateUpdate;
            Check(lateUpdateResult.Status == "completed" && updatePolicy.Store.Load(slowUpdateJob.Id)?.Status == "completed",
                "Completed synchronous Windows Update result was discarded after the timeout signal");
            windowsUpdateFake.Blocked = null;
            using var blocked = new ManualResetEventSlim();
            native.Blocked = blocked;
            Task<JobExecutionResult> timeout = executor.ExecuteAsync(config, Job(), CancellationToken.None);
            try
            {
                await Task.Delay(5300);
                Check(!timeout.IsCompleted, "Ownership released while native operation was still active");
            }
            finally { blocked.Set(); }
            Check((await timeout).Status == "timed_out", "Timeout not persisted");
            native.Blocked = null;
            Check(JobExecutionCoordinator.GetCategory("operational_action") == JobCategories.Exclusive &&
                JobExecutionCoordinator.IsCritical("operational_action"), "Operational ownership/result retention weakened");
            var interrupted = Job("flush_dns");
            policy.Prepare(config, interrupted);
            policy.MarkRunning(interrupted);
            var recoveredPolicy = new JobExecutionPolicy(new JobStore(config.JobsPath));
            var pending = new PendingResultQueue(config.PendingResultsPath);
            await new JobExecutionCoordinator(recoveredPolicy, logger).RecoverInterruptedJobsAsync(config, pending,
                CancellationToken.None, Path.Combine(root, "no-update.json"));
            Check(recoveredPolicy.Store.Load(interrupted.Id)!.IsFinal && pending.LoadAll().Any(x => x.JobId == interrupted.Id),
                "Interrupted action was not recovered into durable results");
            Check(!recoveredPolicy.Prepare(config, interrupted).ShouldExecute && native.Flushes == 1,
                "Interrupted mutation could be automatically repeated");
            // Existing jobs retain their policy and execution contract.
            Check(policy.Prepare(config, new() { Id = Guid.NewGuid().ToString(), Type = "ping", Payload = new() { ["target"] = "127.0.0.1" } }).ShouldExecute, "Legacy ping rejected");
            Console.WriteLine("PASS operational actions: catalog/version/schema/authorization/admin, fixed output, duplicate persistence, native error redaction, 15s cap, timeout ownership, restart recovery, critical results, legacy policy.");
        }
        finally { Directory.Delete(root, true); }
    }

    private sealed class Native : IOperationalActionNative
    {
        public bool IsAdministrator { get; set; }
        public int Queries, Flushes;
        public bool Throw;
        public ManualResetEventSlim? Blocked;
        public void FlushDns() { Flushes++; }
        public string QueryService(string name)
        {
            Queries++; Blocked?.Wait();
            if (Throw) throw new Exception("secret native path and account");
            return "Running";
        }
    }

    private static AgentConfig RestartConfig() => new() { MachineId = "synthetic-restart-machine" };

    private static object RunRestart(IWindowsRestartNative native, AgentJobRequest job)
    {
        string root = Path.Combine(Path.GetTempPath(), "nightowl-restart-agent-" + Guid.NewGuid().ToString("N"));
        string journal = Path.Combine(root, "restart.json");
        try { return new WindowsRestartAgent(native, journal).Execute(RestartConfig(), job, CancellationToken.None); }
        finally { if (Directory.Exists(root)) Directory.Delete(root, recursive: true); }
    }

    private static AgentJobRequest RestartJob(string mode, string phase, bool maintenanceAuthorized = false)
    {
        string intent = Guid.NewGuid().ToString("D");
        int sequence = phase == "execute" ? 2 : 1;
        string expiresAt = DateTimeOffset.UtcNow.AddDays(1).ToString("O");
        return new AgentJobRequest
        {
            Id = Guid.NewGuid().ToString("D"), Type = "operational_action", TimeoutSeconds = 120,
            CorrelationId = $"restart:{intent}:{sequence}",
            Payload = new()
            {
                ["action_id"] = "windows_restart", ["action_version"] = 1,
                ["parameters"] = new { mode, reason = "Synthetic restart contract", maintenance_authorized = maintenanceAuthorized,
                    notice_minutes = 15, defer_minutes = 30, max_deferrals = 3, window_start = "19:00",
                    window_end = "23:00", timezone = "America/Sao_Paulo", confirm_restart = true },
                ["restart_context"] = new { intent_id = intent, phase, sequence,
                    machine_id = "synthetic-restart-machine", mode, actor = "synthetic-operator",
                    session_snapshot = Array.Empty<object>(), expires_at = expiresAt }
            }
        };
    }

    private sealed class RestartNativeFake(string sessionState, string rebootState) : IWindowsRestartNative
    {
        public int RestartCalls { get; private set; }
        public string NotificationDelivery { get; init; } = "delivered";
        public string NotificationDecision { get; init; } = "no_response";
        public Dictionary<string, object?> ReadRebootEvidence(string machineId) => new()
        {
            ["state"] = rebootState, ["machine_id"] = machineId,
            ["sources"] = Array.Empty<object>(), ["last_boot_time"] = DateTimeOffset.UtcNow.AddHours(-1),
            ["uptime_seconds"] = 3600
        };
        public Dictionary<string, object?> ReadSessions() => new()
        {
            ["state"] = "known", ["logged_on_count"] = sessionState == "none" ? 0 : 1,
            ["sessions"] = sessionState == "none" ? new List<Dictionary<string, object?>>() : new List<Dictionary<string, object?>>
                { new() { ["session_id"] = 4, ["state"] = "active", ["user_sid"] = "S-1-5-21-100" } }
        };
        public Dictionary<string, object?> Notify(string mode, int timeoutSeconds, string message) => new()
        {
            ["delivery"] = NotificationDelivery, ["decision"] = NotificationDecision,
            ["sessions"] = new[] { new Dictionary<string, object?> { ["session_id"] = 4, ["state"] = "active",
                ["delivery"] = NotificationDelivery, ["decision"] = NotificationDecision } },
            ["session_snapshot"] = new[] { new Dictionary<string, object?> { ["session_id"] = 4,
                ["state"] = "active", ["user_sid"] = "S-1-5-21-100" } }
        };
        public (bool Success, int ErrorCode) RequestRestart(string message, int graceMinutes)
        { RestartCalls++; return (true, 0); }
    }

    private sealed class WindowsUpdateFake : IWindowsUpdateAction
    {
        public ManualResetEventSlim? Blocked { get; set; }
        public object Install(AgentConfig config, AgentJobRequest job, CancellationToken ct)
        {
            Blocked?.Wait();
            return new { machine_id = config.MachineId, output = new { test_executor = true } };
        }
    }

    private sealed class PrinterOperationFake(ManualResetEventSlim started, ManualResetEventSlim release) : IPrinterProfileOperationAction
    {
        public int Calls { get; private set; }
        public object Execute(AgentConfig config, AgentJobRequest job, PrinterProfileOperationRequest request, CancellationToken ct)
        {
            Calls++;
            started.Set();
            release.Wait();
            var observation = new { observation = "absent", context = "service", session_effectiveness = "unavailable",
                queue = (object?)null, port = (object?)null };
            return new { schema_version = 2, action_id = "printer_profile_operation", action_version = 2,
                success = true, machine_id = config.MachineId, profile_id = Guid.NewGuid().ToString(), revision = 1,
                configuration_sha256 = new string('a', 64), operation = request.Operation, state = "pending_install",
                queue_name = @"\\print01.example.test\Finance", changed = true,
                requires_logon = true, error_code = "", evidence = new { before = observation, after = observation } };
        }
    }

    private static (AgentConfig Config, AgentJobRequest Job) PrinterFixture(string root, string operation,
        string scope = "machine", bool corruptDigest = false)
    {
        string machineId = Guid.NewGuid().ToString("D");
        string requestId = Guid.NewGuid().ToString("D");
        string profileId = Guid.NewGuid().ToString("D");
        string configuration = JsonSerializer.Serialize(new
        {
            schema_version = 2,
            connection = new { type = "shared_unc", scope, path = @"\\print01.example.test\Finance" },
            driver = new { strategy = "server_managed", name = "", architecture = "", architecture_compatibility = "managed_by_print_server",
                reference_format = "", reference_name = "", reference_status = "not_applicable", package = (object?)null }
        });
        using JsonDocument configDoc = JsonDocument.Parse(configuration);
        string digest = PrinterProfileOperationAgent.ComputeConfigurationDigest(configDoc.RootElement);
        string snapshot = JsonSerializer.Serialize(new
        {
            profile_id = profileId, revision = 1,
            configuration_sha256 = corruptDigest ? new string('0', 64) : digest,
            configuration = configDoc.RootElement.Clone()
        });
        AgentConfig config = new()
        {
            MachineId = machineId, JobsPath = Path.Combine(root, "printer-jobs-" + requestId),
            StatePath = Path.Combine(root, "printer-state-" + requestId),
            PendingResultsPath = Path.Combine(root, "printer-results-" + requestId),
            LogPath = Path.Combine(root, "printer-log-" + requestId), OperationalActionsEnabled = true
        };
        config.AllowedJobTypes.Add("operational_action");
        config.AllowedOperationalActions.Add("printer_profile_operation");
        AgentJobRequest job = Job("printer_profile_operation", new
        {
            operation, request_id = requestId, confirmed_endpoint_id = Guid.NewGuid().ToString("D"),
            endpoint_machine_id = machineId, operator_snapshot = "synthetic-operator", profile_snapshot_json = snapshot
        }, version: 2);
        job.CorrelationId = requestId;
        job.TimeoutSeconds = 120;
        return (config, job);
    }
}
