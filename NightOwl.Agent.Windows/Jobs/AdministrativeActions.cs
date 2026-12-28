using System.Runtime.InteropServices;
using System.Security.Principal;
using System.ServiceProcess;
using System.Diagnostics;
using System.Text.Json;
using System.Text;
using System.Text.RegularExpressions;
using Microsoft.Win32;
using Microsoft.Win32.SafeHandles;
using NightOwl.Agent.Windows.Models;

namespace NightOwl.Agent.Windows.Jobs;

public sealed record ServiceControlOutcome(string State, bool Changed);
public sealed record ComputerPolicyRefreshOutcome(bool RequestAccepted, bool ProcessingConfirmed,
    int ProcessExitCode, string Scope, string CompletionEvidence);
public interface IAdministrativeActionNative
{
    bool IsAdministrator { get; }
    ServiceControlOutcome ControlService(string name, string action, CancellationToken ct);
    ComputerPolicyRefreshOutcome RefreshComputerPolicy(CancellationToken ct);
}

internal sealed class AdministrativeNativeFailure : InvalidOperationException
{
    private static readonly HashSet<string> Stages = new(StringComparer.Ordinal)
    {
        "service_open", "service_identity", "launch_protection_query", "service_configuration_read",
        "resource_validation", "service_state_read", "dependency_validation", "stop_request", "stop_wait",
        "start_request", "start_wait", "postcondition", "native_operation"
    };

    private AdministrativeNativeFailure(string stage, string failureCode, int? nativeErrorCode)
        : base("admin_native_outcome_unconfirmed")
    {
        Stage = Stages.Contains(stage) ? stage : "native_operation";
        FailureCode = failureCode;
        NativeErrorCode = nativeErrorCode;
    }

    internal string Stage { get; }
    internal string FailureCode { get; }
    internal int? NativeErrorCode { get; }

    internal static AdministrativeNativeFailure From(string stage, Exception error)
    {
        for (Exception? current = error; current != null; current = current.InnerException)
        {
            if (current is System.ComponentModel.Win32Exception win32)
                return new(stage, "win32_failure", win32.NativeErrorCode);
        }
        for (Exception? current = error; current != null; current = current.InnerException)
        {
            if (current is UnauthorizedAccessException) return new(stage, "access_denied", null);
            if (current is System.TimeoutException || current.GetType().FullName == "System.ServiceProcess.TimeoutException")
                return new(stage, "operation_timeout", null);
        }
        return error is InvalidOperationException
            ? new(stage, "state_or_protection_rejected", null)
            : new(stage, "native_operation_failed", null);
    }
}

public sealed class AdministrativeActions
{
    private readonly IAdministrativeActionNative _native;
    public AdministrativeActions(IAdministrativeActionNative? native = null) => _native = native ?? new WindowsAdministrativeActionNative();
    public static bool IsService(string id) => id is "start_service" or "stop_service" or "restart_service";
    public static bool IsAccount(string id) => id is "create_local_user" or "set_local_user_enabled" or "reset_local_password";
    public static bool Contains(string id) => IsService(id) || IsAccount(id) || id == "gpupdate";
    private static readonly HashSet<string> ProtectedServices = new(StringComparer.OrdinalIgnoreCase)
    {
        "RpcSs", "RpcEptMapper", "DcomLaunch", "SamSs", "EventLog", "WinDefend", "Sense", "WdNisSvc",
        "SecurityHealthService", "wscsvc", "MpsSvc", "BFE", "Winmgmt", "Schedule", "WinRM", "Netlogon",
        "Dnscache", "Dhcp", "NlaSvc", "nsi", "ProfSvc", "LSM", "UserManager", "Power", "PlugPlay",
        "EventSystem", "Appinfo", "KeyIso", "CryptSvc", "gpsvc", "TrustedInstaller", "WaaSMedicSvc",
        "wuauserv", "TermService", "RemoteRegistry"
    };
    private static readonly HashSet<string> ProtectedUsers = new(StringComparer.OrdinalIgnoreCase)
    { "administrator", "administrador", "guest", "convidado", "defaultaccount", "wdagutilityaccount", "krbtgt", "system", "localservice", "networkservice" };

