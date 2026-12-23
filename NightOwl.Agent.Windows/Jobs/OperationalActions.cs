using System.Collections.ObjectModel;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.ServiceProcess;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using NightOwl.Agent.Windows.Models;

namespace NightOwl.Agent.Windows.Jobs;

public sealed record OperationalActionDefinition(string Id, int Version, bool RequiresAdministrator, IReadOnlyList<string> Parameters);
public sealed record PrinterProfileOperationRequest(string Operation, Guid RequestId, Guid ConfirmedEndpointId,
    string EndpointMachineId, string OperatorSnapshot, string ProfileSnapshotJson);
public sealed record OperationalActionRequest(string Id, int Version, string? ServiceName,
    PrinterProfileOperationRequest? PrinterOperation = null);

public interface IOperationalActionNative
{
    bool IsAdministrator { get; }
    void FlushDns();
    string QueryService(string name);
}

public interface IWindowsUpdateAction
{
    object Install(AgentConfig config, AgentJobRequest job, CancellationToken ct);
}

public interface IPrinterProfileOperationAction
{
    object Execute(AgentConfig config, AgentJobRequest job, PrinterProfileOperationRequest request, CancellationToken ct);
}

public interface IDiskCleanupAction
{
    object Execute(AgentConfig config, AgentJobRequest job, CancellationToken ct);
}

/// <summary>Closed native actions. No executable, script, or command is accepted.</summary>
public sealed class OperationalActions
{
    public const int MaxTimeoutSeconds = 15;
    public const int MaxGpUpdateTimeoutSeconds = 600;
    public const int MaxPrinterOperationTimeoutSeconds = 120;
    public const int MaxWindowsUpdateTimeoutSeconds = 14400;
    public const int MaxWindowsRestartTimeoutSeconds = 3900;
    public static IReadOnlyDictionary<string, OperationalActionDefinition> Catalog { get; } =
        new ReadOnlyDictionary<string, OperationalActionDefinition>(new Dictionary<string, OperationalActionDefinition>(StringComparer.Ordinal)
        {
            ["flush_dns"] = new("flush_dns", 1, true, Array.Empty<string>()),
            ["query_service"] = new("query_service", 1, false, Array.AsReadOnly(new[] { "service_name" })),
            ["windows_update_install"] = new("windows_update_install", 1, true,
                Array.AsReadOnly(new[] { "preview_job_id", "selected_updates", "confirm_install", "reboot_behavior" })),
            ["printer_profile_operation"] = new("printer_profile_operation", 2, true,
                Array.AsReadOnly(new[] { "operation", "request_id", "confirmed_endpoint_id", "profile_snapshot_json", "endpoint_machine_id", "operator_snapshot" })),
            ["disk_cleanup"] = new("disk_cleanup", 1, true,
                Array.AsReadOnly(new[] { "mode", "categories", "min_age_days", "max_bytes", "volume",
                    "preview_job_id", "preview_sha256", "items", "confirm_cleanup" })),
            ["windows_restart"] = new("windows_restart", 1, true,
                Array.AsReadOnly(new[] { "mode", "reason", "maintenance_authorized", "notice_minutes",
                    "defer_minutes", "max_deferrals", "window_start", "window_end", "timezone", "confirm_restart" })),
            ["run_approved_script"] = new("run_approved_script", 1, false, Array.AsReadOnly(new[] { "script_id", "script_version", "sha256", "parameters" })),
            ["start_service"] = new("start_service", 1, true, Array.AsReadOnly(new[] { "service_name" })),
            ["stop_service"] = new("stop_service", 1, true, Array.AsReadOnly(new[] { "service_name" })),
            ["restart_service"] = new("restart_service", 1, true, Array.AsReadOnly(new[] { "service_name" })),
            ["gpupdate"] = new("gpupdate", 1, true, Array.Empty<string>()),
            ["create_local_user"] = new("create_local_user", 1, true, Array.AsReadOnly(new[] { "user_name", "secret_reference" })),
            ["set_local_user_enabled"] = new("set_local_user_enabled", 1, true, Array.AsReadOnly(new[] { "user_name", "account_sid", "enabled" })),
            ["reset_local_password"] = new("reset_local_password", 1, true, Array.AsReadOnly(new[] { "user_name", "account_sid", "secret_reference" }))
        });
    private readonly IOperationalActionNative _native;
    private readonly AdministrativeActions _administrative;
    private readonly IWindowsUpdateAction _windowsUpdate;
    private readonly IPrinterProfileOperationAction _printerOperation;
    private readonly IDiskCleanupAction _diskCleanup;
    private readonly IWindowsRestartAction _restart;
    public OperationalActions(IOperationalActionNative? native = null, AdministrativeActions? administrative = null,
        IWindowsUpdateAction? windowsUpdate = null, IPrinterProfileOperationAction? printerOperation = null,
        IDiskCleanupAction? diskCleanup = null, IWindowsRestartAction? restart = null)
    {
        _native = native ?? new WindowsOperationalActionNative();
        _administrative = administrative ?? new AdministrativeActions();
        _windowsUpdate = windowsUpdate ?? new WindowsUpdateAgent();
        _printerOperation = printerOperation ?? new PrinterProfileOperationAgent();
        _diskCleanup = diskCleanup ?? new DiskCleanupAgent();
        _restart = restart ?? new WindowsRestartAgent();
    }

