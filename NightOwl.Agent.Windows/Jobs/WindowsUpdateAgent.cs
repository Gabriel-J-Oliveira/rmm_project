using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Text.Json;
using System.Threading;
using Microsoft.Win32;
using NightOwl.Agent.Windows.Models;

namespace NightOwl.Agent.Windows.Jobs;

/// <summary>Closed Windows Update Agent API executor. It never changes update source or reboots.</summary>
public sealed class WindowsUpdateAgent : IWindowsUpdateAction
{
    private const string SecurityCategory = "0fa1201d-4330-4fa8-8ae9-b877473b6441";
    private const string CriticalCategory = "e6cf1350-c01b-414d-a61f-263d14d133b4";
    private const string UpdatesCategory = "cd5ffd1e-e932-4e3a-bf74-18bf0b1bbd83";
    private const string DriversCategory = "ebfc1fc5-71a4-4f7b-9aca-3b9a503104a0";
    private const string UpgradesCategory = "3689bdc8-b205-4af4-8d4a-a63924c5e9d5";

    public static void ValidatePolicyContext(Dictionary<string, object?> payload)
    {
        JsonElement root = JsonSerializer.SerializeToElement(payload);
        if (!root.TryGetProperty("policy_context", out JsonElement context) || context.ValueKind != JsonValueKind.Object ||
            !context.EnumerateObject().Select(x => x.Name).Order().SequenceEqual(
                new[] { "condition_handling", "conditions", "expires_at", "occurrence_id", "revision" }))
            throw new InvalidOperationException("invalid_policy_context");
        if (!Guid.TryParse(context.GetProperty("occurrence_id").GetString(), out _) ||
            !context.GetProperty("revision").TryGetInt32(out int revision) || revision < 1 ||
            context.GetProperty("condition_handling").GetString() is not ("wait" or "ignore") ||
            !DateTimeOffset.TryParse(context.GetProperty("expires_at").GetString(), CultureInfo.InvariantCulture,
                DateTimeStyles.RoundtripKind, out _))
            throw new InvalidOperationException("invalid_policy_context");
        JsonElement conditions = context.GetProperty("conditions");
        if (conditions.ValueKind != JsonValueKind.Object ||
            !conditions.EnumerateObject().Select(x => x.Name).Order().SequenceEqual(new[] { "operator", "rules" }) ||
            conditions.GetProperty("operator").GetString() is not ("all" or "any") ||
            conditions.GetProperty("rules").ValueKind != JsonValueKind.Array ||
            conditions.GetProperty("rules").GetArrayLength() > 12)
            throw new InvalidOperationException("invalid_policy_conditions");
        foreach (JsonElement rule in conditions.GetProperty("rules").EnumerateArray())
        {
            if (rule.ValueKind != JsonValueKind.Object ||
                !rule.EnumerateObject().Select(x => x.Name).Order().SequenceEqual(new[] { "comparator", "signal", "value" }) ||
                rule.GetProperty("signal").GetString() is not ("endpoint.online" or "telemetry.cpu_percent" or
                    "telemetry.memory_used_percent" or "inventory.disk_min_free_percent"))
                throw new InvalidOperationException("invalid_policy_conditions");
            string signal = rule.GetProperty("signal").GetString()!;
            string comparator = rule.GetProperty("comparator").GetString() ?? "";
            bool boolean = signal == "endpoint.online";
            if (boolean ? (comparator is not ("eq" or "ne") || rule.GetProperty("value").ValueKind is not (JsonValueKind.True or JsonValueKind.False))
                : (comparator is not ("eq" or "ne" or "gt" or "gte" or "lt" or "lte") ||
                   rule.GetProperty("value").ValueKind != JsonValueKind.Number ||
                   !rule.GetProperty("value").TryGetDouble(out double value) || !double.IsFinite(value) || value < 0 || value > 100))
                throw new InvalidOperationException("invalid_policy_conditions");
        }
    }