    public static bool CanAdvertise(AgentConfig config, string action) =>
        action == "gpupdate" || IsService(action);

    internal static bool SafeService(string name) => Regex.IsMatch(name, @"\A[A-Za-z0-9_.-]{1,128}\z", RegexOptions.CultureInvariant) &&
        !ProtectedServices.Contains(name) && !name.StartsWith("NightOwl", StringComparison.OrdinalIgnoreCase);

    internal static void Validate(AgentConfig config, string action, JsonElement parameters)
    {
        if (IsService(action))
        {
            var field = parameters.GetProperty("service_name");
            if (field.ValueKind != JsonValueKind.String || !SafeService(field.GetString()!)) throw new InvalidOperationException("protected_or_invalid_service");
        }
        else if (action != "gpupdate")
        {
            var name = parameters.GetProperty("user_name");
            if (name.ValueKind != JsonValueKind.String || !Regex.IsMatch(name.GetString()!, @"\A[A-Za-z][A-Za-z0-9_-]{0,19}\z") || ProtectedUsers.Contains(name.GetString()!))
                throw new InvalidOperationException("protected_or_invalid_local_account");
            if (parameters.TryGetProperty("account_sid", out var sid))
            {
                if (sid.ValueKind != JsonValueKind.String || !Regex.IsMatch(sid.GetString()!, @"\AS-1-5-21-(?:[0-9]{1,10}-){3}[0-9]{1,10}\z") ||
                    sid.GetString()!.Split('-').Skip(4).Any(part => !uint.TryParse(part, out _)) ||
                    !uint.TryParse(sid.GetString()!.Split('-')[^1], out uint rid) || rid <= 1000)
                    throw new InvalidOperationException("protected_or_invalid_account_sid");
            }
            if (parameters.TryGetProperty("enabled", out var enabled) && enabled.ValueKind is not (JsonValueKind.True or JsonValueKind.False))
                throw new InvalidOperationException("invalid_account_enabled");
            if (parameters.TryGetProperty("secret_reference", out var secret) && (secret.ValueKind != JsonValueKind.String ||
                    !Guid.TryParseExact(secret.GetString(), "D", out Guid reference) || reference.ToString("D") != secret.GetString()))
                throw new InvalidOperationException("invalid_secret_reference");
            throw new InvalidOperationException(action == "set_local_user_enabled" ? "local_account_isolation_unavailable" : "protected_secret_delivery_unavailable");
        }
    }

    public object Execute(AgentConfig config, AgentJobRequest job, CancellationToken ct)
    {
        string action = OperationalActions.Validate(config, job).Id;
        if (!Contains(action) || IsAccount(action)) throw new InvalidOperationException("admin_action_blocked");
        ct.ThrowIfCancellationRequested();
        try
        {
            if (!_native.IsAdministrator) throw new InvalidOperationException("action_admin_required");
            if (action == "gpupdate")
            {
                ComputerPolicyRefreshOutcome outcome = _native.RefreshComputerPolicy(ct);
                return new { schema_version = 1, action_id = action, action_version = 1, success = true,
                    request_accepted = outcome.RequestAccepted, processing_confirmed = outcome.ProcessingConfirmed,
                    process_exit_code = outcome.ProcessExitCode, scope = outcome.Scope,
                    completion_evidence = outcome.CompletionEvidence };
            }
            using var document = JsonDocument.Parse(JsonSerializer.Serialize(job.Payload));
            string name = document.RootElement.GetProperty("parameters").GetProperty("service_name").GetString()!;
            ServiceControlOutcome result = _native.ControlService(name, action, ct);
            ct.ThrowIfCancellationRequested();
            if (result.State != (action == "stop_service" ? "Stopped" : "Running")) throw new InvalidOperationException();
            return new { schema_version = 1, action_id = action, action_version = 1, success = true,
                service_name = name, state = result.State, changed = result.Changed };
        }
        catch (OperationCanceledException) { throw; }
        catch (AdministrativeNativeFailure) { throw; }
        catch (InvalidOperationException error) when (error.Message == "action_admin_required") { throw; }
        catch (Exception error) { throw AdministrativeNativeFailure.From("native_operation", error); }
    }
}

