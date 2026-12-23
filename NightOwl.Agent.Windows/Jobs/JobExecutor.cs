using System.Diagnostics;
using System.Net.NetworkInformation;
using System.Text;
using System.Text.Json;
using NightOwl.Agent.Windows.Collectors;
using NightOwl.Agent.Windows.Models;
using NightOwl.Agent.Windows.Services;
using NightOwl.Agent.Shared;

namespace NightOwl.Agent.Windows.Jobs;

public sealed class JobExecutor
{
    private readonly WindowsInventoryCollector _collector;
    private readonly JsonlLogger _logger;
    private readonly JobExecutionPolicy _policy;
    private readonly TelemetryConfigurationService? _telemetryConfiguration;
    private readonly OperationalActions _operationalActions;
    private readonly AgentApiClient? _api;

    public JobExecutor(WindowsInventoryCollector collector, JsonlLogger logger, JobExecutionPolicy policy,
        TelemetryConfigurationService? telemetryConfiguration = null, OperationalActions? operationalActions = null,
        AgentApiClient? api = null)
    {
        _collector = collector;
        _logger = logger;
        _policy = policy;
        _telemetryConfiguration = telemetryConfiguration;
        _operationalActions = operationalActions ?? new OperationalActions();
        _api = api;
    }

    public async Task<JobExecutionResult> ExecuteAsync(AgentConfig config, AgentJobRequest job, CancellationToken ct)
    {
        DateTimeOffset started = DateTimeOffset.UtcNow;
        Stopwatch stopwatch = Stopwatch.StartNew();
        JobDecision decision;
        try
        {
            decision = _policy.Prepare(config, job);
        }
        catch (Exception ex)
        {
            await _logger.LogAsync("job.state.invalid", ex.Message, new { job.Id, job.Type, error_code = JobErrorCodes.JobStateInvalid }, ct, "error");
            return BuildFailure(config, job, started, stopwatch, JobFinalStatuses.Failed, JobErrorCodes.JobStateInvalid, ex.Message, ex.ToString());
        }

        if (!decision.ShouldExecute)
        {
            JobExecutionResult final = decision.FinalResult!;
            _policy.MarkFinal(config, job, final, ExtractErrorCode(final));
            await _logger.LogAsync("job.rejected", "Job rejected before execution.", BuildJobLog(job, final.Status, ExtractErrorCode(final), final.DurationSeconds, decision.TimeoutSeconds), ct, "warning");
            return final;
        }

        try
        {
            _policy.MarkRunning(job);
        }
        catch (Exception ex)
        {
            stopwatch.Stop();
            await _logger.LogAsync("job.state.invalid", ex.Message, new { job.Id, job.Type, error_code = JobErrorCodes.JobStateInvalid }, ct, "error");
            return BuildFailure(config, job, started, stopwatch, JobFinalStatuses.Failed, JobErrorCodes.JobStateInvalid, ex.Message, ex.ToString());
        }

        await _logger.LogAsync("job.started", "Job started.", BuildJobLog(job, "running", "", 0, decision.TimeoutSeconds), ct);

        using CancellationTokenSource timeoutCts = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeoutCts.CancelAfter(TimeSpan.FromSeconds(decision.TimeoutSeconds));
        CancellationToken jobToken = timeoutCts.Token;

        try
        {
            using IDisposable? mutationLease = await RestartOperationGuard.EnterJobAsync(config, job, jobToken);
            if (job.Type == "sync_software_publisher_policy")
            {
                SoftwarePublisherPolicyStore.Apply(config, job);
                stopwatch.Stop();
                JobExecutionResult synced = new()
                {
                    JobId = job.Id, Status = "completed", StartedAt = started, FinishedAt = DateTimeOffset.UtcNow,
                    DurationSeconds = Math.Round(stopwatch.Elapsed.TotalSeconds, 3), ExitCode = 0,
                    Stdout = "policy_applied", Stderr = "",
                    Result = new { type = job.Type, schema_version = 1, status = "applied",
                        sequence = GetPayloadInt(job, "sequence", 0),
                        policy_sha256 = GetPayloadString(job, "policy_sha256", ""), machine_id = config.MachineId }
                };
                synced = LimitResult(config, job, synced);
                _policy.MarkFinal(config, job, synced);
                await _logger.LogAsync("software.publisher_policy.applied", "Publisher trust policy applied.",
                    BuildJobLog(job, synced.Status, "", synced.DurationSeconds, decision.TimeoutSeconds), ct);
                return synced;
            }
            if (job.Type == "install_software" && GetPayloadInt(job, "schema_version", 1) == 2)
            {
                SoftwareInstallation installation = new();
                JobExecutionResult operationResult = _api is null
                    ? new JobExecutionResult { JobId = job.Id, Status = "failed", StartedAt = started,
                        FinishedAt = DateTimeOffset.UtcNow, ExitCode = 1, Stdout = "", Stderr = "", ErrorMessage = "",
                        Result = new { type = "install_software", error_code = "SOFTWARE_TRANSPORT_UNAVAILABLE", machine_id = config.MachineId } }
                    : await installation.ExecuteV2Async(config, job, _api, started, jobToken, ct);
                stopwatch.Stop();
                operationResult = LimitResult(config, job, operationResult);
                _policy.MarkFinal(config, job, operationResult, ExtractErrorCode(operationResult));
                await _logger.LogAsync(operationResult.Status == "completed" ? "job.completed" : "job.failed",
                    "Typed MSI operation finished.", BuildJobLog(job, operationResult.Status, ExtractErrorCode(operationResult),
                        operationResult.DurationSeconds, decision.TimeoutSeconds), ct,
                    operationResult.Status == "completed" ? "info" : "warning");
                return operationResult;
            }
            if (job.Type == "configure_telemetry")
            {
                if (_telemetryConfiguration is null) throw new InvalidOperationException("Telemetry configuration unavailable.");
                JobExecutionResult configured = await _telemetryConfiguration.ConfigureAsync(config, job, jobToken);
                _policy.MarkFinal(config, job, configured, ExtractErrorCode(configured));
                return configured;
            }
            if (job.Type == "update_agent")
            {
                JobExecutionResult updateResult = await StartUpdateAgentAsync(config, job, started, stopwatch, jobToken);
                _policy.MarkFinal(config, job, updateResult);
                return updateResult;
            }
            if (job.Type == "restart_agent")
            {
                JobExecutionResult restartResult = await StartRestartAgentAsync(config, job, started, stopwatch, jobToken);
                _policy.MarkFinal(config, job, restartResult);
                return restartResult;
            }
            if (job.Type == "update_trusted_release_keys")
            {
                JobExecutionResult trustResult = await UpdateTrustedReleaseKeysAsync(config, job, started, stopwatch, jobToken);
                _policy.MarkFinal(config, job, trustResult, ExtractErrorCode(trustResult));
                return trustResult;
            }
            if (job.Type == "repair_agent")
            {
                JobExecutionResult repairResult = await StartRepairAgentAsync(config, job, started, stopwatch, jobToken);
                _policy.MarkFinal(config, job, repairResult, ExtractErrorCode(repairResult));
                return repairResult;
            }
            if (job.Type == "uninstall_agent")
            {
                JobExecutionResult uninstallResult = await StartUninstallAgentAsync(config, job, started, stopwatch, jobToken);
                _policy.MarkFinal(config, job, uninstallResult, ExtractErrorCode(uninstallResult));
                return uninstallResult;
            }

            ApprovedScriptExecution? script = null;
            if (job.Type == "operational_action" && OperationalActions.Validate(config, job).Id == "run_approved_script")
                script = await ApprovedScripts.ExecuteAsync(config, job, jobToken);
            bool windowsUpdateInstall = job.Type == "operational_action"
                && GetPayloadString(job, "action_id", "") == "windows_update_install";
            bool printerProfileOperation = job.Type == "operational_action"
                && GetPayloadString(job, "action_id", "") == "printer_profile_operation";
            bool diskCleanupMutation = false;
            if (job.Type == "operational_action" && GetPayloadString(job, "action_id", "") == "disk_cleanup"
                && job.Payload.TryGetValue("parameters", out object? cleanupParameters) && cleanupParameters is not null)
            {
                JsonElement cleanup = JsonSerializer.SerializeToElement(cleanupParameters);
                diskCleanupMutation = cleanup.TryGetProperty("mode", out JsonElement cleanupMode)
                    && cleanupMode.ValueKind == JsonValueKind.String
                    && cleanupMode.GetString() is "execute" or "policy";
            }
            bool gpUpdate = job.Type == "operational_action"
                && GetPayloadString(job, "action_id", "") == "gpupdate";
            bool preserveMutationResultAfterCancellation = windowsUpdateInstall || printerProfileOperation || diskCleanupMutation || gpUpdate;
            object result = script?.Output ?? (job.Type switch
            {
                "operational_action" => await RunCollectionAsync("operational_action", () => _operationalActions.Execute(config, job, jobToken),
                    jobToken, preserveResultAfterCancellation: preserveMutationResultAfterCancellation),
                "force_inventory" => await RunCollectionAsync("inventory", () => _collector.BuildCollectPayload(config), jobToken),
                "collect_disks" => new { disks = await RunCollectionAsync("disks", _collector.GetDisks, jobToken), collected_at = DateTimeOffset.UtcNow },
                "collect_software" => new { installed_software = await RunCollectionAsync("software", _collector.GetSoftware, jobToken), collected_at = DateTimeOffset.UtcNow },
                "collect_security" => await RunCollectionAsync("security", _collector.GetSecurity, jobToken),
                "windows_update_scan" => await RunCollectionAsync("patches", () => _collector.GetPatchStatus(config.MachineId), jobToken),
                "collect_logs" => CollectLogs(config, job),
                "ping" => await RunPingAsync(config, job, jobToken),
                "collect_services" => await RunCollectionAsync("services", () =>
                    GetPayloadInt(job, "schema_version", 1) == 3
                        ? WindowsServicesCollector.CollectPagedV3(
                            GetPayloadString(job, "after_name", ""),
                            GetPayloadString(job, "expected_snapshot_id", ""),
                            GetPayloadInt(job, "page_size", 0),
                            GetPayloadInt(job, "max_page_bytes", 0),
                            GetPayloadInt(job, "page_index", 0),
                            GetPayloadInt(job, "rows_collected", 0),
                            GetPayloadInt(job, "expected_total_services", 0),
                            GetPayloadString(job, "expected_collected_at", ""))
                        : GetPayloadInt(job, "schema_version", 1) == 2
                        ? WindowsServicesCollector.CollectPaged(
                            GetPayloadString(job, "after_name", ""),
                            GetPayloadString(job, "expected_snapshot_id", ""),
                            GetPayloadInt(job, "page_size", 0))
                        : WindowsServicesCollector.Collect(
                            job.Payload.TryGetValue("names",out object? names) ? JsonSerializer.Deserialize<string[]>(JsonSerializer.Serialize(names))! : Array.Empty<string>(),
                            GetPayloadInt(job,"limit",50),GetPayloadBool(job,"include_details",false)), jobToken),
                "collect_printers" => await RunCollectionAsync("printers", () => WindowsPrinterInventoryCollector.Collect(config.MachineId), jobToken),
                "install_software" => await new SoftwareInstallation().InstallAsync(config,GetPayloadString(job,"package_id",""),jobToken),
                _ => throw new NotSupportedException("unsupported_job_type")
            });

            stopwatch.Stop();
            JobExecutionResult completed = new()
            {
                JobId = job.Id,
                Status = "completed",
                StartedAt = started,
                FinishedAt = DateTimeOffset.UtcNow,
                DurationSeconds = Math.Round(stopwatch.Elapsed.TotalSeconds, 3),
                ExitCode = 0,
                Stdout = script?.Stdout ?? "ok",
                Stderr = script?.Stderr ?? "",
                Result = result
            };
            completed = LimitResult(config, job, completed);
            _policy.MarkFinal(config, job, completed);
            await _logger.LogAsync("job.completed", "Job completed.", BuildJobLog(job, completed.Status, "", completed.DurationSeconds, decision.TimeoutSeconds),
                preserveMutationResultAfterCancellation && jobToken.IsCancellationRequested ? CancellationToken.None : ct);
            return completed;
        }
        catch (Exception) when (job.Type == "configure_telemetry")
        {
            // The journal owns recovery if persistence/readiness or rollback was interrupted.
            var unconfirmed = new JobExecutionResult
            {
                JobId = job.Id, Status = _telemetryConfiguration?.RecoveryPending == true ? "running" : "failed", StartedAt = started,
                FinishedAt = DateTimeOffset.UtcNow, ExitCode = 1,
                Result = new { type = "configure_telemetry", error_code = "TELEMETRY_APPLY_UNCONFIRMED",
                    confirmed = false, machine_id = config.MachineId }
            };
            if (unconfirmed.Status == "failed") _policy.MarkFinal(config, job, unconfirmed, "TELEMETRY_APPLY_UNCONFIRMED");
            return unconfirmed;
        }
        catch (OperationCanceledException ex) when (!ct.IsCancellationRequested)
        {
            stopwatch.Stop();
            JobExecutionResult timedOut = BuildFailure(config, job, started, stopwatch, JobFinalStatuses.TimedOut, JobErrorCodes.JobTimeout, "Job timed out.", job.Type == "operational_action" ? "action_timeout" : ex.ToString());
            _policy.MarkFinal(config, job, timedOut, JobErrorCodes.JobTimeout);
            await _logger.LogAsync("job.timed_out", "Job timed out.", BuildJobLog(job, timedOut.Status, JobErrorCodes.JobTimeout, timedOut.DurationSeconds, decision.TimeoutSeconds), CancellationToken.None, "error");
            return timedOut;
        }
        catch (ScriptExecutionFailure ex)
        {
            stopwatch.Stop();
            JobExecutionResult failed = BuildFailure(config, job, started, stopwatch, JobFinalStatuses.Failed,
                ex.Message, "Approved script failed.", ex.Message);
            failed.ExitCode = ex.ExitCode;
            _policy.MarkFinal(config, job, failed, ex.Message);
            await _logger.LogAsync("job.failed", "Approved script failed.",
                BuildJobLog(job, failed.Status, ex.Message, failed.DurationSeconds, decision.TimeoutSeconds), CancellationToken.None, "error");
            return failed;
        }
        catch (PrinterOperationFailure ex)
        {
            stopwatch.Stop();
            JobExecutionResult failed = BuildFailure(config, job, started, stopwatch, JobFinalStatuses.Failed,
                ex.ErrorCode, ex.ErrorCode, ex.ErrorCode);
            _policy.MarkFinal(config, job, failed, ex.ErrorCode);
            await _logger.LogAsync("printer.operation.failed", ex.ErrorCode,
                BuildJobLog(job, failed.Status, ex.ErrorCode, failed.DurationSeconds, decision.TimeoutSeconds),
                CancellationToken.None, "warning");
            return failed;
        }
        catch (AdministrativeNativeFailure ex)
        {
            stopwatch.Stop();
            const string errorCode = "admin_native_outcome_unconfirmed";
            JobExecutionResult failed = BuildFailure(config, job, started, stopwatch, JobFinalStatuses.Failed,
                JobErrorCodes.JobExecutionFailed, errorCode, errorCode);
            failed.Result = new
            {
                type = job.Type,
                error_code = errorCode,
                error_message = errorCode,
                agent_version = config.AgentVersion,
                machine_id = config.MachineId,
                native_diagnostic = new
                {
                    stage = ex.Stage,
                    code = ex.FailureCode,
                    native_error_code = ex.NativeErrorCode
                }
            };
            _policy.MarkFinal(config, job, failed, JobErrorCodes.JobExecutionFailed);
            await _logger.LogAsync("job.failed", "Administrative native action outcome was unconfirmed.",
                new { job_id = job.Id, diagnostic_stage = ex.Stage, diagnostic_code = ex.FailureCode,
                    native_error_code = ex.NativeErrorCode }, CancellationToken.None, "warning");
            return failed;
        }
        catch (Exception ex)
        {
            stopwatch.Stop();
            JobExecutionResult failed = BuildFailure(config, job, started, stopwatch, JobFinalStatuses.Failed, JobErrorCodes.JobExecutionFailed, ex.Message, job.Type == "operational_action" ? ex.Message : ex.ToString());
            _policy.MarkFinal(config, job, failed, JobErrorCodes.JobExecutionFailed);
            await _logger.LogAsync("job.failed", ex.Message, BuildJobLog(job, failed.Status, JobErrorCodes.JobExecutionFailed, failed.DurationSeconds, decision.TimeoutSeconds), ct, "error");
            return failed;
        }
    }

