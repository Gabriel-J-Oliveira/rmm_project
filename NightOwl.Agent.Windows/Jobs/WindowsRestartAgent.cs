using System.Globalization;
using System.Runtime.InteropServices;
using System.Text.Json;
using Microsoft.Win32;
using NightOwl.Agent.Windows.Models;

namespace NightOwl.Agent.Windows.Jobs;

public interface IWindowsRestartNative
{
    Dictionary<string, object?> ReadRebootEvidence(string machineId);
    Dictionary<string, object?> ReadSessions();
    Dictionary<string, object?> Notify(string mode, int timeoutSeconds, string message);
    (bool Success, int ErrorCode) RequestRestart(string message, int graceMinutes);
}

public interface IWindowsRestartAction
{
    object Execute(AgentConfig config, AgentJobRequest job, CancellationToken ct);
}

/// <summary>Identity-bound restart workflow. It never forces applications to close.</summary>
public sealed class WindowsRestartAgent : IWindowsRestartAction
{
    private static readonly SemaphoreSlim Gate = new(1, 1);
    private readonly IWindowsRestartNative _native;

    public WindowsRestartAgent(IWindowsRestartNative? native = null) => _native = native ?? new WindowsRestartNative();

    public static void ValidateEnvelope(AgentConfig config, AgentJobRequest job, JsonElement root, bool hasPolicyContext)
    {
        JsonElement context = root.GetProperty("restart_context");
        if (context.ValueKind != JsonValueKind.Object
            || !context.EnumerateObject().Select(x => x.Name).Order(StringComparer.Ordinal)
                .SequenceEqual(new[] { "actor", "intent_id", "machine_id", "mode", "phase", "sequence" })
            || !Guid.TryParse(context.GetProperty("intent_id").GetString(), out _)
            || context.GetProperty("machine_id").GetString() != config.MachineId
            || context.GetProperty("mode").GetString() != root.GetProperty("parameters").GetProperty("mode").GetString()
            || context.GetProperty("phase").GetString() is not ("inspect" or "notify" or "execute")
            || !context.GetProperty("sequence").TryGetInt32(out int sequence) || sequence < 1
            || string.IsNullOrWhiteSpace(context.GetProperty("actor").GetString())
            || (!hasPolicyContext && job.CorrelationId != $"restart:{context.GetProperty("intent_id").GetString()}:{sequence}"))
            throw new InvalidOperationException("restart_context_invalid");
        ValidateParameters(root.GetProperty("parameters"));
        if (hasPolicyContext && context.GetProperty("mode").GetString() is "notify_defer" or "technician_approval")
            throw new InvalidOperationException("restart_policy_mode_invalid");
    }