internal sealed class WindowsAdministrativeActionNative : IAdministrativeActionNative
{
    private static readonly string[] ComputerPolicyRefreshArguments = { "/target:computer", "/force", "/wait:540" };
    public bool IsAdministrator
    {
        get { using WindowsIdentity identity = WindowsIdentity.GetCurrent(); return new WindowsPrincipal(identity).IsInRole(WindowsBuiltInRole.Administrator); }
    }
    internal static ProcessStartInfo CreateComputerPolicyRefreshStartInfo() => new()
    {
        FileName = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows), "System32", "gpupdate.exe"),
        Arguments = string.Join(" ", ComputerPolicyRefreshArguments),
        UseShellExecute = false,
        CreateNoWindow = true,
        RedirectStandardOutput = false,
        RedirectStandardError = false,
        WorkingDirectory = Environment.GetFolderPath(Environment.SpecialFolder.Windows)
    };

    public ComputerPolicyRefreshOutcome RefreshComputerPolicy(CancellationToken ct)
    {
        ProcessStartInfo startInfo = CreateComputerPolicyRefreshStartInfo();
        string executable = startInfo.FileName;
        OwnedProcess.Capture capture = OwnedProcess.CaptureAsync(executable, ComputerPolicyRefreshArguments, "", 32768, ct)
            .GetAwaiter().GetResult();
        int exitCode = capture.ExitCode;
        bool completed = exitCode == 0;
        return new(true, completed, exitCode, "computer",
            completed ? "gpupdate_exit_code_zero" : "gpupdate_nonzero_exit");
    }

    public ServiceControlOutcome ControlService(string name, string action, CancellationToken ct)
    {
        string stage = "service_open";
        try
        {
            if (!AdministrativeActions.SafeService(name)) throw new InvalidOperationException();
            using ServiceController service = new(name, ".");
            stage = "service_identity";
            if (!service.ServiceName.Equals(name, StringComparison.OrdinalIgnoreCase)) throw new InvalidOperationException();
            // Windows System32 own-process services are allowed; protected service names and launch modes remain blocked.
            stage = "launch_protection_query";
            if (!QueryServiceConfig2(service.ServiceHandle.DangerousGetHandle(), 12, out uint protection, 4, out _))
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
            stage = "service_configuration_read";
            using RegistryKey? key = Registry.LocalMachine.OpenSubKey(@"SYSTEM\CurrentControlSet\Services\" + name);
            string image = key?.GetValue("ImagePath", null, RegistryValueOptions.DoNotExpandEnvironmentNames) as string ?? "";
            stage = "resource_validation";
            ValidateResource(name, service.ServiceType, protection, image);
            stage = "service_state_read";
            var state = service.Status;
            if (state is not (ServiceControllerStatus.Running or ServiceControllerStatus.Stopped)) throw new InvalidOperationException();
            if (action == "restart_service" && state != ServiceControllerStatus.Running) throw new InvalidOperationException();
            bool changed = false;
            if (action is "stop_service" or "restart_service" && state == ServiceControllerStatus.Running)
            {
                stage = "dependency_validation";
                CheckDependencies(service.DependentServices, expectedRunning: false);
                ct.ThrowIfCancellationRequested();
                stage = "stop_request";
                service.Stop(stopDependentServices: false);
                stage = "stop_wait";
                Wait(service, ServiceControllerStatus.Stopped, ct);
                changed = true;
            }
            if (action is "start_service" or "restart_service" && service.Status == ServiceControllerStatus.Stopped)
            {
                stage = "dependency_validation";
                CheckDependencies(service.ServicesDependedOn, expectedRunning: true);
                ct.ThrowIfCancellationRequested();
                stage = "start_request";
                service.Start();
                stage = "start_wait";
                Wait(service, ServiceControllerStatus.Running, ct);
                changed = true;
            }
            stage = "postcondition";
            return new(service.Status.ToString(), changed);
        }
        catch (OperationCanceledException) { throw; }
        catch (AdministrativeNativeFailure) { throw; }
        catch (Exception error)
        {
            throw AdministrativeNativeFailure.From(stage, error);
        }
    }
    internal static void ValidateResource(string serviceName, ServiceType type, uint protection, string image)
    {
        if (!AdministrativeActions.SafeService(serviceName) || type != ServiceType.Win32OwnProcess || protection != 0)
            throw new InvalidOperationException();
        image = Environment.ExpandEnvironmentVariables(image);
        if (image.StartsWith('"') && image.EndsWith('"')) image = image[1..^1];
        else if (image.Any(char.IsWhiteSpace)) throw new InvalidOperationException();
        if (!Path.IsPathFullyQualified(image) || !Regex.IsMatch(image, @"\A[A-Za-z]:\\") || image.Contains('"') || image.Contains('%') || !image.EndsWith(".exe", StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException();
        string path = Path.GetFullPath(image), windows = Environment.GetFolderPath(Environment.SpecialFolder.Windows).TrimEnd('\\');
        if (new DriveInfo(Path.GetPathRoot(path)!).DriveType != DriveType.Fixed) throw new InvalidOperationException();
        string system32 = Path.GetFullPath(Path.Combine(windows, "System32")).TrimEnd('\\');
        bool approvedSystem32Image = path.StartsWith(system32 + "\\", StringComparison.OrdinalIgnoreCase);
        if ((path.StartsWith(windows + "\\", StringComparison.OrdinalIgnoreCase) && !approvedSystem32Image)
            || !File.Exists(path)) throw new InvalidOperationException();
        if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0) throw new InvalidOperationException();
        for (DirectoryInfo? parent = Directory.GetParent(path); parent is not null; parent = parent.Parent)
            if ((parent.Attributes & FileAttributes.ReparsePoint) != 0) throw new InvalidOperationException();
        using SafeFileHandle file = File.OpenHandle(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete);
        StringBuilder final = new(1024);
        uint length = GetFinalPathNameByHandle(file, final, (uint)final.Capacity, 0);
        if (length == 0 || length >= final.Capacity) throw new InvalidOperationException();
        string normalized = final.ToString();
        if (normalized.StartsWith(@"\\?\", StringComparison.Ordinal)) normalized = normalized[4..];
        string finalPath = Path.GetFullPath(normalized);
        if (!finalPath.Equals(path, StringComparison.OrdinalIgnoreCase)
            || (finalPath.StartsWith(windows + "\\", StringComparison.OrdinalIgnoreCase)
                && !finalPath.StartsWith(system32 + "\\", StringComparison.OrdinalIgnoreCase)))
            throw new InvalidOperationException();
    }
    private static void CheckDependencies(ServiceController[] services, bool expectedRunning)
    {
        try { if (services.Any(service => service.Status != (expectedRunning ? ServiceControllerStatus.Running : ServiceControllerStatus.Stopped))) throw new InvalidOperationException(); }
        finally { foreach (var service in services) service.Dispose(); }
    }
    private static void Wait(ServiceController service, ServiceControllerStatus expected, CancellationToken ct)
    {
        while (true)
        {
            ct.ThrowIfCancellationRequested(); service.Refresh();
            if (service.Status == expected) return;
            if (ct.WaitHandle.WaitOne(50)) ct.ThrowIfCancellationRequested();
        }
    }
    [DllImport("advapi32.dll", EntryPoint = "QueryServiceConfig2W", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool QueryServiceConfig2(nint service, uint level, out uint value, uint size, out uint needed);
    [DllImport("kernel32.dll", EntryPoint = "GetFinalPathNameByHandleW", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern uint GetFinalPathNameByHandle(SafeFileHandle file, StringBuilder path, uint length, uint flags);
}