    private static object CollectLogs(AgentConfig config, AgentJobRequest job)
    {
        string source = GetPayloadString(job, "source", "agent");
        string logPath = source.ToLowerInvariant() switch
        {
            "updater" => NightOwlPaths.Current.UpdaterLogPath,
            "tray" => NightOwlPaths.Current.TrayLogPath,
            _ => config.LogPath
        };
        int maxLines = GetPayloadInt(job, "max_lines", GetPayloadInt(job, "lines", 200));
        int maxBytes = GetPayloadInt(job, "max_bytes", 64 * 1024);
        maxLines = Math.Clamp(maxLines, 1, 1000);
        maxBytes = Math.Clamp(maxBytes, 1024, JobExecutionPolicy.MaxOutputBytes);

        if (!File.Exists(logPath))
        {
            return new { source, lines = Array.Empty<string>(), log_path = Path.GetFileName(logPath), output_truncated = false };
        }

        string[] lines = File.ReadLines(logPath).TakeLast(maxLines).Select(Sanitize).ToArray();
        bool truncated = false;
        while (System.Text.Encoding.UTF8.GetByteCount(JsonSerializer.Serialize(lines)) > maxBytes && lines.Length > 0)
        {
            truncated = true;
            lines = lines.Skip(Math.Max(1, lines.Length / 10)).ToArray();
        }
        return new { source, lines, log_path = Path.GetFileName(logPath), output_truncated = truncated };
    }