    public object Execute(AgentConfig config, AgentJobRequest job, CancellationToken ct)
    {
        if (!Gate.Wait(0)) throw new InvalidOperationException("restart_operation_conflict");
        try
        {
            JsonElement root = JsonSerializer.SerializeToElement(job.Payload);
            JsonElement parameters = root.GetProperty("parameters");
            JsonElement context = root.GetProperty("restart_context");
            string intentId = ReadString(context, "intent_id");
            string phase = ReadString(context, "phase");
            string machineId = ReadString(context, "machine_id");
            string mode = ReadString(parameters, "mode");
            if (!string.Equals(machineId, config.MachineId, StringComparison.OrdinalIgnoreCase)
                || ReadString(context, "mode") != mode || phase is not ("inspect" or "notify" or "execute"))
                throw new InvalidOperationException("restart_identity_binding_invalid");
            ValidateParameters(parameters);
            ct.ThrowIfCancellationRequested();

            if (phase == "inspect")
            {
                Dictionary<string, object?> evidence = Inspect(config.MachineId);
                return Result(config, intentId, phase, "observed", evidence);
            }
            if (phase == "notify")
            {
                Dictionary<string, object?> sessions = _native.ReadSessions();
                if (sessions.GetValueOrDefault("state")?.ToString() != "known"
                    || sessions.GetValueOrDefault("logged_on_count") is not int count || count == 0)
                    return Result(config, intentId, phase, "blocked", new()
                        { ["reason"] = "interactive_session_state_unconfirmed", ["sessions"] = Array.Empty<object>() });
                string message = $"O NightOwl solicita reinicialização autorizada. Motivo: {ReadString(parameters, "reason")}.";
                if (mode == "notify_defer")
                    message += $" Adiamento disponível: {ReadInt(parameters, "defer_minutes")} minutos.";
                Dictionary<string, object?> notification = _native.Notify(mode,
                    Math.Clamp(ReadInt(parameters, "notice_minutes") * 60, 60, 3600), message);
                string decision = notification.GetValueOrDefault("decision")?.ToString() ?? "no_response";
                if (notification.GetValueOrDefault("delivery")?.ToString() != "delivered")
                    return Result(config, intentId, phase, "no_response", new()
                    { ["delivery"] = notification.GetValueOrDefault("delivery")?.ToString() ?? "unknown",
                      ["decision"] = "no_response", ["sessions"] = notification.GetValueOrDefault("sessions") ?? Array.Empty<object>() });
                if (mode == "notify_defer" && decision == "defer")
                    return Result(config, intentId, phase, "deferred", notification);
                if (mode == "notify_defer" && decision != "restart")
                    return Result(config, intentId, phase, "no_response", notification);
                return Result(config, intentId, phase, "approved", notification);
            }

            ct.ThrowIfCancellationRequested();
            Dictionary<string, object?> current = Inspect(config.MachineId);
            if (root.TryGetProperty("policy_context", out JsonElement policyContext))
            {
                Dictionary<string, object?> condition = WindowsUpdateAgent.EvaluatePolicyConditions(policyContext);
                if (!Equals(condition.GetValueOrDefault("state"), "met"))
                    return Result(config, intentId, phase, "blocked", new()
                    { ["reason"] = "local_policy_condition_not_met", ["policy_condition"] = condition,
                      ["preflight"] = current });
            }
            bool maintenance = parameters.GetProperty("maintenance_authorized").GetBoolean();
            if (current["reboot_state"]?.ToString() != "pending" && !maintenance)
                return Result(config, intentId, phase, "blocked", new()
                    { ["reason"] = "reboot_not_confirmed", ["preflight"] = current });
            if (current["reboot_state"]?.ToString() == "indeterminate" && !maintenance)
                return Result(config, intentId, phase, "blocked", new()
                    { ["reason"] = "reboot_evidence_indeterminate", ["preflight"] = current });
            if (mode == "when_no_users" && current["session_state"]?.ToString() != "none")
                return Result(config, intentId, phase, "blocked", new()
                    { ["reason"] = "interactive_user_present_or_unknown", ["preflight"] = current });
            if (mode == "authorized_window" && !IsWithinWindow(parameters))
                return Result(config, intentId, phase, "blocked", new()
                    { ["reason"] = "outside_authorized_window", ["preflight"] = current });
            if (mode == "technician_approval" && !root.TryGetProperty("restart_context", out _))
                return Result(config, intentId, phase, "blocked", new() { ["reason"] = "approval_binding_missing" });

            string restartMessage = $"Reinicialização NightOwl autorizada: {ReadString(parameters, "reason")}.";
            (bool success, int error) = _native.RequestRestart(restartMessage, ReadInt(parameters, "notice_minutes"));
            DateTimeOffset requestedAt = DateTimeOffset.UtcNow;
            if (!success)
                return Result(config, intentId, phase, "failed", new()
                    { ["reason"] = "windows_restart_request_failed", ["win32_error"] = error,
                      ["machine_id"] = config.MachineId, ["force_apps_closed"] = false });
            return Result(config, intentId, phase, "reboot_requested", new()
            {
                ["machine_id"] = config.MachineId,
                ["requested_at"] = requestedAt,
                ["last_boot_time_before"] = current.GetValueOrDefault("last_boot_time") ?? "",
                ["uptime_seconds_before"] = Convert.ToInt32(current.GetValueOrDefault("uptime_seconds") ?? 0, CultureInfo.InvariantCulture),
                ["force_apps_closed"] = false,
                ["grace_minutes"] = ReadInt(parameters, "notice_minutes"),
                ["preflight"] = current
            });
        }
        finally { Gate.Release(); }
    }