    public static IReadOnlyList<Dictionary<string, object?>> QueryAvailable(string machineId)
    {
        dynamic? session = null;
        dynamic? searcher = null;
        dynamic? result = null;
        dynamic? updates = null;
        string stage = "session_creation";
        try
        {
            session = CreateCom("Microsoft.Update.Session");
            stage = "searcher_creation";
            searcher = session.CreateUpdateSearcher();
            stage = "searcher_configuration";
            // ssDefault (0) preserves the source selected by Windows policy, including WSUS/GPO.
            searcher.ServerSelection = 0;
            searcher.Online = true;
            stage = "search";
            result = searcher.Search("IsInstalled=0 and IsHidden=0");
            stage = "result_validation";
            EnsureSuccessfulSearch(result);
            stage = "result_enumeration";
            updates = result.Updates;
            var rows = new List<Dictionary<string, object?>>();
            int count = Convert.ToInt32(updates.Count, CultureInfo.InvariantCulture);
            if (count > 200) throw new InvalidOperationException("windows_update_result_limit_exceeded");
            for (int index = 0; index < count; index++)
            {
                stage = "update_mapping";
                dynamic update = updates.Item(index);
                try
                {
                    if (!TryMap(update, out string category, out string updateId, out int revision,
                            out string title, out string[] kbIds, out bool excluded)) continue;
                    rows.Add(new Dictionary<string, object?>
                    {
                        ["update_id"] = updateId, ["revision"] = revision, ["category"] = category,
                        ["title"] = title, ["kb_ids"] = kbIds, ["excluded"] = excluded,
                        ["machine_id"] = machineId
                    });
                }
                finally { Release(update); }
            }
            return rows;
        }
        catch (WindowsUpdateScanException)
        {
            throw;
        }
        catch (Exception exception)
        {
            COMException? comException = FindComException(exception);
            throw new WindowsUpdateScanException(stage, exception, hresult: comException is null ? null :
                "0x" + unchecked((uint)comException.ErrorCode).ToString("X8", CultureInfo.InvariantCulture));
        }
        finally { Release(updates); Release(result); Release(searcher); Release(session); }
    }

    internal static Dictionary<string, object?> BuildScanFailureEvidence(WindowsUpdateScanException exception)
    {
        var evidence = new Dictionary<string, object?>
        {
            ["stage"] = exception.Stage,
            ["result_code"] = exception.ResultCode
        };
        if (exception.WarningCount is int warningCount) evidence["warnings_count"] = warningCount;
        string? hresult = exception.HResultCode;
        COMException? comException = exception.InnerException is null ? null : FindComException(exception.InnerException);
        if (hresult is null && comException is not null)
            hresult = "0x" + unchecked((uint)comException.ErrorCode).ToString("X8", CultureInfo.InvariantCulture);
        if (hresult is not null) evidence["hresult"] = hresult;
        return evidence;
    }

    internal sealed class WindowsUpdateScanException : Exception
    {
        internal WindowsUpdateScanException(string stage, Exception? innerException,
            int? resultCode = null, string? hresult = null, int? warningCount = null)
            : base("windows_update_source_unavailable", innerException)
        {
            Stage = stage;
            ResultCode = resultCode;
            HResultCode = hresult;
            WarningCount = warningCount;
            if (hresult is not null && hresult.StartsWith("0x", StringComparison.OrdinalIgnoreCase)
                && uint.TryParse(hresult.AsSpan(2), NumberStyles.HexNumber, CultureInfo.InvariantCulture, out uint code))
                HResult = unchecked((int)code);
            else if (innerException is not null)
                HResult = innerException.HResult;
        }

        internal string Stage { get; }
        internal int? ResultCode { get; }
        internal string? HResultCode { get; }
        internal int? WarningCount { get; }
    }

    private static COMException? FindComException(Exception exception)
    {
        for (Exception? current = exception; current is not null; current = current.InnerException)
            if (current is COMException comException) return comException;
        return null;
    }

    public object Install(AgentConfig config, AgentJobRequest job, CancellationToken ct)
    {
        if (!config.WindowsUpdateInstallEnabled || !config.OperationalActionsEnabled
                || !config.AllowedOperationalActions.Contains("windows_update_install", StringComparer.Ordinal))
            throw new InvalidOperationException("windows_update_install_disabled");
        if (!IsAdministrator()) throw new InvalidOperationException("windows_update_admin_required");
        ct.ThrowIfCancellationRequested();