    private async Task<T> RunCollectionAsync<T>(string section, Func<T> collect, CancellationToken ct,
        bool preserveResultAfterCancellation = false)
    {
        await _logger.LogAsync($"collection.{section}.started", $"{section} collection started by job.", null, ct);
        Task<T>? task = null;
        try
        {
            task = Task.Run(() => { using var scope=WindowsInventoryCollector.WithJobCancellation(ct); return collect(); }, ct);
            T result = await task.WaitAsync(ct);
            await _logger.LogAsync($"collection.{section}.completed", $"{section} collection completed by job.", null,
                preserveResultAfterCancellation && ct.IsCancellationRequested ? CancellationToken.None : ct);
            return result;
        }
        catch (OperationCanceledException) when (task is not null && !task.IsCompleted)
        {
            await _logger.LogAsync($"collection.{section}.cancel_pending", $"{section} collection did not respond immediately to cancellation.", null, CancellationToken.None, "warning");
            // Cancellation is not proof that a synchronous collector has stopped.
            // Keep ownership until its real completion; independent dispatch stays alive.
            if (preserveResultAfterCancellation)
            {
                T lateResult = await task;
                await _logger.LogAsync($"collection.{section}.completed_after_timeout",
                    $"{section} synchronous operation completed after its timeout signal.", null,
                    CancellationToken.None, "warning");
                return lateResult;
            }
            try { await task; } catch (Exception) { }
            throw;
        }
        catch (OperationCanceledException) when (preserveResultAfterCancellation && task?.IsCompletedSuccessfully == true)
        {
            T lateResult = await task;
            await _logger.LogAsync($"collection.{section}.completed_after_timeout",
                $"{section} completed with a preserved mutation result at the cancellation boundary.", null,
                CancellationToken.None, "warning");
            return lateResult;
        }
        catch (Exception ex)
        {
            await _logger.LogAsync($"collection.{section}.failed", ex.Message, new { exception = ex.ToString() }, ct, "error");
            throw;
        }
    }

    private static async Task<object> RunPingAsync(AgentConfig config, AgentJobRequest job, CancellationToken ct)
    {
        string target = job.Payload.TryGetValue("target", out object? value)
            ? value?.ToString() ?? string.Empty
            : string.Empty;
        if (string.IsNullOrWhiteSpace(target))
        {
            target = string.IsNullOrWhiteSpace(config.MachineId) ? "127.0.0.1" : config.MachineId;
        }

        int timeoutSeconds = job.TimeoutSeconds <= 0 ? 30 : job.TimeoutSeconds;
        int timeoutMs = Math.Clamp(timeoutSeconds * 1000, 1000, 30000);

        using Ping ping = new();
        List<object> replies = new();
        PingReply? lastReply = null;
        bool success = true;
        int count = GetPayloadInt(job, "count", 1);
        for (int index = 0; index < count; index++)
        {
            ct.ThrowIfCancellationRequested();
            PingReply item = await ping.SendPingAsync(target, TimeSpan.FromMilliseconds(timeoutMs), cancellationToken:ct);
            lastReply = item;
            success &= item.Status == IPStatus.Success;
            replies.Add(new { status=item.Status.ToString(), roundtrip_time_ms=item.Status == IPStatus.Success ? item.RoundtripTime : (long?)null });
        }
        return new
        {
            target,
            count,
            replies,
            status = lastReply?.Status.ToString(),
            roundtrip_time_ms = lastReply?.Status == IPStatus.Success ? lastReply.RoundtripTime : (long?)null,
            address = lastReply?.Address?.ToString() ?? "",
            success
        };
    }

    private async Task<JobExecutionResult> StartRestartAgentAsync(AgentConfig config, AgentJobRequest job, DateTimeOffset started, Stopwatch stopwatch, CancellationToken ct)
    {
        await _logger.LogAsync("job.restart_agent.received", "Restart agent job received.", new { job.Id }, ct);
        WritePendingJobResult(
            config,
            new JobExecutionResult
            {
                JobId = job.Id,
                Status = "running",
                StartedAt = started,
                FinishedAt = DateTimeOffset.UtcNow,
                DurationSeconds = 0,
                ExitCode = 0,
                Stdout = "restart requested",
                Result = new
                {
                    type = "restart_agent",
                    restart_status = "requested",
                    message = $"{NightOwlPaths.ServiceName} restart requested successfully.",
                    confirmed = false
                }
            });

        string script = $"Start-Sleep -Seconds 2; Restart-Service -Name '{NightOwlPaths.ServiceName}' -Force";
        using Process process = new()
        {
            StartInfo = new ProcessStartInfo
            {
                FileName = "powershell.exe",
                Arguments = "-NoProfile -ExecutionPolicy Bypass -Command " + QuotePowerShell(script),
                WorkingDirectory = config.InstallPath,
                UseShellExecute = true,
                CreateNoWindow = true,
                WindowStyle = ProcessWindowStyle.Hidden
            }
        };
        process.Start();
        stopwatch.Stop();

        await _logger.LogAsync("job.restart_agent.started", "Restart helper process started.", new { job.Id, process_id = process.Id }, ct);
        return new JobExecutionResult
        {
            JobId = job.Id,
            Status = "running",
            StartedAt = started,
            FinishedAt = DateTimeOffset.MinValue,
            DurationSeconds = Math.Round(stopwatch.Elapsed.TotalSeconds, 3),
            ExitCode = 0,
            Stdout = "restart helper started",
            Result = new
            {
                type = "restart_agent",
                restart_status = "helper_started",
                message = "Restart helper started. Final result will be sent after service restart."
            }
        };
    }