    private Dictionary<string, object?> Inspect(string machineId)
    {
        Dictionary<string, object?> reboot = _native.ReadRebootEvidence(machineId);
        Dictionary<string, object?> sessions = _native.ReadSessions();
        return new()
        {
            ["machine_id"] = machineId,
            ["reboot_state"] = reboot.GetValueOrDefault("state")?.ToString() ?? "indeterminate",
            ["session_state"] = sessions.GetValueOrDefault("state")?.ToString() switch
            {
                "known" when sessions.GetValueOrDefault("logged_on_count") is int count && count == 0 => "none",
                "known" => "users_present",
                _ => "indeterminate"
            },
            ["sources"] = reboot.GetValueOrDefault("sources") ?? Array.Empty<object>(),
            ["sessions"] = sessions.GetValueOrDefault("sessions") ?? Array.Empty<object>(),
            ["last_boot_time"] = reboot.GetValueOrDefault("last_boot_time") ?? "",
            ["uptime_seconds"] = reboot.GetValueOrDefault("uptime_seconds") ?? 0,
            ["collected_at"] = DateTimeOffset.UtcNow
        };
    }

    private static Dictionary<string, object?> Result(AgentConfig config, string intentId, string phase,
        string state, Dictionary<string, object?> evidence) => new()
    {
        ["machine_id"] = config.MachineId,
        ["output"] = new Dictionary<string, object?>
        {
            ["schema_version"] = 1, ["action_id"] = "windows_restart", ["action_version"] = 1,
            ["intent_id"] = intentId, ["machine_id"] = config.MachineId,
            ["phase"] = phase, ["state"] = state, ["evidence"] = evidence
        }
    };

    private static void ValidateParameters(JsonElement p)
    {
        if (p.ValueKind != JsonValueKind.Object || !p.TryGetProperty("mode", out JsonElement mode)
            || mode.GetString() is not ("inform" or "when_no_users" or "notify_defer" or "authorized_window" or "technician_approval")
            || !p.TryGetProperty("reason", out JsonElement reason) || reason.ValueKind != JsonValueKind.String
            || (reason.GetString()?.Trim().Length ?? 0) < 5
            || !p.TryGetProperty("maintenance_authorized", out JsonElement maintenance) || maintenance.ValueKind is not (JsonValueKind.True or JsonValueKind.False)
            || !p.TryGetProperty("confirm_restart", out JsonElement confirm) || confirm.ValueKind is not (JsonValueKind.True or JsonValueKind.False)
            || !ReadIntValid(p, "notice_minutes", 5, 60) || !ReadIntValid(p, "defer_minutes", 5, 180)
            || !ReadIntValid(p, "max_deferrals", 0, 3)
            || !TimeSpan.TryParseExact(ReadString(p, "window_start"), @"hh\:mm", CultureInfo.InvariantCulture, out _)
            || !TimeSpan.TryParseExact(ReadString(p, "window_end"), @"hh\:mm", CultureInfo.InvariantCulture, out _)
            || ReadString(p, "timezone").Length is < 1 or > 80)
            throw new InvalidOperationException("restart_parameters_invalid");
        if (mode.GetString() != "inform" && !confirm.GetBoolean())
            throw new InvalidOperationException("restart_confirmation_required");
        if (maintenance.GetBoolean() && mode.GetString() == "inform")
            throw new InvalidOperationException("restart_parameters_invalid");
    }