        JsonElement payload = JsonSerializer.SerializeToElement(job.Payload);
        JsonElement parameters = payload.GetProperty("parameters");
        bool policyExecution = payload.TryGetProperty("policy_context", out JsonElement policyContext);
        string previewJobId = parameters.TryGetProperty("preview_job_id", out JsonElement previewValue)
            ? previewValue.GetString() ?? "" : "";
        if (parameters.GetProperty("reboot_behavior").GetString() != "report_only")
            throw new InvalidOperationException("invalid_windows_update_selection");
        var identities = new List<(string Id, int Revision)>();
        var selectedCategories = new Dictionary<(string Id, int Revision), string>();
        string[] policyCategories = Array.Empty<string>();
        Dictionary<string, object?>? policyEvaluation = null;
        bool updateOperationStarted = false;
        if (policyExecution)
        {
            if (parameters.GetProperty("selection_mode").GetString() != "categories")
                throw new InvalidOperationException("invalid_windows_update_selection");
            policyCategories = parameters.GetProperty("categories").EnumerateArray()
                .Select(x => x.GetString() ?? "").Distinct(StringComparer.Ordinal).ToArray();
            if (policyCategories.Length is < 1 or > 3 || policyCategories.Any(x => x is not ("security" or "critical" or "quality")))
                throw new InvalidOperationException("invalid_windows_update_selection");
        }
        else
        {
            JsonElement selected = parameters.GetProperty("selected_updates");
            if (parameters.GetProperty("confirm_install").ValueKind != JsonValueKind.True ||
                !Guid.TryParse(previewJobId, out _) || selected.ValueKind != JsonValueKind.Array ||
                selected.GetArrayLength() is < 1 or > 50)
                throw new InvalidOperationException("invalid_windows_update_selection");
            foreach (JsonElement item in selected.EnumerateArray())
            {
                string id = item.GetProperty("update_id").GetString() ?? "";
                int revision = item.GetProperty("revision").GetInt32();
                string category = item.GetProperty("category").GetString() ?? "";
                if (!Guid.TryParse(id, out _) || revision < 1 || category is not ("security" or "critical" or "quality")
                    || identities.Any(x => x.Id.Equals(id, StringComparison.OrdinalIgnoreCase)))
                    throw new InvalidOperationException("invalid_windows_update_selection");
                identities.Add((id, revision));
                selectedCategories[(id, revision)] = category;
            }
        }