    private async Task<JobExecutionResult> UpdateTrustedReleaseKeysAsync(AgentConfig config, AgentJobRequest job, DateTimeOffset started, Stopwatch stopwatch, CancellationToken ct)
    {
        string metadataUrl = GetPayloadString(job, "metadata_url", "");
        string bundleUrl = GetPayloadString(job, "bundle_url", "");
        string signatureUrl = GetPayloadString(job, "signature_url", "");
        string expectedRootKeyId = GetPayloadString(job, "expected_root_key_id", "");
        string expectedSha256 = GetPayloadString(job, "expected_sha256", "");
        long expectedBundleVersion = GetPayloadLong(job, "expected_bundle_version", 0);

        await _logger.LogAsync("trust.sync.start", "Trusted release keys sync started.", new
        {
            job_id = job.Id,
            metadata_url = SanitizeUrl(metadataUrl),
            bundle_url = SanitizeUrl(bundleUrl),
            signature_url = SanitizeUrl(signatureUrl),
            expected_root_key_id = expectedRootKeyId,
            expected_bundle_version = expectedBundleVersion > 0 ? (long?)expectedBundleVersion : null
        }, ct);

        ReleaseTrustStore store = new(NightOwlPaths.Current);
        IReadOnlyList<ReleaseTrustRootKey> roots = ReleaseTrustAnchors.Load(NightOwlPaths.Current);
        if (roots.Count == 0)
        {
            stopwatch.Stop();
            await _logger.LogAsync("trust.sync.failed", "No release trust roots are installed.", new
            {
                job_id = job.Id,
                error_code = ReleaseTrustErrorCodes.TrustRootUnknown
            }, ct, "error");
            return BuildFailure(config, job, started, stopwatch, JobFinalStatuses.Failed, ReleaseTrustErrorCodes.TrustRootUnknown, "No release trust roots are installed.", "");
        }

        using HttpClient http = new() { Timeout = TimeSpan.FromSeconds(Math.Clamp(job.TimeoutSeconds <= 0 ? 180 : job.TimeoutSeconds, 30, 300)) };
        ReleaseTrustBundleUpdater updater = new(http, store, roots);
        ReleaseTrustSyncResult syncResult = await updater.SyncAsync(new ReleaseTrustSyncRequest
        {
            MetadataUrl = metadataUrl,
            BundleUrl = bundleUrl,
            SignatureUrl = signatureUrl,
            ExpectedRootKeyId = expectedRootKeyId,
            ExpectedBundleVersion = expectedBundleVersion > 0 ? expectedBundleVersion : null,
            ExpectedSha256 = expectedSha256,
            JobId = job.Id
        }, ct);

        stopwatch.Stop();
        if (!syncResult.Status.Equals("completed", StringComparison.OrdinalIgnoreCase))
        {
            await _logger.LogAsync("trust.sync.failed", "Trusted release keys sync failed.", new
            {
                job_id = job.Id,
                error_code = syncResult.ErrorCode,
                error = syncResult.ErrorMessage
            }, ct, "error");
            return BuildFailure(config, job, started, stopwatch, JobFinalStatuses.Failed, syncResult.ErrorCode, syncResult.ErrorMessage, syncResult.ErrorMessage);
        }

        string updateStatus = string.IsNullOrWhiteSpace(syncResult.UpdateStatus) ? "updated" : syncResult.UpdateStatus;
        string eventType = updateStatus.Equals("no_update", StringComparison.OrdinalIgnoreCase)
            ? "trust.sync.no_update"
            : "trust.install.completed";
        string eventMessage = updateStatus.Equals("no_update", StringComparison.OrdinalIgnoreCase)
            ? "Trusted release keys bundle is already current."
            : "Trusted release keys bundle installed.";
        await _logger.LogAsync(eventType, eventMessage, new
        {
            job_id = job.Id,
            update_status = updateStatus,
            bundle_version = syncResult.InstalledBundleVersion,
            bundle_sha256 = syncResult.InstalledBundleSha256,
            root_key_id = syncResult.RootKeyId,
            active_key_ids = syncResult.ActiveKeyIds,
            revoked_key_ids = syncResult.RevokedKeyIds,
            duration_seconds = Math.Round(stopwatch.Elapsed.TotalSeconds, 3)
        }, ct);

        return new JobExecutionResult
        {
            JobId = job.Id,
            Status = "completed",
            StartedAt = started,
            FinishedAt = DateTimeOffset.UtcNow,
            DurationSeconds = Math.Round(stopwatch.Elapsed.TotalSeconds, 3),
            ExitCode = 0,
            Stdout = updateStatus.Equals("no_update", StringComparison.OrdinalIgnoreCase)
                ? "trusted release keys already current"
                : "trusted release keys updated",
            Result = new
            {
                type = "update_trusted_release_keys",
                update_status = updateStatus,
                bundle_version = syncResult.InstalledBundleVersion,
                bundle_sha256 = syncResult.InstalledBundleSha256,
                root_key_id = syncResult.RootKeyId,
                active_key_ids = syncResult.ActiveKeyIds,
                revoked_key_ids = syncResult.RevokedKeyIds
            }
        };
    }

    private async Task<JobExecutionResult> StartUpdateAgentAsync(AgentConfig config, AgentJobRequest job, DateTimeOffset started, Stopwatch stopwatch, CancellationToken ct)
    {
        await _logger.LogAsync("job.update_agent.received", "Update agent job received.", new { job.Id }, ct);
        string updater = Path.Combine(config.InstallPath, "NightOwl.Agent.Updater.exe");
        if (!File.Exists(updater))
        {
            await _logger.LogAsync("job.update_agent.failed", "Updater executable was not found.", new { job.Id, updater }, ct, "error");
            throw new FileNotFoundException("Updater nao encontrado no endpoint.", updater);
        }
        await _logger.LogAsync("job.update_agent.updater_found", "Updater executable found.", new { job.Id, updater }, ct);

        string channel = GetPayloadString(job, "channel", "stable");
        string targetVersion = GetPayloadString(job, "target_version", "latest");
        string releaseId = GetPayloadString(job, "release_id", "");
        string packageUrl = GetPayloadString(job, "package_url", "");
        string checksumUrl = GetPayloadString(job, "checksum_url", "");
        string sha256 = GetPayloadString(job, "sha256", "");
        long size = GetPayloadLong(job, "size", 0);
        string manifestUrl = GetPayloadString(job, "manifest_url", "");
        string manifestSha256 = GetPayloadString(job, "manifest_sha256", "");
        string signatureUrl = GetPayloadString(job, "signature_url", "");
        string signatureSha256 = GetPayloadString(job, "signature_sha256", "");
        string signatureKeyId = GetPayloadString(job, "signature_key_id", "");
        string minimumUpdaterVersion = GetPayloadString(job, "minimum_updater_version", "");
        bool mandatory = GetPayloadBool(job, "mandatory", false);
        bool force = GetPayloadBool(job, "force", false);

        List<string> args = BuildUpdaterArguments(job);

        string arguments = string.Join(" ", args.Select(QuoteArg));
        await _logger.LogAsync(
            "job.update_agent.started",
            "Starting updater for update_agent job.",
            new
            {
                job.Id,
                channel,
                targetVersion,
                releaseId,
                hasPackageUrl = !string.IsNullOrWhiteSpace(packageUrl),
                hasChecksumUrl = !string.IsNullOrWhiteSpace(checksumUrl),
                hasManifestUrl = !string.IsNullOrWhiteSpace(manifestUrl),
                hasSignatureUrl = !string.IsNullOrWhiteSpace(signatureUrl),
                signatureKeyId,
                hasSha256 = !string.IsNullOrWhiteSpace(sha256),
                size,
                minimumUpdaterVersion,
                mandatory,
                force
            },
            ct);

        using Process process = new()
        {
            StartInfo = new ProcessStartInfo
            {
                FileName = updater,
                Arguments = arguments,
                WorkingDirectory = config.InstallPath,
                UseShellExecute = true,
                CreateNoWindow = true
            }
        };

        process.Start();
        stopwatch.Stop();

        await _logger.LogAsync("job.update_agent.runner_started", "Updater bootstrap started; final result will be sent after service restart.", new { job.Id, process_id = process.Id }, ct);

        return new JobExecutionResult
        {
            JobId = job.Id,
            Status = "running",
            StartedAt = started,
            FinishedAt = DateTimeOffset.MinValue,
            DurationSeconds = Math.Round(stopwatch.Elapsed.TotalSeconds, 3),
            ExitCode = 0,
            Stdout = "update runner started",
            Result = new
            {
                type = "update_agent",
                update_status = "runner_started",
                message = "Updater runner started. Final result will be sent by the restarted service.",
                channel,
                target_version = targetVersion,
                release_id = releaseId,
                package_url = SanitizeUrl(packageUrl),
                checksum_url = SanitizeUrl(checksumUrl),
                manifest_url = SanitizeUrl(manifestUrl),
                manifest_sha256 = manifestSha256,
                signature_url = SanitizeUrl(signatureUrl),
                signature_sha256 = signatureSha256,
                signature_key_id = signatureKeyId,
                sha256_present = !string.IsNullOrWhiteSpace(sha256),
                size,
                minimum_updater_version = minimumUpdaterVersion,
                mandatory,
                force
            }
        };
    }