    private static bool IsWithinWindow(JsonElement p)
    {
        try
        {
            TimeZoneInfo zone = TimeZoneInfo.FindSystemTimeZoneById(ReadString(p, "timezone"));
            TimeSpan start = TimeSpan.ParseExact(ReadString(p, "window_start"), @"hh\:mm", CultureInfo.InvariantCulture);
            TimeSpan end = TimeSpan.ParseExact(ReadString(p, "window_end"), @"hh\:mm", CultureInfo.InvariantCulture);
            TimeSpan local = TimeZoneInfo.ConvertTime(DateTimeOffset.UtcNow, zone).TimeOfDay;
            return start < end ? local >= start && local < end : local >= start || local < end;
        }
        catch { return false; }
    }

    private static bool ReadIntValid(JsonElement p, string key, int min, int max)
        => p.TryGetProperty(key, out JsonElement value) && value.TryGetInt32(out int number) && number >= min && number <= max;
    private static int ReadInt(JsonElement p, string key) => p.GetProperty(key).GetInt32();
    private static string ReadString(JsonElement p, string key) => p.GetProperty(key).GetString() ?? "";
}

internal sealed class WindowsRestartNative : IWindowsRestartNative
{
    private const int WtsActive = 0, WtsConnected = 1, WtsDisconnected = 4;
    private const int WtsSessionInfoEx = 25;
    private const int SessionLocked = 0, SessionUnlocked = 1;
    private const int MbOk = 0x00000000, MbYesNo = 0x00000004, MbIconWarning = 0x00000030;
    private const int IdYes = 6, IdNo = 7, IdOk = 1;
    private const uint ShutdownReboot = 0x00000002, ShutdownGraceOverride = 0x00000020;
    private const uint ReasonPlanned = 0x80000000, ReasonMaintenance = 0x00000001;

    [StructLayout(LayoutKind.Sequential)]
    private struct WtsSessionInfo { public int SessionId; public IntPtr WinStationName; public int State; }

    public Dictionary<string, object?> ReadRebootEvidence(string machineId)
    {
        var sources = new List<Dictionary<string, object?>>();
        AddRegistrySource(sources, "cbs", @"SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending");
        AddRegistrySource(sources, "windows_update_registry", @"SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired");
        AddRegistryValueSource(sources, "pending_file_rename_operations", @"SYSTEM\CurrentControlSet\Control\Session Manager", "PendingFileRenameOperations");
        AddWuaSource(sources);
        string state = ResolveRebootState(sources.Select(row => row["state"]?.ToString()));
        DateTimeOffset boot = DateTimeOffset.UtcNow - TimeSpan.FromMilliseconds(Environment.TickCount64);
        return new Dictionary<string, object?>
        {
            ["state"] = state, ["machine_id"] = machineId, ["sources"] = sources,
            ["last_boot_time"] = boot, ["uptime_seconds"] = (int)Math.Max(0, Environment.TickCount64 / 1000)
        };
    }

    internal static string ResolveRebootState(IEnumerable<string?> sourceStates)
    {
        string?[] states = sourceStates.ToArray();
        if (states.Length == 0) return "indeterminate";
        if (states.Any(value => value == "pending")) return "pending";
        return states.All(value => value == "not_pending") ? "not_pending" : "indeterminate";
    }