        // Re-search immediately before mutation. A stale/changed selection fails closed as unknown.
        IReadOnlyList<Dictionary<string, object?>> available = QueryAvailable(config.MachineId);
        if (policyExecution)
        {
            foreach (Dictionary<string, object?> row in available.Where(row => policyCategories.Contains(row["category"]?.ToString(), StringComparer.Ordinal)))
            {
                var identity = (row["update_id"]!.ToString()!, Convert.ToInt32(row["revision"], CultureInfo.InvariantCulture));
                identities.Add(identity);
                selectedCategories[identity] = row["category"]!.ToString()!;
            }
            if (identities.Count > 200)
                throw new InvalidOperationException("windows_update_selection_limit_exceeded");
        }
        if (policyExecution)
        {
            policyEvaluation = EvaluatePolicyConditions(policyContext);
            if (!string.Equals(policyEvaluation["state"]?.ToString(), "met", StringComparison.Ordinal))
                return Result(job, config, previewJobId, identities.Select(item => Row(item,
                    selectedCategories.GetValueOrDefault(item, ""), "available", "")).ToList(),
                    Array.Empty<string>(), policyEvaluation);
        }
        var selectedUpdates = new List<dynamic>();
        var installIdentities = new List<(string Id, int Revision)>();
        var outcomes = new List<Dictionary<string, object?>>();
        dynamic? session = null;
        dynamic? searcher = null;
        dynamic? searchResult = null;
        dynamic? updates = null;
        dynamic? collection = null;
        dynamic? downloader = null;
        dynamic? downloadResult = null;
        dynamic? installer = null;
        dynamic? installResult = null;
        try
        {
            session = CreateCom("Microsoft.Update.Session");
            searcher = session.CreateUpdateSearcher();
            searcher.ServerSelection = 0;
            searcher.Online = true;
            searchResult = searcher.Search("IsInstalled=0 and IsHidden=0");
            EnsureSuccessfulSearch(searchResult);
            updates = searchResult.Updates;
            foreach (var requested in identities)
            {
                var previewRow = available.FirstOrDefault(row =>
                    SelectionMatches(requested.Id, requested.Revision, selectedCategories.GetValueOrDefault(requested, ""),
                        row["update_id"]?.ToString() ?? "", Convert.ToInt32(row["revision"], CultureInfo.InvariantCulture),
                        row["category"]?.ToString() ?? "")
                    && row["excluded"] is false);
                if (previewRow is null)
                {
                    if (IsInstalled(searcher, requested, selectedCategories.GetValueOrDefault(requested, "")))
                    {
                        outcomes.Add(Row(requested, selectedCategories.GetValueOrDefault(requested, ""), "already_current", ""));
                        continue;
                    }
                    return UnknownResult(job, config, previewJobId, identities, selectedCategories,
                        policyEvaluation: policyEvaluation);
                }
                dynamic? match = null;
                for (int index = 0; index < Convert.ToInt32(updates.Count, CultureInfo.InvariantCulture); index++)
                {
                    dynamic candidate = updates.Item(index);
                    string candidateCategory, candidateId, candidateTitle;
                    int candidateRevision;
                    string[] candidateKbs;
                    bool excluded;
                    if (TryMap(candidate, out candidateCategory, out candidateId, out candidateRevision,
                            out candidateTitle, out candidateKbs, out excluded)
                            && !excluded && SelectionMatches(requested.Id, requested.Revision,
                                selectedCategories.GetValueOrDefault(requested, ""), candidateId, candidateRevision,
                                candidateCategory))
                    {
                        match = candidate;
                        break;
                    }
                    Release(candidate);
                }
                if (match is null)
                {
                    return UnknownResult(job, config, previewJobId, identities, selectedCategories,
                        policyEvaluation: policyEvaluation);
                }
                bool eulaAccepted;
                try { eulaAccepted = Convert.ToBoolean(match.EulaAccepted, CultureInfo.InvariantCulture); }
                catch { Release(match); throw; }
                if (!eulaAccepted)
                {
                    outcomes.Add(Row(requested, selectedCategories.GetValueOrDefault(requested, ""),
                        "permanent_failure", "EULA_NOT_ACCEPTED"));
                    Release(match);
                    continue;
                }
                selectedUpdates.Add(match);
                installIdentities.Add(requested);
            }

            if (outcomes.Any(row => Equals(row["hresult"], "EULA_NOT_ACCEPTED")))
                return Result(job, config, previewJobId, outcomes.Concat(installIdentities.Select(item =>
                    Row(item, selectedCategories.GetValueOrDefault(item, ""), "available", ""))).ToList(),
                    Array.Empty<string>(), policyEvaluation);

            if (installIdentities.Count == 0)
                return Result(job, config, previewJobId, outcomes, Array.Empty<string>(), policyEvaluation,
                    policyExecution ? "no_updates_available" : "updates_selected");

            collection = CreateCom("Microsoft.Update.UpdateColl");
            foreach (dynamic update in selectedUpdates) collection.Add(update);
            downloader = session.CreateUpdateDownloader();
            downloader.Updates = collection;
            if (policyExecution)
            {
                policyEvaluation = EvaluatePolicyConditions(policyContext);
                if (!string.Equals(policyEvaluation["state"]?.ToString(), "met", StringComparison.Ordinal))
                    return Result(job, config, previewJobId, identities.Select(item => Row(item,
                        selectedCategories.GetValueOrDefault(item, ""), "available", "")).ToList(),
                        Array.Empty<string>(), policyEvaluation);
            }
            updateOperationStarted = true;
            downloadResult = downloader.Download();
            int downloadOperationCode = Convert.ToInt32(downloadResult.ResultCode, CultureInfo.InvariantCulture);
            if (!IsSuccessfulWuaOperation(downloadOperationCode, FormatHResult(downloadResult.HResult)))
                return UnknownResult(job, config, previewJobId, identities, selectedCategories,
                    FormatHResult(downloadResult.HResult), policyEvaluation);
            var downloaded = new List<Dictionary<string, object?>>();
            bool downloadFailed = false;
            for (int index = 0; index < installIdentities.Count; index++)
            {
                dynamic itemResult = downloadResult.GetUpdateResult(index);
                int code = Convert.ToInt32(itemResult.ResultCode, CultureInfo.InvariantCulture);
                string hresult = FormatHResult(itemResult.HResult);
                string status = ClassifyItemResult(code, hresult, "download_completed");
                downloadFailed |= status != "download_completed";
                downloaded.Add(Row(installIdentities[index], selectedCategories.GetValueOrDefault(installIdentities[index], ""), status, hresult));
                Release(itemResult);
            }
            if (downloadFailed) return Result(job, config, previewJobId, outcomes.Concat(downloaded).ToList(), Array.Empty<string>(), policyEvaluation);

            installer = session.CreateUpdateInstaller();
            installer.Updates = collection;
            if (policyExecution)
            {
                // Keep local conditions/window immediately adjacent to the mutating WUA call.
                policyEvaluation = EvaluatePolicyConditions(policyContext);
                if (!string.Equals(policyEvaluation["state"]?.ToString(), "met", StringComparison.Ordinal))
                    return Result(job, config, previewJobId, identities.Select(item => Row(item,
                        selectedCategories.GetValueOrDefault(item, ""), "download_completed", "")).ToList(),
                        Array.Empty<string>(), policyEvaluation);
            }
            ct.ThrowIfCancellationRequested();
            installResult = installer.Install();
            int installOperationCode = Convert.ToInt32(installResult.ResultCode, CultureInfo.InvariantCulture);
            if (!IsSuccessfulWuaOperation(installOperationCode, FormatHResult(installResult.HResult)))
                return UnknownResult(job, config, previewJobId, identities, selectedCategories,
                    FormatHResult(installResult.HResult), policyEvaluation);
            bool rebootPending = Convert.ToBoolean(installResult.RebootRequired, CultureInfo.InvariantCulture);
            var installedOutcomes = new List<Dictionary<string, object?>>();
            for (int index = 0; index < installIdentities.Count; index++)
            {
                dynamic itemResult = installResult.GetUpdateResult(index);
                int code = Convert.ToInt32(itemResult.ResultCode, CultureInfo.InvariantCulture);
                string hresult = FormatHResult(itemResult.HResult);
                string category = selectedCategories.GetValueOrDefault(installIdentities[index], "");
                string itemState = ClassifyItemResult(code, hresult, "installed_verified");
                bool verified = itemState == "installed_verified" && IsInstalled(searcher, installIdentities[index], category);
                string state = verified ? (rebootPending ? "reboot_pending" : "installed_verified")
                    : itemState == "installed_verified" ? "result_unknown" : itemState;
                installedOutcomes.Add(Row(installIdentities[index], selectedCategories.GetValueOrDefault(installIdentities[index], ""), state, hresult));
                Release(itemResult);
            }
            string[] rebootReasons = rebootPending ? new[] { "windows_update_agent" } : Array.Empty<string>();
            return Result(job, config, previewJobId, outcomes.Concat(installedOutcomes).ToList(), rebootReasons, policyEvaluation);
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            // Once WUA mutation starts, a COM exception cannot prove non-execution.
            if (!updateOperationStarted) throw;
            return UnknownResult(job, config, previewJobId, identities, selectedCategories,
                FormatHResult(ex.HResult), policyEvaluation);
        }
        finally
        {
            foreach (dynamic update in selectedUpdates) Release(update);
            Release(installResult); Release(installer); Release(downloadResult); Release(downloader);
            Release(collection); Release(updates); Release(searchResult); Release(searcher); Release(session);
        }
    }