    public static List<string> BuildUpdaterArguments(AgentJobRequest job)
    {
        List<string> args = new()
        {
            "update", "--source", "job", "--job-id", job.Id,
            "--channel", GetPayloadString(job, "channel", "stable"),
            "--target-version", GetPayloadString(job, "target_version", "latest"),
            "--quiet", "--json-output"
        };
        foreach ((string option, string key) in new[] {
            ("--release-id", "release_id"), ("--package-url", "package_url"),
            ("--checksum-url", "checksum_url"), ("--sha256", "sha256"),
            ("--manifest-url", "manifest_url"), ("--manifest-sha256", "manifest_sha256"),
            ("--signature-url", "signature_url"), ("--signature-sha256", "signature_sha256"),
            ("--signature-key-id", "signature_key_id")
        })
        {
            AddOption(args, option, GetPayloadString(job, key, ""));
        }
        long size = GetPayloadLong(job, "size", 0);
        if (size > 0)
        {
            AddOption(args, "--size", size.ToString(System.Globalization.CultureInfo.InvariantCulture));
        }
        AddOption(args, "--minimum-updater-version", GetPayloadString(job, "minimum_updater_version", ""));
        if (GetPayloadBool(job, "mandatory", false))
        {
            args.Add("--mandatory");
        }
        if (GetPayloadBool(job, "force", false))
        {
            args.Add("--force");
        }
        return args;
    }

    private async Task<JobExecutionResult> StartUninstallAgentAsync(AgentConfig config, AgentJobRequest job, DateTimeOffset started, Stopwatch stopwatch, CancellationToken ct)
    {
        string mode = GetPayloadString(job, "mode", "uninstall").ToLowerInvariant();
        bool purgeAuthorized = GetPayloadBool(job, "purge_authorized", false);
        if (mode == "purge" && !purgeAuthorized)
        {
            stopwatch.Stop();
            return BuildFailure(config, job, started, stopwatch, JobFinalStatuses.InvalidParameters, JobErrorCodes.JobInvalidParameters, "Remote purge requires explicit backend authorization.", "");
        }

        string sourceRunner = Path.Combine(config.InstallPath, "NightOwl.Agent.Uninstaller.exe");
        if (!File.Exists(sourceRunner))
        {
            await _logger.LogAsync("job.uninstall_agent.failed", "Uninstaller executable was not found.", new { job.Id, sourceRunner }, ct, "error");
            throw new FileNotFoundException("Uninstaller nao encontrado no endpoint.", sourceRunner);
        }

        string runnerDir = Path.Combine(NightOwlPaths.Current.UpdatesRunnerDir, "uninstall-" + job.Id);
        bool verifiedRemoval = mode == "purge" && GetPayloadBool(job, "verified_removal", false);
        if (verifiedRemoval)
        {
            if (!UninstallerRunnerPayload.SupportsVerifiedRemoval(config.InstallPath)
                || !Guid.TryParse(job.Id, out Guid jobId) || job.Id != jobId.ToString()
                || !Uri.TryCreate(config.JobsResultUrl, UriKind.Absolute, out Uri? resultUri) || resultUri.Scheme != "https")
                throw new InvalidOperationException("REMOVAL_SCOPE_INVALID");
            NightOwlPaths.Current.ProtectAdminOnlyTree(NightOwlPaths.Current.UpdatesRunnerDir, "uninstaller", "removal-runner");
        }
        UninstallerRunnerPayloadResult runnerPayload = UninstallerRunnerPayload.Prepare(config.InstallPath, runnerDir, verifiedRemoval);

        string runner = runnerPayload.RunnerExecutable;
        List<string> args = new()
        {
            "uninstall",
            "--job-id", job.Id,
            "--mode", mode,
            "--config-path", Path.Combine(NightOwlPaths.Current.ConfigDir, "agent.config.json"),
            "--root-path", NightOwlPaths.Current.Root,
            "--install-path", config.InstallPath,
            "--service-name", NightOwlPaths.ServiceName,
            "--quiet",
            "--json-output"
        };
        if (purgeAuthorized)
        {
            args.Add("--purge-authorized");
        }
        if (verifiedRemoval)
        {
            NightOwlPaths.Current.ProtectAdminOnlyTree(runnerDir, "uninstaller", "verified-removal");
            string configPath = Path.Combine(NightOwlPaths.Current.ConfigDir, "agent.config.json");
            string configFingerprint = Convert.ToHexString(
                System.Security.Cryptography.SHA256.HashData(File.ReadAllBytes(configPath)));
            NightOwlFileStore.WriteAllTextDurable(Path.Combine(runnerDir, "removal-handoff.json"), JsonSerializer.Serialize(new
            {
                jobId = job.Id, config.MachineId, config.InstallPath, config.JobsResultUrl,
                configFingerprint, receiptToken = GetPayloadString(job, "removal_receipt_token", "")
            }, new JsonSerializerOptions(JsonSerializerDefaults.Web)));
            args.Add("--verified-removal");
        }

        await _logger.LogAsync("job.uninstall_agent.started", "Starting uninstaller runner for uninstall_agent job.", new
        {
            job.Id,
            mode,
            purge_authorized = purgeAuthorized,
            runner_dir = runnerDir,
            files_copied = runnerPayload.FilesCopied,
            reparse_points_skipped = runnerPayload.ReparsePointsSkipped
        }, ct);

        using Process process = new()
        {
            StartInfo = new ProcessStartInfo
            {
                FileName = runner,
                Arguments = string.Join(" ", args.Select(QuoteArg)),
                WorkingDirectory = runnerDir,
                UseShellExecute = true,
                CreateNoWindow = true
            }
        };
        process.Start();
        stopwatch.Stop();

        await _logger.LogAsync("job.uninstall_agent.runner_started", "Uninstaller runner started; final result will be sent by the runner.", new { job.Id, process_id = process.Id }, ct);

        return new JobExecutionResult
        {
            JobId = job.Id,
            Status = "running",
            StartedAt = started,
            FinishedAt = DateTimeOffset.MinValue,
            DurationSeconds = Math.Round(stopwatch.Elapsed.TotalSeconds, 3),
            ExitCode = 0,
            Stdout = "uninstaller runner started",
            Result = new
            {
                type = "uninstall_agent",
                uninstall_status = "runner_started",
                mode,
                purge_authorized = purgeAuthorized,
                message = "Uninstaller runner started. Final result will be sent by the runner."
            }
        };
    }

