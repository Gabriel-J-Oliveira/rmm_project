using Microsoft.Win32;
using System.ServiceProcess;

namespace NightOwl.Agent.Updater;

internal enum AgentServiceHealthStatus
{
    Healthy,
    Started,
    UpdateInProgress,
    ServiceMissing,
    ServiceDisabled,
    ServiceBindingMismatch,
    ServiceStateUnknown,
    StartFailed
}

internal sealed record AgentServiceHealthResult(AgentServiceHealthStatus Status, string Reason, bool ServiceRunning);

internal interface IAgentServiceControl
{
    bool IsInstalled { get; }
    bool IsDisabled { get; }
    bool IsExpectedBinary { get; }
    string State { get; }
    void Start();
    bool WaitUntilRunning(TimeSpan timeout);
}

internal static class AgentServiceHealthCheck
{
    internal static AgentServiceHealthResult Run(bool updateInProgress, IAgentServiceControl service)
    {
        if (updateInProgress)
            return new(AgentServiceHealthStatus.UpdateInProgress, "update_state_active", false);
        if (!service.IsInstalled)
            return new(AgentServiceHealthStatus.ServiceMissing, "service_not_installed", false);
        if (!service.IsExpectedBinary)
            return new(AgentServiceHealthStatus.ServiceBindingMismatch, "service_binary_binding_mismatch", false);
        if (service.IsDisabled)
            return new(AgentServiceHealthStatus.ServiceDisabled, "service_disabled_by_policy", false);

        string state = service.State;
        if (state.Equals("Running", StringComparison.OrdinalIgnoreCase))
            return new(AgentServiceHealthStatus.Healthy, "service_running_local_only", true);
        if (!state.Equals("Stopped", StringComparison.OrdinalIgnoreCase))
            return new(AgentServiceHealthStatus.ServiceStateUnknown, "service_not_stopped_or_running", false);

        try
        {
            service.Start();
            return service.WaitUntilRunning(TimeSpan.FromSeconds(45))
                ? new(AgentServiceHealthStatus.Started, "service_started_local_only", true)
                : new(AgentServiceHealthStatus.StartFailed, "service_start_timeout", false);
        }
        catch (Exception ex) when (ex is InvalidOperationException or System.ComponentModel.Win32Exception or System.TimeoutException
            || ex.GetType().FullName == "System.ServiceProcess.TimeoutException")
        {
            return new(AgentServiceHealthStatus.StartFailed, "service_start_failed", false);
        }
    }
}

internal sealed class WindowsAgentServiceControl : IAgentServiceControl, IDisposable
{
    private readonly string _serviceName;
    private readonly string _expectedExecutable;
    private ServiceController? _service;

    internal WindowsAgentServiceControl(string serviceName, string expectedExecutable)
    {
        _serviceName = serviceName;
        _expectedExecutable = Path.GetFullPath(expectedExecutable);
        try
        {
            _service = new ServiceController(serviceName);
            _ = _service.Status;
            IsInstalled = true;
        }
        catch (InvalidOperationException)
        {
            _service?.Dispose();
            _service = null;
            IsInstalled = false;
        }
    }

    public bool IsInstalled { get; }

    public bool IsDisabled
    {
        get
        {
            using RegistryKey? key = Registry.LocalMachine.OpenSubKey($@"SYSTEM\CurrentControlSet\Services\{_serviceName}", writable: false);
            return key is null || Convert.ToInt32(key.GetValue("Start", 4), System.Globalization.CultureInfo.InvariantCulture) == 4;
        }
    }

    public bool IsExpectedBinary
    {
        get
        {
            using RegistryKey? key = Registry.LocalMachine.OpenSubKey($@"SYSTEM\CurrentControlSet\Services\{_serviceName}", writable: false);
            string imagePath = Environment.ExpandEnvironmentVariables(key?.GetValue("ImagePath") as string ?? "");
            string expected = "\"" + _expectedExecutable + "\"";
            return File.Exists(_expectedExecutable)
                && imagePath.StartsWith(expected, StringComparison.OrdinalIgnoreCase);
        }
    }

    public string State => _service?.Status.ToString() ?? "NotInstalled";
    public void Start() => (_service ?? throw new InvalidOperationException("Service is not installed.")).Start();
    public bool WaitUntilRunning(TimeSpan timeout)
    {
        ServiceController service = _service ?? throw new InvalidOperationException("Service is not installed.");
        service.WaitForStatus(ServiceControllerStatus.Running, timeout);
        return service.Status == ServiceControllerStatus.Running;
    }

    public void Dispose() => _service?.Dispose();
}