    private static object UnknownResult(AgentJobRequest job, AgentConfig config, string preview,
        IReadOnlyList<(string Id, int Revision)> items, IReadOnlyDictionary<(string Id, int Revision), string> categories,
        string hresult = "", Dictionary<string, object?>? policyEvaluation = null) =>
        Result(job, config, preview, items.Select(item => Row(item, categories.GetValueOrDefault(item, ""),
            "result_unknown", hresult)).ToList(), Array.Empty<string>(), policyEvaluation);

    private static object Result(AgentJobRequest job, AgentConfig config, string preview,
        IReadOnlyList<Dictionary<string, object?>> updates, IReadOnlyList<string> rebootReasons,
        Dictionary<string, object?>? policyEvaluation = null, string selectionState = "updates_selected") =>
        new Dictionary<string, object?>
        {
            ["machine_id"] = config.MachineId,
            ["output"] = new Dictionary<string, object?>
            {
                ["schema_version"] = 1, ["action_id"] = "windows_update_install", ["action_version"] = 1,
                ["success"] = true, ["machine_id"] = config.MachineId, ["preview_job_id"] = preview,
                ["selection_state"] = selectionState, ["updates"] = updates, ["reboot_pending"] = rebootReasons.Count > 0,
                ["reboot_pending_reasons"] = rebootReasons, ["policy_condition"] = policyEvaluation
            }
        };

    private static Dictionary<string, object?> Row((string Id, int Revision) item, string category, string status, string hresult) =>
        new() { ["update_id"] = item.Id.ToLowerInvariant(), ["revision"] = item.Revision, ["category"] = category,
            ["status"] = status, ["hresult"] = hresult };