    private async Task<JobExecutionResult> StartRepairAgentAsync(AgentConfig config, AgentJobRequest job, DateTimeOffset started, Stopwatch stopwatch, CancellationToken ct)
    {
        string installer = Path.Combine(config.InstallPath, "Install-NightOwlAgentDotNet.ps1");
        if (!File.Exists(installer))
        {
            await _logger.LogAsync("job.repair_agent.failed", "Installer script was not found.", new { job.Id, installer }, ct, "error");
            throw new FileNotFoundException("Instalador do agente nao encontrado no endpoint.", installer);
        }

        string trustBundle = NightOwlPaths.Current.TrustBundlePath;
        if (!File.Exists(trustBundle))
        {
            await _logger.LogAsync("job.repair_agent.failed", "Trusted release keys bundle was not found.", new { job.Id, trustBundle }, ct, "error");
            throw new FileNotFoundException("Bundle local de chaves confiaveis nao encontrado no endpoint.", trustBundle);
        }

        string targetVersion = GetPayloadString(job, "target_version", config.AgentVersion);
        string currentVersion = GetPayloadString(job, "current_version", config.AgentVersion);
        string channel = GetPayloadString(job, "channel", "stable");
        string releaseId = GetPayloadString(job, "release_id", "");
        string packageUrl = GetPayloadString(job, "package_url", "");
        string sha256 = GetPayloadString(job, "sha256", "");
        string manifestSha256 = GetPayloadString(job, "manifest_sha256", "");
        string signatureSha256 = GetPayloadString(job, "signature_sha256", "");
        string signatureKeyId = GetPayloadString(job, "signature_key_id", "");

        string runnerDir = Path.Combine(NightOwlPaths.Current.UpdatesRunnerDir, "repair-" + job.Id);
        if (Directory.Exists(runnerDir))
        {
            Directory.Delete(runnerDir, recursive: true);
        }
        Directory.CreateDirectory(runnerDir);
        string runnerScript = Path.Combine(runnerDir, "Run-NightOwlAgentRepair.ps1");
        string jobStatePath = _policy.Store.PathFor(job.Id);
        int runnerTimeoutSeconds = GetPayloadInt(job, "timeout_seconds", 900);
        File.WriteAllText(
            runnerScript,
            BuildRepairRunnerScript(
                job,
                config,
                started,
                installer,
                trustBundle,
                targetVersion,
                currentVersion,
                channel,
                releaseId,
                packageUrl,
                sha256,
                manifestSha256,
                signatureSha256,
                signatureKeyId,
                jobStatePath),
            Encoding.UTF8);

        await _logger.LogAsync("job.repair_agent.started", "Starting repair runner for repair_agent job.", new
        {
            job.Id,
            runner_dir = runnerDir,
            targetVersion,
            currentVersion,
            releaseId,
            signatureKeyId,
            hasPackageUrl = !string.IsNullOrWhiteSpace(packageUrl),
            hasSha256 = !string.IsNullOrWhiteSpace(sha256)
        }, ct);

        using Process process = new()
        {
            StartInfo = new ProcessStartInfo
            {
                FileName = "powershell.exe",
                Arguments = "-NoProfile -ExecutionPolicy Bypass -File " + QuoteArg(runnerScript),
                WorkingDirectory = runnerDir,
                UseShellExecute = true,
                CreateNoWindow = true,
                WindowStyle = ProcessWindowStyle.Hidden
            }
        };
        _policy.Store.MarkExternalRunnerStarted(job.Id, job.Type, runnerScript, runnerTimeoutSeconds);
        process.Start();
        stopwatch.Stop();

        await _logger.LogAsync("job.repair_agent.runner_started", "Repair runner started; final result will be sent after service health is restored.", new { job.Id, process_id = process.Id }, ct);

        return new JobExecutionResult
        {
            JobId = job.Id,
            Status = "running",
            StartedAt = started,
            FinishedAt = DateTimeOffset.MinValue,
            DurationSeconds = Math.Round(stopwatch.Elapsed.TotalSeconds, 3),
            ExitCode = 0,
            Stdout = "repair runner started",
            Result = new
            {
                type = "repair_agent",
                repair_status = "runner_started",
                message = "Repair runner started. Final result will be sent after service restart.",
                target_version = targetVersion,
                current_version = currentVersion,
                release_id = releaseId,
                channel,
                package_url = SanitizeUrl(packageUrl),
                signature_key_id = signatureKeyId
            }
        };
    }

    public static int CopyUninstallerRunnerPayload(string installPath, string runnerDir)
    {
        return UninstallerRunnerPayload.Prepare(installPath, runnerDir).FilesCopied;
    }