    public static OperationalActionRequest Validate(AgentConfig config, AgentJobRequest job)
    {
        JsonElement p = JsonSerializer.SerializeToElement(job.Payload);
        bool hasPolicyContext = p.ValueKind == JsonValueKind.Object && p.TryGetProperty("policy_context", out _);
        bool hasRestartContext = p.ValueKind == JsonValueKind.Object && p.TryGetProperty("restart_context", out _);
        if (p.ValueKind != JsonValueKind.Object || p.EnumerateObject().Count() != (hasPolicyContext && hasRestartContext ? 5 : hasPolicyContext || hasRestartContext ? 4 : 3) ||
            !p.TryGetProperty("action_id", out var id) || id.ValueKind != JsonValueKind.String ||
            !p.TryGetProperty("action_version", out var version) || version.ValueKind != JsonValueKind.Number ||
            !version.TryGetInt32(out int v) || !p.TryGetProperty("parameters", out var parameters) || parameters.ValueKind != JsonValueKind.Object)
            throw new InvalidOperationException("invalid_action_envelope");
        string action = id.GetString()!;
        bool policyAction = hasPolicyContext;
        if (hasPolicyContext && action is not ("windows_update_install" or "disk_cleanup" or "windows_restart" or "run_approved_script"))
            throw new InvalidOperationException("invalid_action_envelope");
        if (hasRestartContext && action != "windows_restart")
            throw new InvalidOperationException("invalid_action_envelope");
        if (!Catalog.TryGetValue(action, out var definition)) throw new InvalidOperationException("unknown_action");
        if (v != definition.Version) throw new InvalidOperationException("unsupported_action_version");
        if (policyAction && (!config.OperationalActionsEnabled || !config.AllowedOperationalActions.Contains(action, StringComparer.Ordinal)))
            throw new InvalidOperationException("action_not_authorized");
        if (action == "windows_update_install" && !config.WindowsUpdateInstallEnabled)
            throw new InvalidOperationException("windows_update_install_disabled");
        if (hasPolicyContext) WindowsUpdateAgent.ValidatePolicyContext(job.Payload);
        string[] parameterNames = parameters.EnumerateObject().Select(x => x.Name).Order().ToArray();
        if (action == "disk_cleanup")
        {
            string mode = parameters.TryGetProperty("mode", out JsonElement modeValue) && modeValue.ValueKind == JsonValueKind.String
                ? modeValue.GetString() ?? "" : "";
            string[] expected = mode switch
            {
                "preview" or "policy" => new[] { "categories", "max_bytes", "min_age_days", "mode", "volume" },
                "execute" => new[] { "categories", "confirm_cleanup", "items", "max_bytes", "min_age_days",
                    "mode", "preview_job_id", "preview_sha256", "volume" },
                _ => Array.Empty<string>()
            };
            if (expected.Length == 0 || !parameterNames.SequenceEqual(expected)
                || (mode == "policy") != hasPolicyContext)
                throw new InvalidOperationException("invalid_disk_cleanup_parameters");
            DiskCleanupAgent.ValidateParameters(config, job, parameters, mode);
        }
        if (action == "windows_restart")
        {
            if (!hasRestartContext || !parameterNames.SequenceEqual(definition.Parameters.Order()))
                throw new InvalidOperationException("restart_context_invalid");
            WindowsRestartAgent.ValidateEnvelope(config, job, p, hasPolicyContext);
        }
        bool categoryPolicy = action == "windows_update_install" && hasPolicyContext &&
            parameterNames.SequenceEqual(new[] { "categories", "reboot_behavior", "selection_mode" });
        if (action != "disk_cleanup" && action != "run_approved_script" && !categoryPolicy && !parameterNames.SequenceEqual(definition.Parameters.Order()))
            throw new InvalidOperationException("invalid_action_parameters");
        string? name = null;
        if (action == "query_service")
        {
            var field = parameters.GetProperty("service_name");
            if (field.ValueKind != JsonValueKind.String || !Regex.IsMatch(field.GetString()!, @"\A[A-Za-z0-9_.-]{1,256}\z", RegexOptions.CultureInvariant))
                throw new InvalidOperationException("invalid_service_name");
            name = field.GetString();
        }
        if (action == "run_approved_script")
        {
            if (hasPolicyContext) WindowsUpdateAgent.ValidatePolicyContext(job.Payload);
            ApprovedScripts.Validate(config, parameters);
        }
        if (AdministrativeActions.Contains(action)) AdministrativeActions.Validate(config, action, parameters);
        PrinterProfileOperationRequest? printer = null;
        if (action == "printer_profile_operation") printer = ValidatePrinterOperation(config, job, parameters);
        return new(action, v, name, printer);
    }