    public static Dictionary<string, object?> EvaluatePolicyConditions(JsonElement context,
        IReadOnlyDictionary<string, double?>? samples = null, DateTimeOffset? evaluatedAt = null)
    {
        DateTimeOffset now = evaluatedAt ?? DateTimeOffset.UtcNow;
        if (!DateTimeOffset.TryParse(context.GetProperty("expires_at").GetString(), CultureInfo.InvariantCulture,
                DateTimeStyles.RoundtripKind, out DateTimeOffset expiry) || expiry <= now)
        {
            string policyOperator = context.TryGetProperty("conditions", out JsonElement expiredConditions)
                && expiredConditions.TryGetProperty("operator", out JsonElement expiredOperator)
                ? expiredOperator.GetString() ?? "all" : "all";
            return new() { ["state"] = "indeterminate", ["reason"] = "policy_window_expired",
                ["evaluated_at"] = now, ["operator"] = policyOperator, ["rules"] = Array.Empty<object>() };
        }
        JsonElement conditions = context.GetProperty("conditions");
        JsonElement rules = conditions.GetProperty("rules");
        if (rules.GetArrayLength() == 0)
            return new() { ["state"] = "met", ["reason"] = "", ["evaluated_at"] = now,
                ["operator"] = conditions.GetProperty("operator").GetString(), ["rules"] = Array.Empty<object>() };
        double? cpu = null;
        Dictionary<string, double?> values = samples is null ? new()
        {
            ["telemetry.memory_used_percent"] = ReadMemoryUsedPercent(),
            ["inventory.disk_min_free_percent"] = ReadMinimumDiskFreePercent()
        } : new()
        {
            ["telemetry.memory_used_percent"] = samples.GetValueOrDefault("telemetry.memory_used_percent"),
            ["inventory.disk_min_free_percent"] = samples.GetValueOrDefault("inventory.disk_min_free_percent")
        };
        if (samples is not null) cpu = samples.GetValueOrDefault("telemetry.cpu_percent");
        else try { cpu = ReadCpuPercent(); } catch { }
        values["telemetry.cpu_percent"] = cpu;
        bool operatorAll = conditions.GetProperty("operator").GetString() == "all";
        var resultRows = new List<Dictionary<string, object?>>();
        foreach (JsonElement rule in rules.EnumerateArray())
        {
            string signal = rule.GetProperty("signal").GetString()!;
            string comparator = rule.GetProperty("comparator").GetString()!;
            JsonElement expectedValue = rule.GetProperty("value");
            object? actual = null;
            string state;
            bool matches = false;
            if (signal == "endpoint.online")
            {
                actual = true;
                bool expected = expectedValue.GetBoolean();
                matches = comparator == "eq" ? true == expected : true != expected;
                state = matches ? "met" : "not_met";
            }
            else
            {
                double? numeric = values.GetValueOrDefault(signal);
                actual = numeric;
                if (numeric is null) state = "indeterminate";
                else
                {
                    double expected = expectedValue.GetDouble();
                    matches = comparator switch
                    {
                        "eq" => numeric.Value == expected, "ne" => numeric.Value != expected,
                        "gt" => numeric.Value > expected, "gte" => numeric.Value >= expected,
                        "lt" => numeric.Value < expected, "lte" => numeric.Value <= expected,
                        _ => false
                    };
                    state = matches ? "met" : "not_met";
                }
            }
            resultRows.Add(new Dictionary<string, object?>
            {
                ["signal"] = signal, ["comparator"] = comparator,
                ["expected"] = expectedValue.ValueKind is JsonValueKind.True or JsonValueKind.False
                    ? expectedValue.GetBoolean() : expectedValue.GetDouble(),
                ["actual"] = actual, ["state"] = state
            });
        }
        string overall = operatorAll
            ? resultRows.Any(row => Equals(row["state"], "not_met")) ? "not_met"
                : resultRows.Any(row => Equals(row["state"], "indeterminate")) ? "indeterminate" : "met"
            : resultRows.Any(row => Equals(row["state"], "met")) ? "met"
                : resultRows.Any(row => Equals(row["state"], "indeterminate")) ? "indeterminate" : "not_met";
        return new() { ["state"] = overall, ["reason"] = overall == "met" ? "" : "local_condition_" + overall,
            ["evaluated_at"] = now, ["operator"] = conditions.GetProperty("operator").GetString(), ["rules"] = resultRows };
    }

    private static double? ReadMinimumDiskFreePercent()
    {
        try
        {
            double[] values = DriveInfo.GetDrives().Where(drive => drive.IsReady && drive.DriveType == DriveType.Fixed)
                .Select(drive => drive.TotalSize > 0 ? 100d * drive.AvailableFreeSpace / drive.TotalSize : -1)
                .Where(value => value >= 0 && double.IsFinite(value)).ToArray();
            return values.Length == 0 ? null : values.Min();
        }
        catch { return null; }
    }

    private static double? ReadMemoryUsedPercent()
    {
        try
        {
            MemoryStatus status = new() { Length = (uint)Marshal.SizeOf<MemoryStatus>() };
            if (!GlobalMemoryStatusEx(ref status) || status.TotalPhysical == 0) return null;
            return Math.Clamp(100d * (status.TotalPhysical - status.AvailablePhysical) / status.TotalPhysical, 0d, 100d);
        }
        catch { return null; }
    }