    public static string BuildRepairRunnerScript(
        AgentJobRequest job,
        AgentConfig config,
        DateTimeOffset started,
        string installerPath,
        string trustBundlePath,
        string targetVersion,
        string previousVersion,
        string channel,
        string releaseId,
        string packageUrl,
        string sha256,
        string manifestSha256,
        string signatureSha256,
        string signatureKeyId,
        string jobStatePath = "")
    {
        string pendingDir = string.IsNullOrWhiteSpace(config.PendingResultsPath)
            ? NightOwlPaths.Current.PendingResultsDir
            : config.PendingResultsPath;
        string resultPath = Path.Combine(pendingDir, $"job-result-{job.Id}.json");
        StringBuilder script = new();
        script.AppendLine("$ErrorActionPreference = 'Stop'");
        script.AppendLine("$jobId = " + QuotePsSingle(job.Id));
        script.AppendLine("$startedAt = " + QuotePsSingle(started.UtcDateTime.ToString("o")));
        script.AppendLine("$pendingDir = " + QuotePsSingle(pendingDir));
        script.AppendLine("$resultPath = " + QuotePsSingle(resultPath));
        script.AppendLine("$jobStatePath = " + QuotePsSingle(jobStatePath));
        script.AppendLine("$stdoutPath = Join-Path $PSScriptRoot 'repair.stdout.log'");
        script.AppendLine("$stderrPath = Join-Path $PSScriptRoot 'repair.stderr.log'");
        script.AppendLine("$runnerLogPath = Join-Path $PSScriptRoot 'repair.runner.log'");
        script.AppendLine("$previousVersion = " + QuotePsSingle(previousVersion));
        script.AppendLine("$targetVersion = " + QuotePsSingle(targetVersion));
        script.AppendLine("$releaseId = " + QuotePsSingle(releaseId));
        script.AppendLine("$channel = " + QuotePsSingle(channel));
        script.AppendLine("$signatureKeyId = " + QuotePsSingle(signatureKeyId));
        script.AppendLine("function Write-RepairRunnerDiagnostic([string]$Stage, [object]$ErrorRecord, [string]$ResultPathValue, [string]$JobStatePathValue) {");
        script.AppendLine("    try {");
        script.AppendLine("        $exception = if ($ErrorRecord -and $ErrorRecord.Exception) { $ErrorRecord.Exception } else { $null }");
        script.AppendLine("        $diagnostic = [ordered]@{");
        script.AppendLine("            timestamp = [datetimeoffset]::UtcNow.ToString('o')");
        script.AppendLine("            job_id = $jobId");
        script.AppendLine("            stage = $Stage");
        script.AppendLine("            exception_type = $(if ($exception) { $exception.GetType().FullName } else { '' })");
        script.AppendLine("            exception_message = $(if ($exception) { [string]$exception.Message } else { [string]$ErrorRecord })");
        script.AppendLine("            error_record = [string]$ErrorRecord");
        script.AppendLine("            result_path = $ResultPathValue");
        script.AppendLine("            job_state_path = $JobStatePathValue");
        script.AppendLine("        }");
        script.AppendLine("        $diagnostic | ConvertTo-Json -Depth 6 | Add-Content -Path $runnerLogPath -Encoding UTF8");
        script.AppendLine("    } catch { }");
        script.AppendLine("}");
        script.AppendLine("function Write-JsonAtomic([string]$Path, [object]$Value, [int]$Depth) {");
        script.AppendLine("    $directory = Split-Path -Parent $Path");
        script.AppendLine("    if (-not [string]::IsNullOrWhiteSpace($directory)) { New-Item -ItemType Directory -Force -Path $directory | Out-Null }");
        script.AppendLine("    $temp = $Path + '.tmp'");
        script.AppendLine("    try {");
        script.AppendLine("        $Value | ConvertTo-Json -Depth $Depth | Set-Content -Path $temp -Encoding UTF8");
        script.AppendLine("        Move-Item -Path $temp -Destination $Path -Force");
        script.AppendLine("    }");
        script.AppendLine("    finally { if (Test-Path $temp) { Remove-Item -Path $temp -Force -ErrorAction SilentlyContinue } }");
        script.AppendLine("}");
        script.AppendLine("function New-RepairResultPayload([string]$Status, [int]$ExitCode, [string]$Stdout, [string]$Stderr, [string]$ErrorMessage) {");
        script.AppendLine("    $finishedAt = [datetimeoffset]::UtcNow");
        script.AppendLine("    $startedDate = [datetimeoffset]::Parse($startedAt)");
        script.AppendLine("    $service = Get-Service -Name " + QuotePsSingle(NightOwlPaths.ServiceName) + " -ErrorAction SilentlyContinue");
        script.AppendLine("    $versionPath = Join-Path " + QuotePsSingle(config.InstallPath) + " 'agent.version.json'");
        script.AppendLine("    $installedVersion = $targetVersion");
        script.AppendLine("    if (Test-Path $versionPath) { try { $installedVersion = [string]((Get-Content -Raw -Path $versionPath | ConvertFrom-Json).version) } catch {} }");
        script.AppendLine("    $healthOk = $Status -eq 'completed' -and $service -and [string]$service.Status -eq 'Running'");
        script.AppendLine("    return [ordered]@{");
        script.AppendLine("        job_id = $jobId");
        script.AppendLine("        status = $Status");
        script.AppendLine("        started_at = $startedAt");
        script.AppendLine("        finished_at = $finishedAt.ToString('o')");
        script.AppendLine("        duration_seconds = [math]::Round(($finishedAt - $startedDate).TotalSeconds, 3)");
        script.AppendLine("        exit_code = $ExitCode");
        script.AppendLine("        stdout = $Stdout");
        script.AppendLine("        stderr = $Stderr");
        script.AppendLine("        error_message = $ErrorMessage");
        script.AppendLine("        result = [ordered]@{");
        script.AppendLine("            type = 'repair_agent'");
        script.AppendLine("            operation = 'repair'");
        script.AppendLine("            repair_status = $(if ($Status -eq 'completed') { 'completed' } else { 'failed' })");
        script.AppendLine("            installed_version = $installedVersion");
        script.AppendLine("            previous_version = $previousVersion");
        script.AppendLine("            target_version = $targetVersion");
        script.AppendLine("            release_id = $releaseId");
        script.AppendLine("            channel = $channel");
        script.AppendLine("            signature_key_id = $signatureKeyId");
        script.AppendLine("            identity_preserved = $true");
        script.AppendLine("            enrollment_performed = $false");
        script.AppendLine("            service_status = $(if ($service) { [string]$service.Status } else { 'NotFound' })");
        script.AppendLine("            tray_task_status = $(if (Get-ScheduledTask -TaskName 'NightOwl Agent Tray' -ErrorAction SilentlyContinue) { 'Present' } else { 'NotFound' })");
        script.AppendLine("            canonical_config_ok = [bool](Test-Path " + QuotePsSingle(Path.Combine(NightOwlPaths.Current.ConfigDir, "agent.config.json")) + ")");
        script.AppendLine("            health_ok = [bool]$healthOk");
        script.AppendLine("            error_code = $(if ($Status -eq 'completed') { '' } else { 'REPAIR_FAILED' })");
        script.AppendLine("            error_message = $ErrorMessage");
        script.AppendLine("        }");
        script.AppendLine("    }");
        script.AppendLine("}");
        script.AppendLine("function Save-MinimalRepairFailure([object]$ErrorRecord) {");
        script.AppendLine("    $finishedAt = [datetimeoffset]::UtcNow");
        script.AppendLine("    $startedDate = [datetimeoffset]::Parse($startedAt)");
        script.AppendLine("    $message = if ($ErrorRecord -and $ErrorRecord.Exception) { [string]$ErrorRecord.Exception.Message } else { [string]$ErrorRecord }");
        script.AppendLine("    $minimal = [ordered]@{");
        script.AppendLine("        job_id = $jobId");
        script.AppendLine("        status = 'failed'");
        script.AppendLine("        started_at = $startedAt");
        script.AppendLine("        finished_at = $finishedAt.ToString('o')");
        script.AppendLine("        duration_seconds = [math]::Round(($finishedAt - $startedDate).TotalSeconds, 3)");
        script.AppendLine("        exit_code = 1");
        script.AppendLine("        stdout = ''");
        script.AppendLine("        stderr = $message");
        script.AppendLine("        error_message = $message");
        script.AppendLine("        result = [ordered]@{");
        script.AppendLine("            type = 'repair_agent'");
        script.AppendLine("            operation = 'repair'");
        script.AppendLine("            repair_status = 'failed'");
        script.AppendLine("            installed_version = $targetVersion");
        script.AppendLine("            previous_version = $previousVersion");
        script.AppendLine("            target_version = $targetVersion");
        script.AppendLine("            release_id = $releaseId");
        script.AppendLine("            channel = $channel");
        script.AppendLine("            signature_key_id = $signatureKeyId");
        script.AppendLine("            identity_preserved = $true");
        script.AppendLine("            enrollment_performed = $false");
        script.AppendLine("            error_code = 'REPAIR_RESULT_PERSIST_FAILED'");
        script.AppendLine("            error_message = $message");
        script.AppendLine("        }");
        script.AppendLine("    }");
        script.AppendLine("    try {");
        script.AppendLine("        Write-JsonAtomic $resultPath $minimal 8");
        script.AppendLine("        Complete-RepairJobState 'failed' 1 $message $finishedAt");
        script.AppendLine("    }");
        script.AppendLine("    catch { Write-RepairRunnerDiagnostic 'minimal_result_persist_failed' $_ $resultPath $jobStatePath }");
        script.AppendLine("}");
        script.AppendLine("function Save-RepairResult([string]$Status, [int]$ExitCode, [string]$Stdout, [string]$Stderr, [string]$ErrorMessage) {");
        script.AppendLine("    $payload = New-RepairResultPayload $Status $ExitCode $Stdout $Stderr $ErrorMessage");
        script.AppendLine("    $finishedAt = [datetimeoffset]::Parse([string]$payload.finished_at)");
        script.AppendLine("    Write-JsonAtomic $resultPath $payload 8");
        script.AppendLine("    Complete-RepairJobState $Status $ExitCode $ErrorMessage $finishedAt");
        script.AppendLine("}");
        script.AppendLine("function Complete-RepairJobState([string]$Status, [int]$ExitCode, [string]$ErrorMessage, [datetimeoffset]$FinishedAt) {");
        script.AppendLine("    if ([string]::IsNullOrWhiteSpace($jobStatePath) -or -not (Test-Path $jobStatePath)) { return }");
        script.AppendLine("    $stateTemp = $jobStatePath + '.tmp'");
        script.AppendLine("    try {");
        script.AppendLine("        $state = Get-Content -Raw -Path $jobStatePath | ConvertFrom-Json");
        script.AppendLine("        $state.status = $Status");
        script.AppendLine("        $state.updated_at = $FinishedAt.ToString('o')");
        script.AppendLine("        $state.final_at = $FinishedAt.ToString('o')");
        script.AppendLine("        $state.error_code = $(if ($Status -eq 'completed') { '' } else { 'REPAIR_FAILED' })");
        script.AppendLine("        $state.error_message = $ErrorMessage");
        script.AppendLine("        $state.external_runner_active = $false");
        script.AppendLine("        $state.external_runner_completed_at = $FinishedAt.ToString('o')");
        script.AppendLine("        $state | ConvertTo-Json -Depth 12 | Set-Content -Path $stateTemp -Encoding UTF8");
        script.AppendLine("        Move-Item -Path $stateTemp -Destination $jobStatePath -Force");
        script.AppendLine("    }");
        script.AppendLine("    catch { }");
        script.AppendLine("    finally { if (Test-Path $stateTemp) { Remove-Item -Path $stateTemp -Force -ErrorAction SilentlyContinue } }");
        script.AppendLine("}");
        script.AppendLine("try {");
        script.AppendLine("    $installArgs = @(");
        // Start-Process joins ArgumentList with spaces; PowerShell string quoting alone
        // does not preserve a native argument containing spaces.
        script.AppendLine("        '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', " + QuotePsSingle(QuoteArg(installerPath)) + ",");
        script.AppendLine("        '-Repair', '-InstallAsService', '-ServerUrl', " + QuotePsSingle(QuoteArg(config.ServerBaseUrl)) + ",");
        script.AppendLine("        '-PackageUrl', " + QuotePsSingle(QuoteArg(packageUrl)) + ", '-TrustedPublicKeysPath', " + QuotePsSingle(QuoteArg(trustBundlePath)) + ",");
        script.AppendLine("        '-ExpectedVersion', " + QuotePsSingle(QuoteArg(targetVersion)) + ", '-ExpectedChannel', " + QuotePsSingle(QuoteArg(channel)) + ",");
        script.AppendLine("        '-ExpectedPackageSha256', " + QuotePsSingle(QuoteArg(sha256)) + ", '-ExpectedReleaseId', " + QuotePsSingle(QuoteArg(releaseId)) + ",");
        script.AppendLine("        '-RunCheck', '-NonInteractive'");
        script.AppendLine("    )");
        script.AppendLine("    $process = Start-Process -FilePath 'powershell.exe' -ArgumentList $installArgs -Wait -PassThru -WindowStyle Hidden -RedirectStandardOutput $stdoutPath -RedirectStandardError $stderrPath");
        script.AppendLine("    $stdout = if (Test-Path $stdoutPath) { (Get-Content -Raw -Path $stdoutPath) } else { '' }");
        script.AppendLine("    $stderr = if (Test-Path $stderrPath) { (Get-Content -Raw -Path $stderrPath) } else { '' }");
        script.AppendLine("    if ($process.ExitCode -eq 0) { Save-RepairResult 'completed' 0 $stdout $stderr '' } else { Save-RepairResult 'failed' $process.ExitCode $stdout $stderr $stderr }");
        script.AppendLine("}");
        script.AppendLine("catch {");
        script.AppendLine("    Write-RepairRunnerDiagnostic 'runner_failed' $_ $resultPath $jobStatePath");
        script.AppendLine("    Save-MinimalRepairFailure $_");
        script.AppendLine("}");
        return script.ToString();
    }