    private static void AddRegistrySource(List<Dictionary<string, object?>> sources, string source, string path)
    {
        try
        {
            using RegistryKey root = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64);
            using RegistryKey? key = root.OpenSubKey(path, false);
            sources.Add(Source(source, key is null ? "not_pending" : "pending", "registry_read_succeeded"));
        }
        catch (Exception error) { sources.Add(Source(source, "indeterminate", ErrorCode(error))); }
    }

    private static void AddRegistryValueSource(List<Dictionary<string, object?>> sources, string source, string path, string value)
    {
        try
        {
            using RegistryKey root = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64);
            using RegistryKey? key = root.OpenSubKey(path, false);
            if (key is null) { sources.Add(Source(source, "indeterminate", "registry_key_unavailable")); return; }
            object? pendingValue = key.GetValue(value);
            bool pending = pendingValue switch
            {
                string text => !string.IsNullOrWhiteSpace(text),
                string[] rows => rows.Any(row => !string.IsNullOrWhiteSpace(row)),
                null => false,
                _ => true
            };
            sources.Add(Source(source, pending ? "pending" : "not_pending", "registry_read_succeeded"));
        }
        catch (Exception error) { sources.Add(Source(source, "indeterminate", ErrorCode(error))); }
    }

    private static void AddWuaSource(List<Dictionary<string, object?>> sources)
    {
        object? systemInfo = null;
        try
        {
            Type type = Type.GetTypeFromProgID("Microsoft.Update.SystemInfo")
                ?? throw new InvalidOperationException("wua_system_info_unavailable");
            systemInfo = Activator.CreateInstance(type) ?? throw new InvalidOperationException("wua_system_info_unavailable");
            bool pending = Convert.ToBoolean(type.InvokeMember("RebootRequired",
                System.Reflection.BindingFlags.GetProperty, null, systemInfo, null), CultureInfo.InvariantCulture);
            sources.Add(Source("windows_update_agent", pending ? "pending" : "not_pending", "wua_read_succeeded"));
        }
        catch (Exception error) { sources.Add(Source("windows_update_agent", "indeterminate", ErrorCode(error))); }
        finally { if (systemInfo is not null && Marshal.IsComObject(systemInfo)) Marshal.FinalReleaseComObject(systemInfo); }
    }

    private static Dictionary<string, object?> Source(string name, string state, string reason)
        => new() { ["source"] = name, ["state"] = state, ["reason"] = reason,
                   ["checked_at"] = DateTimeOffset.UtcNow };
    private static string ErrorCode(Exception error) => error.HResult.ToString("X8", CultureInfo.InvariantCulture);

    public Dictionary<string, object?> ReadSessions()
    {
        if (!WTSEnumerateSessions(IntPtr.Zero, 0, 1, out IntPtr buffer, out int count))
            return new() { ["state"] = "indeterminate", ["logged_on_count"] = 0, ["sessions"] = Array.Empty<object>() };
        try
        {
            var rows = new List<Dictionary<string, object?>>();
            int size = Marshal.SizeOf<WtsSessionInfo>();
            for (int index = 0; index < count; index++)
            {
                WtsSessionInfo item = Marshal.PtrToStructure<WtsSessionInfo>(IntPtr.Add(buffer, index * size));
                if (item.SessionId <= 0) continue;
                string user = QueryWtsString(item.SessionId, 5);
                if (string.IsNullOrWhiteSpace(user))
                {
                    rows.Add(new() { ["session_id"] = item.SessionId, ["state"] = "unknown" });
                    continue;
                }
                string state = item.State switch
                {
                    WtsActive => IsLocked(item.SessionId) switch { true => "locked", false => "active", null => "unknown" },
                    WtsConnected => "connected", WtsDisconnected => "disconnected", _ => "unknown"
                };
                rows.Add(new() { ["session_id"] = item.SessionId, ["state"] = state });
            }
            bool known = rows.All(item => item["state"]?.ToString() != "unknown");
            return new() { ["state"] = known ? "known" : "indeterminate",
                ["logged_on_count"] = rows.Count, ["sessions"] = rows };
        }
        finally { WTSFreeMemory(buffer); }
    }

    private static bool? IsLocked(int sessionId)
    {
        if (!WTSQuerySessionInformation(IntPtr.Zero, sessionId, WtsSessionInfoEx, out IntPtr data, out int bytes) || bytes < 16)
            return null;
        try
        {
            // WTSINFOEX.Level followed by WTSINFOEX_LEVEL1.SessionId, SessionState and SessionFlags.
            int flags = Marshal.ReadInt32(data, 12);
            return flags switch { SessionLocked => true, SessionUnlocked => false, _ => null };
        }
        finally { WTSFreeMemory(data); }
    }

    private static string QueryWtsString(int sessionId, int infoClass)
    {
        if (!WTSQuerySessionInformation(IntPtr.Zero, sessionId, infoClass, out IntPtr data, out _)) return "";
        try { return Marshal.PtrToStringUni(data) ?? ""; }
        finally { WTSFreeMemory(data); }
    }

    public Dictionary<string, object?> Notify(string mode, int timeoutSeconds, string message)
    {
        Dictionary<string, object?> state = ReadSessions();
        if (state["state"]?.ToString() != "known" || state["sessions"] is not List<Dictionary<string, object?>> sessions || sessions.Count == 0)
            return new() { ["delivery"] = "unknown", ["decision"] = "no_response", ["sessions"] = state.GetValueOrDefault("sessions") ?? Array.Empty<object>() };
        bool deferChoice = mode == "notify_defer";
        var results = new List<Dictionary<string, object?>>();
        foreach (Dictionary<string, object?> session in sessions)
        {
            if (!Equals(session.GetValueOrDefault("state"), "active"))
            {
                results.Add(new() { ["session_id"] = session["session_id"],
                    ["state"] = session["state"], ["delivery"] = "unknown", ["decision"] = "no_response" });
                continue;
            }
            int sessionId = Convert.ToInt32(session["session_id"], CultureInfo.InvariantCulture);
            string prompt = deferChoice ? message + "\r\n\r\nSim: reiniciar agora. Nao: adiar conforme a politica." : message;
            const string title = "NightOwl - reinicializacao autorizada";
            bool ok = WTSSendMessage(IntPtr.Zero, sessionId, title, title.Length,
                prompt, prompt.Length, deferChoice ? MbYesNo | MbIconWarning : MbOk | MbIconWarning,
                (uint)Math.Clamp(timeoutSeconds, 5, 3600), true, out int response);
            string decision = !ok ? "no_response" : deferChoice ? response switch
            { IdYes => "restart", IdNo => "defer", _ => "no_response" } : response == IdOk ? "restart" : "no_response";
            results.Add(new() { ["session_id"] = sessionId, ["state"] = session["state"],
                ["delivery"] = ok ? "delivered" : "failed", ["decision"] = decision });
        }
        bool delivered = results.Count > 0 && results.All(item => item["delivery"]?.ToString() == "delivered");
        string finalDecision = results.Any(item => item["decision"]?.ToString() == "defer") ? "defer"
            : delivered && results.All(item => item["decision"]?.ToString() == "restart") ? "restart" : "no_response";
        return new() { ["delivery"] = delivered ? "delivered" : "partial",
            ["decision"] = finalDecision, ["sessions"] = results };
    }

    public (bool Success, int ErrorCode) RequestRestart(string message, int graceMinutes)
    {
        bool success = InitiateSystemShutdownEx(null, message, (uint)Math.Clamp(graceMinutes * 60, 300, 3600),
            false, true, ReasonPlanned | ReasonMaintenance);
        return (success, success ? 0 : Marshal.GetLastWin32Error());
    }

    [DllImport("wtsapi32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern bool WTSEnumerateSessions(IntPtr server, int reserved, int version, out IntPtr sessions, out int count);
    [DllImport("wtsapi32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern bool WTSQuerySessionInformation(IntPtr server, int sessionId, int infoClass, out IntPtr buffer, out int bytesReturned);
    [DllImport("wtsapi32.dll")]
    private static extern void WTSFreeMemory(IntPtr memory);
    [DllImport("wtsapi32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern bool WTSSendMessage(IntPtr server, int sessionId, string title, int titleLength,
        string message, int messageLength, int style, uint timeout, bool wait, out int response);
    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true, EntryPoint = "InitiateSystemShutdownExW")]
    private static extern bool InitiateSystemShutdownEx(string? machineName, string message, uint timeout,
        bool forceAppsClosed, bool rebootAfterShutdown, uint reason);
}