    private static double ReadCpuPercent()
    {
        if (!GetSystemTimes(out FileTime idle1, out FileTime kernel1, out FileTime user1))
            throw new InvalidOperationException("local_cpu_signal_unavailable");
        Thread.Sleep(250);
        if (!GetSystemTimes(out FileTime idle2, out FileTime kernel2, out FileTime user2))
            throw new InvalidOperationException("local_cpu_signal_unavailable");
        ulong idle = idle2.Value - idle1.Value;
        ulong total = kernel2.Value - kernel1.Value + user2.Value - user1.Value;
        if (total == 0 || idle > total) throw new InvalidOperationException("local_cpu_signal_unavailable");
        return Math.Clamp(100d * (total - idle) / total, 0d, 100d);
    }

    private static bool Compare(double actual, string comparator, double expected) => comparator switch
    {
        "eq" => actual == expected, "ne" => actual != expected, "gt" => actual > expected,
        "gte" => actual >= expected, "lt" => actual < expected, "lte" => actual <= expected, _ => false
    };

    [StructLayout(LayoutKind.Sequential)] private struct FileTime { public uint Low; public uint High; public ulong Value => ((ulong)High << 32) | Low; }
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Auto)] private struct MemoryStatus
    {
        public uint Length, MemoryLoad;
        public ulong TotalPhysical, AvailablePhysical, TotalPageFile, AvailablePageFile, TotalVirtual, AvailableVirtual, AvailableExtendedVirtual;
    }
    [DllImport("kernel32.dll", SetLastError = true)] private static extern bool GetSystemTimes(out FileTime idle, out FileTime kernel, out FileTime user);
    [DllImport("kernel32.dll", SetLastError = true)] private static extern bool GlobalMemoryStatusEx(ref MemoryStatus buffer);

    private static bool IsInstalled(dynamic searcher, (string Id, int Revision) identity, string expectedCategory)
    {
        dynamic? result = null;
        dynamic? updates = null;
        try
        {
            result = searcher.Search("IsInstalled=1");
            EnsureSuccessfulSearch(result);
            updates = result.Updates;
            for (int index = 0; index < Convert.ToInt32(updates.Count, CultureInfo.InvariantCulture); index++)
            {
                dynamic item = updates.Item(index);
                dynamic? installedIdentity = null;
                try
                {
                    installedIdentity = item.Identity;
                    string installedCategoryValue = "";
                    string ignoredUpdateId = "";
                    int ignoredRevision = 0;
                    string ignoredTitle = "";
                    string[] ignoredKbIds = Array.Empty<string>();
                    bool excluded = true;
                    if (identity.Id.Equals((string)installedIdentity.UpdateID, StringComparison.OrdinalIgnoreCase)
                            && Convert.ToInt32(installedIdentity.RevisionNumber, CultureInfo.InvariantCulture) >= identity.Revision
                            && TryMap((object)item, out installedCategoryValue, out ignoredUpdateId, out ignoredRevision,
                                out ignoredTitle, out ignoredKbIds, out excluded)
                            && !excluded && string.Equals(installedCategoryValue, expectedCategory, StringComparison.Ordinal))
                        return true;
                }
                finally { Release(installedIdentity); Release(item); }
            }
            return false;
        }
        finally { Release(updates); Release(result); }
    }

    private static bool TryMap(dynamic update, out string category, out string updateId, out int revision,
        out string title, out string[] kbIds, out bool excluded)
    {
        category = updateId = title = ""; revision = 0; kbIds = Array.Empty<string>(); excluded = true;
        dynamic? identity = null;
        try
        {
            identity = update.Identity;
            updateId = ((string)identity.UpdateID).ToLowerInvariant();
            revision = Convert.ToInt32(identity.RevisionNumber, CultureInfo.InvariantCulture);
            title = ((string)update.Title).Trim();
            bool browseOnly = Convert.ToBoolean(update.BrowseOnly, CultureInfo.InvariantCulture);
            bool autoSelect = Convert.ToBoolean(update.AutoSelectOnWebSites, CultureInfo.InvariantCulture);
            dynamic? categories = null;
            dynamic? kbs = null;
            var ids = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            try
            {
                categories = update.Categories;
                for (int index = 0; index < Convert.ToInt32(categories.Count, CultureInfo.InvariantCulture); index++)
                {
                    dynamic item = categories.Item(index);
                    try { ids.Add(((string)item.CategoryID).Trim('{', '}')); }
                    finally { Release(item); }
                }
                if (!TryClassifyUpdate(Convert.ToInt32(update.Type, CultureInfo.InvariantCulture), browseOnly,
                        autoSelect, title, ids, out category)) return false;
                kbs = update.KBArticleIDs;
                var kbList = new List<string>();
                for (int index = 0; index < Math.Min(Convert.ToInt32(kbs.Count, CultureInfo.InvariantCulture), 10); index++)
                    kbList.Add("KB" + Convert.ToString(kbs.Item(index), CultureInfo.InvariantCulture));
                kbIds = kbList.ToArray(); excluded = false;
                return true;
            }
            finally { Release(kbs); Release(categories); }
        }
        finally { Release(identity); }
    }

    public static bool TryClassifyUpdate(int type, bool browseOnly, bool autoSelect, string title,
        IEnumerable<string> categoryIds, out string category)
    {
        category = "";
        if (type != 1 || browseOnly || !autoSelect
                || title.Contains("preview", StringComparison.OrdinalIgnoreCase)
                || title.Contains("feature update", StringComparison.OrdinalIgnoreCase)
                || title.Contains("upgrade", StringComparison.OrdinalIgnoreCase)) return false;
        HashSet<string> ids = categoryIds.Select(value => value.Trim().Trim('{', '}'))
            .ToHashSet(StringComparer.OrdinalIgnoreCase);
        if (ids.Contains(DriversCategory) || ids.Contains(UpgradesCategory)) return false;
        category = ids.Contains(SecurityCategory) ? "security" : ids.Contains(CriticalCategory) ? "critical"
            : ids.Contains(UpdatesCategory) ? "quality" : "";
        return category.Length > 0;
    }

    private static object CreateCom(string progId)
    {
        Type type = Type.GetTypeFromProgID(progId, throwOnError: true)!;
        return Activator.CreateInstance(type) ?? throw new InvalidOperationException("windows_update_api_unavailable");
    }

    private static bool IsAdministrator()
    {
        using var identity = System.Security.Principal.WindowsIdentity.GetCurrent();
        return new System.Security.Principal.WindowsPrincipal(identity)
            .IsInRole(System.Security.Principal.WindowsBuiltInRole.Administrator);
    }

    private static string FormatHResult(object value)
    {
        try { return "0x" + unchecked((uint)Convert.ToInt32(value, CultureInfo.InvariantCulture)).ToString("X8", CultureInfo.InvariantCulture); }
        catch { return ""; }
    }

    private static void EnsureSuccessfulSearch(dynamic result)
    {
        int resultCode = Convert.ToInt32(result.ResultCode, CultureInfo.InvariantCulture);
        dynamic? warnings = null;
        int warningCount;
        try
        {
            warnings = result.Warnings;
            warningCount = Convert.ToInt32(warnings.Count, CultureInfo.InvariantCulture);
        }
        finally { Release(warnings); }
        if (!IsCompleteSuccessfulSearch(resultCode, warningCount))
            throw new WindowsUpdateScanException("result_validation", null, resultCode, warningCount: warningCount);
    }

    public static bool IsCompleteSuccessfulSearch(int resultCode, int warningCount) =>
        resultCode == 2 && warningCount == 0;

    public static bool IsSuccessfulWuaOperation(int resultCode, string hresult) =>
        resultCode == 2 && string.Equals(hresult, "0x00000000", StringComparison.OrdinalIgnoreCase);

    public static bool SelectionMatches(string requestedId, int requestedRevision, string requestedCategory,
        string observedId, int observedRevision, string observedCategory) =>
        requestedId.Equals(observedId, StringComparison.OrdinalIgnoreCase)
        && requestedRevision == observedRevision
        && string.Equals(requestedCategory, observedCategory, StringComparison.Ordinal);

    public static string ClassifyItemResult(int resultCode, string hresult, string successState)
    {
        if (resultCode == 2 && string.Equals(hresult, "0x00000000", StringComparison.OrdinalIgnoreCase))
            return successState;
        if (resultCode != 4) return "result_unknown";
        return IsRecoverable(resultCode, hresult) ? "recoverable_failure" : "permanent_failure";
    }

    public static bool IsRecoverable(int resultCode, string hresult) => resultCode == 4 && hresult.ToUpperInvariant() is
        "0X8024001E" or "0X8024401C" or "0X80244022" or "0X8024402C";

    private static string GetString(Dictionary<string, object?> payload, string key) =>
        payload.TryGetValue(key, out object? value) ? value?.ToString() ?? "" : "";

    private static void Release(object? value)
    {
        if (value is not null && Marshal.IsComObject(value))
            try { Marshal.FinalReleaseComObject(value); } catch { }
    }
}