    private static void AddOption(List<string> args, string name, string value)
    {
        if (string.IsNullOrWhiteSpace(value))
        {
            return;
        }
        args.Add(name);
        args.Add(value);
    }

    private static string GetPayloadString(AgentJobRequest job, string key, string fallback)
    {
        return job.Payload.TryGetValue(key, out object? value) && value is not null && !string.IsNullOrWhiteSpace(value.ToString())
            ? value.ToString()!
            : fallback;
    }

    private static int GetPayloadInt(AgentJobRequest job, string key, int fallback)
    {
        if (!job.Payload.TryGetValue(key, out object? value) || value is null)
        {
            return fallback;
        }
        if (value is JsonElement element && element.TryGetInt32(out int parsedElement))
        {
            return parsedElement;
        }
        return int.TryParse(value.ToString(), out int parsed) ? parsed : fallback;
    }

    private static long GetPayloadLong(AgentJobRequest job, string key, long fallback)
    {
        if (!job.Payload.TryGetValue(key, out object? value) || value is null)
        {
            return fallback;
        }
        if (value is JsonElement element && element.TryGetInt64(out long parsedElement))
        {
            return parsedElement;
        }
        return long.TryParse(value.ToString(), out long parsed) ? parsed : fallback;
    }

    private static bool GetPayloadBool(AgentJobRequest job, string key, bool fallback)
    {
        if (!job.Payload.TryGetValue(key, out object? value) || value is null)
        {
            return fallback;
        }
        if (value is JsonElement element)
        {
            return element.ValueKind switch
            {
                JsonValueKind.True => true,
                JsonValueKind.False => false,
                JsonValueKind.String => bool.TryParse(element.GetString(), out bool parsedElement) ? parsedElement : fallback,
                _ => fallback
            };
        }
        return bool.TryParse(value.ToString(), out bool parsed) ? parsed : fallback;
    }

    internal static string QuoteArg(string arg)
    {
        if (string.IsNullOrEmpty(arg))
        {
            return "\"\"";
        }
        if (!arg.Any(char.IsWhiteSpace) && !arg.Contains('"'))
        {
            return arg;
        }
        StringBuilder quoted = new("\"");
        int slashes = 0;
        foreach (char character in arg)
        {
            if (character == '\\') { slashes++; continue; }
            quoted.Append('\\', character == '"' ? slashes * 2 + 1 : slashes);
            quoted.Append(character);
            slashes = 0;
        }
        quoted.Append('\\', slashes * 2);
        quoted.Append('"');
        return quoted.ToString();
    }

    private static string QuotePsSingle(string value)
    {
        return "'" + (value ?? "").Replace("'", "''") + "'";
    }

    private static string SanitizeUrl(string url)
    {
        if (!Uri.TryCreate(url, UriKind.Absolute, out Uri? uri))
        {
            return "";
        }
        return uri.GetLeftPart(UriPartial.Path);
    }

    private static void WritePendingJobResult(AgentConfig config, JobExecutionResult result)
    {
        string pendingDir = string.IsNullOrWhiteSpace(config.PendingResultsPath)
            ? Path.Combine(config.JobsPath, "Pending")
            : config.PendingResultsPath;
        Directory.CreateDirectory(pendingDir);
        string jobId = string.IsNullOrWhiteSpace(result.JobId) ? Guid.NewGuid().ToString("N") : result.JobId;
        string path = Path.Combine(pendingDir, $"job-result-{jobId}.json");
        File.WriteAllText(path, JsonSerializer.Serialize(result, new JsonSerializerOptions(JsonSerializerDefaults.Web) { WriteIndented = true }));
    }

    private static JobExecutionResult BuildFailure(AgentConfig config, AgentJobRequest job, DateTimeOffset started, Stopwatch stopwatch, string status, string errorCode, string message, string stderr)
    {
        DateTimeOffset finished = DateTimeOffset.UtcNow;
        return new JobExecutionResult
        {
            JobId = job.Id,
            Status = status,
            StartedAt = started,
            FinishedAt = finished,
            DurationSeconds = Math.Round(stopwatch.Elapsed.TotalSeconds, 3),
            ExitCode = 1,
            Stderr = Trim(Sanitize(stderr), 8000),
            ErrorMessage = Sanitize(message),
            Result = new
            {
                type = job.Type,
                error_code = errorCode,
                error_message = Sanitize(message),
                agent_version = config.AgentVersion,
                machine_id = config.MachineId
            }
        };
    }

    private static JobExecutionResult LimitResult(AgentConfig config, AgentJobRequest job, JobExecutionResult result)
    {
        string json = JsonSerializer.Serialize(result.Result, new JsonSerializerOptions(JsonSerializerDefaults.Web));
        bool truncated = false;
        object? output = result.Result;
        if (System.Text.Encoding.UTF8.GetByteCount(json) > JobExecutionPolicy.MaxOutputBytes)
        {
            truncated = true;
            output = new
            {
                type = job.Type,
                output_truncated = true,
                error_code = JobErrorCodes.JobResultTooLarge,
                message = "Job result exceeded maximum size and was truncated.",
                preview = Trim(Sanitize(json), 12000)
            };
        }

        result.Stdout = Trim(Sanitize(result.Stdout), 8000);
        result.Stderr = Trim(Sanitize(result.Stderr), 8000);
        result.Result = new
        {
            output,
            output_truncated = truncated,
            agent_version = config.AgentVersion,
            machine_id = config.MachineId
        };
        return result;
    }

    private static object BuildJobLog(AgentJobRequest job, string status, string errorCode, double durationSeconds, int timeoutSeconds)
    {
        return new
        {
            job_id = job.Id,
            job_type = job.Type,
            correlation_id = job.CorrelationId,
            attempt = Math.Max(job.Attempt, 1),
            status,
            error_code = errorCode,
            duration_ms = (long)Math.Round(Math.Max(0, durationSeconds) * 1000),
            timeout_seconds = timeoutSeconds
        };
    }

    private static string ExtractErrorCode(JobExecutionResult result)
    {
        try
        {
            string json = JsonSerializer.Serialize(result.Result, new JsonSerializerOptions(JsonSerializerDefaults.Web));
            using JsonDocument document = JsonDocument.Parse(json);
            if (TryFindProperty(document.RootElement, "error_code", out string value))
            {
                return value;
            }
        }
        catch
        {
            // Best effort.
        }
        return "";
    }

    private static bool TryFindProperty(JsonElement element, string name, out string value)
    {
        if (element.ValueKind == JsonValueKind.Object)
        {
            foreach (JsonProperty property in element.EnumerateObject())
            {
                if (property.NameEquals(name) && property.Value.ValueKind == JsonValueKind.String)
                {
                    value = property.Value.GetString() ?? "";
                    return true;
                }
                if (TryFindProperty(property.Value, name, out value))
                {
                    return true;
                }
            }
        }
        value = "";
        return false;
    }

    private static string Sanitize(string value)
    {
        if (string.IsNullOrEmpty(value))
        {
            return "";
        }
        string sanitized = value;
        foreach (string marker in new[] { "agentToken", "agent_token", "EnrollmentToken", "Bearer " })
        {
            sanitized = sanitized.Replace(marker, "[redacted]", StringComparison.OrdinalIgnoreCase);
        }
        return sanitized;
    }

    private static string QuotePowerShell(string value)
    {
        return "\"" + value.Replace("\"", "`\"") + "\"";
    }

    private static string Trim(string value, int max)
    {
        if (string.IsNullOrEmpty(value) || value.Length <= max)
        {
            return value;
        }

        return value[..max];
    }
}
