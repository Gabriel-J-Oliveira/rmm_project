using System.Text.Json.Serialization;
using System.Text.Json;
using NightOwl.Agent.Shared;

namespace NightOwl.Agent.Windows.Models;

public sealed class AgentConfig
{
    [JsonPropertyName("agentToken")]
    public string AgentToken { get; set; } = "";

    [JsonPropertyName("jobSignalSeconds")]
    public int JobSignalSeconds { get; set; } = 2;

    [JsonPropertyName("softwareInstallEnabled")]
    public bool SoftwareInstallEnabled { get; set; }
    [JsonPropertyName("softwareCatalogSha256")]
    public string SoftwareCatalogSha256 { get; set; } = "";

    // Versioned software operations are available to compatible agents by default. Actual execution
    // still requires server authorization, an approved package/profile and trusted publisher policy.
    [JsonPropertyName("softwareMsiOperationsEnabled")]
    public bool SoftwareMsiOperationsEnabled { get; set; } = true;
    [JsonPropertyName("softwareMsiTrustedPublisherSha256")]
    public List<string> SoftwareMsiTrustedPublisherSha256 { get; set; } = new();
    [JsonPropertyName("softwareMsiMaxArtifactBytes")]
    public long SoftwareMsiMaxArtifactBytes { get; set; } = 1024L * 1024 * 1024;

    // EXE uses the same approved publisher policy and independent operation capabilities as MSI.
    [JsonPropertyName("softwareExeOperationsEnabled")]
    public bool SoftwareExeOperationsEnabled { get; set; } = true;

    [JsonPropertyName("machineId")]
    public string MachineId { get; set; } = "";

    [JsonPropertyName("agentVersion")]
    public string AgentVersion { get; set; } = "0.1.0.7";

    [JsonPropertyName("configMigrationVersion")]
    public int ConfigMigrationVersion { get; set; } = 1;

    [JsonPropertyName("serverBaseUrl")]
    public string ServerBaseUrl { get; set; } = "";

    [JsonPropertyName("heartbeatUrl")]
    public string HeartbeatUrl { get; set; } = "";

    [JsonPropertyName("collectUrl")]
    public string CollectUrl { get; set; } = "";

    [JsonPropertyName("telemetryUrl")]
    public string TelemetryUrl { get; set; } = "";

    [JsonPropertyName("telemetryEnabled")]
    public bool TelemetryEnabled { get; set; } = true;

    [JsonPropertyName("telemetryMode")]
    public string TelemetryMode { get; set; } = "continuous";
    [JsonPropertyName("telemetryWindowMaxBytes")]
    public long TelemetryWindowMaxBytes { get; set; } = 128L * 1024 * 1024;
    [JsonPropertyName("telemetryWindowMaxAgeHours")]
    public int TelemetryWindowMaxAgeHours { get; set; } = 192;

    [JsonPropertyName("telemetrySampleSeconds")]
    public int TelemetrySampleSeconds { get; set; } = 300;

    [JsonPropertyName("telemetryFlushSeconds")]
    public int TelemetryFlushSeconds { get; set; } = 900;

    [JsonPropertyName("telemetryBufferMaxSamples")]
    public int TelemetryBufferMaxSamples { get; set; } = 2304;

    [JsonPropertyName("telemetryBufferMaxAgeHours")]
    public int TelemetryBufferMaxAgeHours { get; set; } = 192;

    [JsonPropertyName("jobsPullUrl")]
    public string JobsPullUrl { get; set; } = "";

    [JsonPropertyName("jobsResultUrl")]
    public string JobsResultUrl { get; set; } = "";

    [JsonPropertyName("intervals")]
    public AgentIntervals Intervals { get; set; } = new();

    [JsonPropertyName("logPath")]
    public string LogPath { get; set; } = NightOwlPaths.Current.AgentLogPath;

    [JsonPropertyName("statePath")]
    public string StatePath { get; set; } = NightOwlPaths.Current.StatePath;

    [JsonPropertyName("pendingResultsPath")]
    public string PendingResultsPath { get; set; } = NightOwlPaths.Current.PendingResultsDir;

    [JsonPropertyName("packagesPath")]
    public string PackagesPath { get; set; } = NightOwlPaths.Current.PackagesDir;

    [JsonPropertyName("cachePath")]
    public string CachePath { get; set; } = NightOwlPaths.Current.CacheDir;

    [JsonPropertyName("jobsPath")]
    public string JobsPath { get; set; } = NightOwlPaths.Current.StateDir;

    [JsonPropertyName("installPath")]
    public string InstallPath { get; set; } = NightOwlPaths.Current.InstallDir;

    [JsonPropertyName("allowedJobTypes")]
    public List<string> AllowedJobTypes { get; set; } = new()
    {
        "ping",
        "collect_services",
        "collect_printers",
        "collect_logs",
        "collect_disks",
        "collect_software",
        "collect_security",
        "windows_update_scan",
        "force_inventory",
        "update_agent",
        "install_software",
        "update_trusted_release_keys",
        "sync_software_publisher_policy",
        "repair_agent",
        "uninstall_agent",
        "restart_agent",
        "configure_telemetry"
    };

    [JsonIgnore]
    public string MachineIdSource { get; set; } = "";