    private static PrinterProfileOperationRequest ValidatePrinterOperation(AgentConfig config, AgentJobRequest job, JsonElement parameters)
    {
        string operation = ReadString(parameters, "operation");
        if (operation is not ("install" or "update" or "repair" or "remove" or "verify"))
            throw new InvalidOperationException("printer_operation_invalid");
        string requestId = ReadString(parameters, "request_id");
        string endpointId = ReadString(parameters, "confirmed_endpoint_id");
        string machineId = ReadString(parameters, "endpoint_machine_id");
        string operatorSnapshot = ReadString(parameters, "operator_snapshot");
        string snapshotJson = ReadString(parameters, "profile_snapshot_json");
        if (!Guid.TryParseExact(requestId, "D", out Guid requestGuid) || requestGuid.ToString("D") != requestId ||
            !Guid.TryParseExact(endpointId, "D", out Guid endpointGuid) || endpointGuid.ToString("D") != endpointId ||
            !Guid.TryParse(job.CorrelationId, out Guid jobCorrelation) || jobCorrelation != requestGuid ||
            string.IsNullOrWhiteSpace(operatorSnapshot) || operatorSnapshot.Length > 150 ||
            !string.Equals(machineId, config.MachineId, StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException("printer_operation_identity_invalid");
        if (Encoding.UTF8.GetByteCount(snapshotJson) > 16384)
            throw new InvalidOperationException("printer_operation_snapshot_invalid");
        using JsonDocument snapshot = JsonDocument.Parse(snapshotJson);
        JsonElement root = snapshot.RootElement;
        if (root.ValueKind != JsonValueKind.Object || root.EnumerateObject().Select(x => x.Name).Order()
                .SequenceEqual(new[] { "configuration", "configuration_sha256", "profile_id", "revision" }.Order()) is false ||
            !Guid.TryParseExact(root.GetProperty("profile_id").GetString(), "D", out _) ||
            !root.GetProperty("revision").TryGetInt32(out int revision) || revision < 1 ||
            !Regex.IsMatch(root.GetProperty("configuration_sha256").GetString() ?? "", @"\A[0-9a-f]{64}\z", RegexOptions.CultureInvariant))
            throw new InvalidOperationException("printer_operation_snapshot_invalid");
        JsonElement configuration = root.GetProperty("configuration");
        if (configuration.ValueKind != JsonValueKind.Object || !configuration.TryGetProperty("schema_version", out var schema) ||
            schema.ValueKind != JsonValueKind.Number || !schema.TryGetInt32(out int schemaVersion) || schemaVersion != 2 ||
            !configuration.TryGetProperty("connection", out var connection) || connection.ValueKind != JsonValueKind.Object ||
            !configuration.TryGetProperty("driver", out var driver) || driver.ValueKind != JsonValueKind.Object ||
            !connection.TryGetProperty("scope", out var scope) || scope.GetString() != "machine")
            throw new InvalidOperationException("printer_operation_profile_unsupported");
        string connectionType = connection.GetProperty("type").GetString() ?? "";
        string strategy = driver.GetProperty("strategy").GetString() ?? "";
        if (connectionType is not ("shared_unc" or "tcp_ip") || strategy == "approved_package" ||
            (connectionType == "shared_unc" && strategy is not ("server_managed" or "preinstalled")) ||
            (connectionType == "tcp_ip" && strategy != "preinstalled"))
            throw new InvalidOperationException("printer_operation_profile_unsupported");
        return new(operation, requestGuid, endpointGuid, machineId, operatorSnapshot, snapshotJson);
    }

    private static string ReadString(JsonElement value, string name) =>
        value.TryGetProperty(name, out JsonElement field) && field.ValueKind == JsonValueKind.String
            ? field.GetString()! : throw new InvalidOperationException("printer_operation_invalid");

    public static IEnumerable<string> Capabilities(AgentConfig config)
    {
        if (!config.AllowedJobTypes.Contains("operational_action", StringComparer.Ordinal)) return Array.Empty<string>();
        var manuallyAvailable = new HashSet<string>(StringComparer.Ordinal)
        { "flush_dns", "query_service", "start_service", "stop_service", "restart_service", "gpupdate", "run_approved_script" };
        var ids = Catalog.Values.Where(x => manuallyAvailable.Contains(x.Id) ||
                config.OperationalActionsEnabled && config.AllowedOperationalActions.Contains(x.Id, StringComparer.Ordinal))
            .Where(x => x.Id != "run_approved_script" || ApprovedScripts.Capabilities(config).Any())
            .Where(x => !AdministrativeActions.Contains(x.Id) || AdministrativeActions.CanAdvertise(config, x.Id))
            .Where(x => x.Id != "printer_profile_operation" || PrinterProfileOperationAgent.CanAdvertise(config))
            .Select(x => x.Id == "windows_update_install" ? "windows_update_install:1"
                : x.Id == "disk_cleanup" ? "disk_cleanup:1"
                : x.Id == "windows_restart" ? "windows_restart:1" : $"operational_action:{x.Id}:{x.Version}")
            .Where(capability => capability != "windows_update_install:1" || config.WindowsUpdateInstallEnabled);
        return ids.Concat(ApprovedScripts.Capabilities(config));
    }

    public object Execute(AgentConfig config, AgentJobRequest job, CancellationToken ct)
    {
        var request = Validate(config, job);
        if (AdministrativeActions.Contains(request.Id)) return _administrative.Execute(config, job, ct);
        if (request.Id == "windows_update_install") return _windowsUpdate.Install(config, job, ct);
        if (request.Id == "windows_restart") return _restart.Execute(config, job, ct);
        if (request.Id == "printer_profile_operation")
            return _printerOperation.Execute(config, job, request.PrinterOperation ?? throw new InvalidOperationException("printer_operation_invalid"), ct);
        if (request.Id == "disk_cleanup")
        {
            if (!_native.IsAdministrator) throw new InvalidOperationException("action_admin_required");
            return _diskCleanup.Execute(config, job, ct);
        }
        if (request.Id == "run_approved_script") throw new InvalidOperationException("script_requires_async_executor");
        ct.ThrowIfCancellationRequested();
        try
        {
            if (Catalog[request.Id].RequiresAdministrator && !_native.IsAdministrator)
                throw new InvalidOperationException("action_admin_required");
            if (request.Id == "flush_dns")
            {
                _native.FlushDns();
                ct.ThrowIfCancellationRequested();
                return new { schema_version = 1, action_id = request.Id, action_version = request.Version, success = true };
            }
            string state = _native.QueryService(request.ServiceName!);
            if (state is not ("Stopped" or "StartPending" or "StopPending" or "Running" or "ContinuePending" or "PausePending" or "Paused"))
                throw new InvalidOperationException("action_native_failed");
            ct.ThrowIfCancellationRequested();
            return new { schema_version = 1, action_id = request.Id, action_version = request.Version,
                success = true, service_name = request.ServiceName, state };
        }
        catch (OperationCanceledException) { throw; }
        catch (InvalidOperationException ex) when (ex.Message == "action_admin_required") { throw; }
        catch (Exception) { throw new InvalidOperationException("action_native_failed"); }
    }
}

internal sealed class WindowsOperationalActionNative : IOperationalActionNative
{
    public bool IsAdministrator
    {
        get
        {
            using WindowsIdentity identity = WindowsIdentity.GetCurrent();
            return new WindowsPrincipal(identity).IsInRole(WindowsBuiltInRole.Administrator);
        }
    }
    public void FlushDns()
    {
        if (!DnsFlushResolverCache()) throw new InvalidOperationException("action_native_failed");
    }
    public string QueryService(string name)
    {
        // Local SCM only, query status access only; no configuration/account/path disclosure.
        using ServiceController service = new(name, ".");
        return service.Status.ToString();
    }
    [DllImport("dnsapi.dll", ExactSpelling = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool DnsFlushResolverCache();
}
