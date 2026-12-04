using System.Text.Json;
using NightOwl.Agent.Shared;
using NightOwl.Agent.Windows.Models;

namespace NightOwl.Agent.Windows.Jobs;

internal sealed record RestartIntentRecord(int SchemaVersion, string IntentId, string JobId,
    string MachineId, string State, DateTimeOffset RequestedAt, DateTimeOffset BaselineBootAt);

internal static class RestartOperationGuard
{
    private static readonly SemaphoreSlim Gate = new(1, 1);
    private static readonly JsonSerializerOptions JsonOptions = new(JsonSerializerDefaults.Web);

    public static async ValueTask<IDisposable?> EnterJobAsync(AgentConfig config, AgentJobRequest job,
        CancellationToken ct, string? journalPath = null)
    {
        if (!IsMutating(job)) return null;
        await Gate.WaitAsync(ct);
        try
        {
            if (!IsRestartExecution(job))
                EnsureNoUnresolvedIntent(journalPath ?? JournalPath, config.MachineId, CurrentBootTime());
            return new Lease();
        }
        catch
        {
            Gate.Release();
            throw;
        }
    }

    public static void EnsureNoUnresolvedIntent(string path, string machineId, int uptimeSeconds)
    {
        RestartIntentRecord? record = Read(path);
        if (record is null) return;
        if (!string.Equals(record.MachineId, machineId, StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException("restart_identity_journal_mismatch");
        if (record.State is "confirmed" or "failed") return;
        DateTimeOffset boot = DateTimeOffset.UtcNow - TimeSpan.FromSeconds(Math.Max(0, uptimeSeconds));
        if (boot > record.BaselineBootAt.AddSeconds(30))
        {
            WriteIntent(path, record with { State = "confirmed" });
            return;
        }
        throw new InvalidOperationException("restart_result_reconciliation_required");
    }

    public static void EnsureNewIntent(string path, string machineId, int uptimeSeconds, string jobId)
    {
        EnsureNoUnresolvedIntent(path, machineId, uptimeSeconds);
        RestartIntentRecord? previous = Read(path);
        if (previous is not null && string.Equals(previous.JobId, jobId, StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException("restart_result_reconciliation_required");
    }

    public static void WriteIntent(string path, RestartIntentRecord record)
    {
        Directory.CreateDirectory(Path.GetDirectoryName(Path.GetFullPath(path))!);
        string temp = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            File.WriteAllText(temp, JsonSerializer.Serialize(record, JsonOptions));
            File.Move(temp, path, overwrite: true);
        }
        finally { if (File.Exists(temp)) File.Delete(temp); }
    }

    public static void MarkIntent(string path, string state)
    {
        RestartIntentRecord? record = Read(path);
        if (record is null) throw new InvalidOperationException("restart_intent_journal_missing");
        WriteIntent(path, record with { State = state });
    }

    private static RestartIntentRecord? Read(string path)
    {
        if (!File.Exists(path)) return null;
        try
        {
            RestartIntentRecord? record = JsonSerializer.Deserialize<RestartIntentRecord>(File.ReadAllText(path), JsonOptions);
            if (record is null || record.SchemaVersion != 1 || string.IsNullOrWhiteSpace(record.JobId)
                || string.IsNullOrWhiteSpace(record.IntentId) || string.IsNullOrWhiteSpace(record.MachineId)
                || record.State is not ("requesting" or "scheduled" or "confirmed" or "failed"))
                throw new InvalidDataException("restart_intent_journal_invalid");
            return record;
        }
        catch (JsonException) { throw new InvalidDataException("restart_intent_journal_invalid"); }
    }

    private static string JournalPath => Path.Combine(NightOwlPaths.Current.StateDir, "endpoint-restart-intent.json");
    private static int CurrentBootTime() => (int)Math.Max(0, Environment.TickCount64 / 1000);

    private static bool IsRestartExecution(AgentJobRequest job)
    {
        if (job.Type != "operational_action" || !job.Payload.TryGetValue("action_id", out object? id)
            || id?.ToString() != "windows_restart" || !job.Payload.TryGetValue("restart_context", out object? context)
            || context is null) return false;
        JsonElement json = JsonSerializer.SerializeToElement(context);
        return json.TryGetProperty("phase", out JsonElement phase) && phase.GetString() == "execute";
    }

    private static bool IsMutating(AgentJobRequest job)
    {
        if (job.Type is "install_software" or "update_agent" or "restart_agent" or "repair_agent" or "uninstall_agent") return true;
        if (job.Type != "operational_action" || !job.Payload.TryGetValue("action_id", out object? raw)) return false;
        string action = raw?.ToString() ?? "";
        if (action == "windows_restart")
        {
            if (!job.Payload.TryGetValue("restart_context", out object? restartContext) || restartContext is null)
                return true;
            JsonElement context = JsonSerializer.SerializeToElement(restartContext);
            return !context.TryGetProperty("phase", out JsonElement phase)
                || phase.GetString() != "inspect";
        }
        if (action == "printer_profile_operation")
        {
            if (job.Payload.TryGetValue("parameters", out object? printerParameters) && printerParameters is not null)
            {
                JsonElement value = JsonSerializer.SerializeToElement(printerParameters);
                if (value.TryGetProperty("operation", out JsonElement operation)
                    && operation.GetString() == "verify") return false;
            }
            return true;
        }
        if (action == "run_approved_script")
        {
            if (!job.Payload.TryGetValue("parameters", out object? scriptParameters) || scriptParameters is null) return true;
            return ApprovedScripts.IsMutating(JsonSerializer.SerializeToElement(scriptParameters));
        }
        if (action is "windows_update_install"
            or "start_service" or "stop_service" or "restart_service" or "flush_dns" or "gpupdate"
            ) return true;
        if (action == "disk_cleanup" && job.Payload.TryGetValue("parameters", out object? parameters) && parameters is not null)
        {
            JsonElement p = JsonSerializer.SerializeToElement(parameters);
            return p.TryGetProperty("mode", out JsonElement mode) && mode.GetString() is "execute" or "policy";
        }
        return false;
    }

    private sealed class Lease : IDisposable
    {
        private bool _disposed;
        public void Dispose()
        {
            if (_disposed) return;
            _disposed = true;
            Gate.Release();
        }
    }
}