    // Both the job type and individual action must be explicitly enabled locally.
    [JsonPropertyName("operationalActionsEnabled")]
    public bool OperationalActionsEnabled { get; set; } = false;
    [JsonPropertyName("remoteTerminalTransportEnabled")]
    public bool RemoteTerminalTransportEnabled { get; set; } = false;
    [JsonPropertyName("terminalAdministrativeAuthenticationEnabled")]
    public bool TerminalAdministrativeAuthenticationEnabled { get; set; } = false;
    [JsonPropertyName("terminalConPtyEnabled")]
    public bool TerminalConPtyEnabled { get; set; } = false;
    [JsonPropertyName("terminalServiceConsentHomologated")]
    public bool TerminalServiceConsentHomologated { get; set; } = false;
    [JsonPropertyName("terminalAuthorizedUserSid")]
    public string TerminalAuthorizedUserSid { get; set; } = "";
    [JsonPropertyName("terminalWindowsSessionId")]
    public int? TerminalWindowsSessionId { get; set; }
    [JsonPropertyName("terminalShell")]
    public string TerminalShell { get; set; } = "powershell51";
    [JsonPropertyName("allowedOperationalActions")]
    public List<string> AllowedOperationalActions { get; set; } = new();

    [JsonPropertyName("windowsUpdateInstallEnabled")]
    public bool WindowsUpdateInstallEnabled { get; set; } = false;

    [JsonPropertyName("approvedScriptsEnabled")]
    public bool ApprovedScriptsEnabled { get; set; } = false;
    [JsonPropertyName("allowedScriptVersions")]
    public List<string> AllowedScriptVersions { get; set; } = new();

    [JsonPropertyName("administrativeActionsEnabled")]
    public bool AdministrativeActionsEnabled { get; set; } = false;
    [JsonPropertyName("allowedServiceOperations")]
    public Dictionary<string, List<string>> AllowedServiceOperations { get; set; } = new();
    [JsonPropertyName("allowComputerPolicyRefresh")]
    public bool AllowComputerPolicyRefresh { get; set; } = false;

    [JsonExtensionData]
    public Dictionary<string, JsonElement> ExtensionData { get; set; } = new();

    [JsonIgnore]
    public bool HasValidToken => !IsPlaceholderToken(AgentToken);

    public static bool IsPlaceholderToken(string? token)
    {
        string value = (token ?? "").Trim();
        return string.IsNullOrWhiteSpace(value)
            || value.Equals("COLE_O_TOKEN_DO_ENDPOINT_AQUI", StringComparison.OrdinalIgnoreCase)
            || value.Equals("TOKEN", StringComparison.OrdinalIgnoreCase)
            || value.Equals("PLACEHOLDER", StringComparison.OrdinalIgnoreCase)
            || value.Contains("COLE_", StringComparison.OrdinalIgnoreCase);
    }
}

public sealed class AgentIntervals
{
    [JsonPropertyName("heartbeatSeconds")]
    public int HeartbeatSeconds { get; set; } = 300;

    [JsonPropertyName("collectSeconds")]
    public int CollectSeconds { get; set; } = 3600;

    [JsonPropertyName("jobsSeconds")]
    public int JobsSeconds { get; set; } = 45;
}

public sealed class AgentState
{
    [JsonPropertyName("machine_id")]
    public string MachineId { get; set; } = "";

    [JsonPropertyName("machineId")]
    public string MachineIdCamel
    {
        get => MachineId;
        set => MachineId = value;
    }

    [JsonPropertyName("lastHeartbeatAt")]
    public DateTimeOffset? LastHeartbeatAt { get; set; }

    [JsonPropertyName("lastCollectionAt")]
    public DateTimeOffset? LastCollectionAt { get; set; }

    [JsonPropertyName("lastBasicInventoryAt")]
    public DateTimeOffset? LastBasicInventoryAt { get; set; }
    [JsonPropertyName("lastDetailedHardwareAt")]
    public DateTimeOffset? LastDetailedHardwareAt { get; set; }
    [JsonPropertyName("lastVolumesAt")]
    public DateTimeOffset? LastVolumesAt { get; set; }
    [JsonPropertyName("lastNetworkInventoryAt")]
    public DateTimeOffset? LastNetworkInventoryAt { get; set; }
    [JsonPropertyName("lastAncillaryInventoryAt")]
    public DateTimeOffset? LastAncillaryInventoryAt { get; set; }

    [JsonPropertyName("lastJobPullAt")]
    public DateTimeOffset? LastJobPullAt { get; set; }

    [JsonPropertyName("recentJobIds")]
    public List<string> RecentJobIds { get; set; } = new();

    [JsonPropertyName("install_status")]
    public string InstallStatus { get; set; } = "";

    [JsonPropertyName("installed_at")]
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public DateTimeOffset? InstalledAt { get; set; }

    [JsonPropertyName("uninstalled_at")]
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public DateTimeOffset? UninstalledAt { get; set; }

    [JsonExtensionData]
    public Dictionary<string, JsonElement> ExtensionData { get; set; } = new();

    public void RememberJob(string jobId)
    {
        if (string.IsNullOrWhiteSpace(jobId) || RecentJobIds.Contains(jobId))
        {
            return;
        }

        RecentJobIds.Insert(0, jobId);
        if (RecentJobIds.Count > 200)
        {
            RecentJobIds = RecentJobIds.Take(200).ToList();
        }
    }
}
