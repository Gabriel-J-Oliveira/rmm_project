using System.Text.Json;
using System.Text;
using System.Reflection;
using Microsoft.Win32;
using NightOwl.Agent.Shared;
using NightOwl.Agent.Windows.Models;

namespace NightOwl.Agent.Windows.Services;

public sealed class ConfigService
{
    internal const int CurrentConfigMigrationVersion = 11;
    private const string UpdateTrustedReleaseKeysJobType = "update_trusted_release_keys";
    private const string UninstallAgentJobType = "uninstall_agent";
    private const string RepairAgentJobType = "repair_agent";

    private static readonly JsonSerializerOptions JsonOptions = new(JsonSerializerDefaults.Web)
    {
        WriteIndented = true
    };

    public AgentConfig? Current { get; private set; }

    public AgentConfig Load()
    {
        NightOwlPaths paths = NightOwlPaths.Current;
        paths.Bootstrap("agent");
        string configPath = ResolveConfigPath();
        AgentConfig config;
        if (File.Exists(configPath))
        {
            string json = File.ReadAllText(configPath);
            config = DeserializeExistingConfig(json);
        }
        else
        {
            config = new AgentConfig();
            Directory.CreateDirectory(Path.GetDirectoryName(configPath) ?? ".");
            WriteConfigAtomic(configPath, config);
        }

        Normalize(config);
        ConfigMigrationResult migrationResult = ApplyConfigMigrations(config);
        config.AgentVersion = GetRunningAgentVersion(config.AgentVersion);
        MachineIdentity identity = ResolveMachineIdentity(config, configPath);
        config.MachineId = identity.MachineId;
        config.MachineIdSource = identity.Source;
        bool canonicalPersisted = PersistCanonicalConfig(configPath, config, out string persistError);
        if (migrationResult.Applied)
        {
            if (canonicalPersisted)
            {
                WriteConfigMigrationLog(migrationResult);
            }
            else
            {
                WriteConfigMigrationFailureLog(migrationResult, persistError);
            }
        }
        Directory.CreateDirectory(Path.GetDirectoryName(config.LogPath) ?? ".");
        Directory.CreateDirectory(Path.GetDirectoryName(config.StatePath) ?? ".");
        Directory.CreateDirectory(config.InstallPath);
        Directory.CreateDirectory(config.PackagesPath);
        Directory.CreateDirectory(config.CachePath);
        Directory.CreateDirectory(config.JobsPath);
        Directory.CreateDirectory(config.PendingResultsPath);
        EnsureStateMachineId(config, identity.MachineId);
        Current = config;
        return config;
    }

    private static string GetRunningAgentVersion(string fallback)
    {
        try
        {
            string? informational = typeof(ConfigService).Assembly
                .GetCustomAttribute<AssemblyInformationalVersionAttribute>()?
                .InformationalVersion;
            string version = (informational ?? typeof(ConfigService).Assembly.GetName().Version?.ToString() ?? "").Split('+')[0];
            return string.IsNullOrWhiteSpace(version) ? fallback : version;
        }
        catch
        {
            return fallback;
        }
    }

    internal static AgentConfig DeserializeExistingConfig(string json)
    {
        AgentConfig config = JsonSerializer.Deserialize<AgentConfig>(json, JsonOptions) ?? new AgentConfig();
        using JsonDocument document = JsonDocument.Parse(json);
        // A missing legacy flag is not consent to start collecting telemetry.
        bool hasTelemetryFlag = document.RootElement.ValueKind == JsonValueKind.Object &&
            document.RootElement.EnumerateObject().Any(property =>
                property.Name.Equals("telemetryEnabled", StringComparison.OrdinalIgnoreCase));
        if (!hasTelemetryFlag) config.TelemetryEnabled = false;
        if (!document.RootElement.EnumerateObject().Any(property => property.Name.Equals("telemetryMode", StringComparison.OrdinalIgnoreCase)))
            config.TelemetryMode = "legacy";
        if (document.RootElement.ValueKind == JsonValueKind.Object && !document.RootElement.EnumerateObject().Any(property =>
            property.Name.Equals("telemetryFlushSeconds", StringComparison.OrdinalIgnoreCase)))
            config.TelemetryFlushSeconds = 3600;
        return config;
    }

    private static string ResolveConfigPath()
    {
        return NightOwlPaths.Current.ResolveConfigPath();
    }

    private static void Normalize(AgentConfig config)
    {
        NightOwlPaths paths = NightOwlPaths.Current;
        config.ServerBaseUrl = (config.ServerBaseUrl ?? "").TrimEnd('/');
        if (string.IsNullOrWhiteSpace(config.ServerBaseUrl) && !string.IsNullOrWhiteSpace(config.HeartbeatUrl))
        {
            config.ServerBaseUrl = DeriveServerBaseUrl(config.HeartbeatUrl);
        }
        if (string.IsNullOrWhiteSpace(config.HeartbeatUrl))
        {
            config.HeartbeatUrl = $"{config.ServerBaseUrl}/api/agent/heartbeat/";
        }
        if (string.IsNullOrWhiteSpace(config.CollectUrl))
        {
            config.CollectUrl = $"{config.ServerBaseUrl}/api/agent/collect/";
        }
        if (string.IsNullOrWhiteSpace(config.TelemetryUrl))
        {
            config.TelemetryUrl = $"{config.ServerBaseUrl}/api/agent/telemetry/";
        }
        config.TelemetrySampleSeconds = Math.Clamp(config.TelemetrySampleSeconds, TelemetrySettings.MinimumIntervalSeconds, TelemetrySettings.MaximumSampleSeconds);
        config.TelemetryFlushSeconds = Math.Clamp(config.TelemetryFlushSeconds, TelemetrySettings.MinimumIntervalSeconds, TelemetrySettings.MaximumFlushSeconds);
        config.TelemetryBufferMaxSamples = Math.Clamp(config.TelemetryBufferMaxSamples, 6, 2304);
        config.TelemetryBufferMaxAgeHours = Math.Clamp(config.TelemetryBufferMaxAgeHours, 1, 192);
        if (string.IsNullOrWhiteSpace(config.JobsPullUrl))
        {
            config.JobsPullUrl = $"{config.ServerBaseUrl}/api/agent/jobs/pull/";
        }
        if (string.IsNullOrWhiteSpace(config.JobsResultUrl))
        {
            config.JobsResultUrl = $"{config.ServerBaseUrl}/api/agent/jobs/result/";
        }
        if (string.IsNullOrWhiteSpace(config.StatePath) || SamePath(config.StatePath, paths.LegacyStatePath))
        {
            config.StatePath = paths.StatePath;
        }
        if (string.IsNullOrWhiteSpace(config.InstallPath))
        {
            config.InstallPath = paths.InstallDir;
        }
        if (string.IsNullOrWhiteSpace(config.LogPath))
        {
            config.LogPath = paths.AgentLogPath;
        }
        if (string.IsNullOrWhiteSpace(config.PendingResultsPath))
        {
            config.PendingResultsPath = paths.PendingResultsDir;
        }
        if (string.IsNullOrWhiteSpace(config.JobsPath) || SamePath(config.JobsPath, Path.Combine(paths.Root, "Jobs")))
        {
            config.JobsPath = paths.StateDir;
        }
        if (string.IsNullOrWhiteSpace(config.PackagesPath))
        {
            config.PackagesPath = paths.PackagesDir;
        }
        if (string.IsNullOrWhiteSpace(config.CachePath))
        {
            config.CachePath = paths.CacheDir;
        }
    }

    internal static ConfigMigrationResult ApplyConfigMigrations(AgentConfig config)
    {
        int fromVersion = config.ConfigMigrationVersion <= 0 ? 1 : config.ConfigMigrationVersion;
        int workingVersion = fromVersion;
        List<string> addedAllowedJobTypes = new();

        config.AllowedJobTypes = NormalizeAllowedJobTypes(config.AllowedJobTypes);
        if (workingVersion < 2)
        {
            if (!config.AllowedJobTypes.Contains(UpdateTrustedReleaseKeysJobType, StringComparer.OrdinalIgnoreCase))
            {
                config.AllowedJobTypes.Add(UpdateTrustedReleaseKeysJobType);
                addedAllowedJobTypes.Add(UpdateTrustedReleaseKeysJobType);
            }
            workingVersion = 2;
        }
        if (workingVersion < 3)
        {
            if (!config.AllowedJobTypes.Contains(UninstallAgentJobType, StringComparer.OrdinalIgnoreCase))
            {
                config.AllowedJobTypes.Add(UninstallAgentJobType);
                addedAllowedJobTypes.Add(UninstallAgentJobType);
            }
            workingVersion = 3;
        }
        if (workingVersion < 4)
        {
            if (!config.AllowedJobTypes.Contains(RepairAgentJobType, StringComparer.OrdinalIgnoreCase))
            {
                config.AllowedJobTypes.Add(RepairAgentJobType);
                addedAllowedJobTypes.Add(RepairAgentJobType);
            }
            workingVersion = 4;
        }

        if (workingVersion < 6)
        {
            if (!config.AllowedJobTypes.Contains("configure_telemetry", StringComparer.OrdinalIgnoreCase))
            {
                config.AllowedJobTypes.Add("configure_telemetry");
                addedAllowedJobTypes.Add("configure_telemetry");
            }
            workingVersion = 6;
        }
        if (workingVersion < 7)
        {
            // Version 7 introduces publisher policy sync, but an existing explicit job allowlist
            // is administrator policy and must not be widened during upgrade or reinstall.
            workingVersion = 7;
        }
        if (workingVersion < 9)
        {
            // RC49.5+ exposes the centrally authorized operational catalog by default.
            // The backend still authorizes every request; the agent retains protected-service checks.
            config.OperationalActionsEnabled = true;
            config.AllowedJobTypes ??= new List<string>();
            AddDefault(config.AllowedJobTypes, "operational_action", addedAllowedJobTypes);
            AddDefault(config.AllowedJobTypes, "collect_services", addedAllowedJobTypes);
            config.AllowedOperationalActions = new List<string>
            {
                "flush_dns", "query_service", "run_approved_script", "start_service", "stop_service",
                "restart_service", "gpupdate", "windows_update_install", "disk_cleanup",
                "windows_restart", "printer_profile_operation"
            };
            config.WindowsUpdateInstallEnabled = true;
            config.ApprovedScriptsEnabled = true;
            config.AllowedScriptVersions = new List<string>
            {
                "environment_diagnostic:1", "connectivity_dns:1", "connectivity_dns:2",
                "domain_secure_channel:1", "domain_secure_channel:2", "printer_spooler:1",
                "printer_spooler:2", "storage_diagnostic:1", "storage_diagnostic:2"
            };
            config.AdministrativeActionsEnabled = true;
            config.AllowComputerPolicyRefresh = true;
            config.AllowedServiceOperations = new Dictionary<string, List<string>>(StringComparer.OrdinalIgnoreCase);
            config.RemoteTerminalTransportEnabled = true;
            config.TerminalAdministrativeAuthenticationEnabled = true;
            config.TerminalConPtyEnabled = true;
            // Consent is bound at each request to the current interactive Windows logon.
            config.TerminalServiceConsentHomologated = true;
            config.TerminalAuthorizedUserSid = "";
            config.TerminalWindowsSessionId = null;
            workingVersion = 9;
        }
        if (workingVersion < 10)
        {
            // Central authorization replaces repeated per-endpoint software opt-ins. The backend
            // dispatch gate, operator RBAC, approved package/profile, publisher trust and the
            // agent's capability checks remain mandatory before any operation can run.
            config.SoftwareMsiOperationsEnabled = true;
            config.SoftwareExeOperationsEnabled = true;
            config.AllowedJobTypes ??= new List<string>();
            AddDefault(config.AllowedJobTypes, "install_software", addedAllowedJobTypes);
            workingVersion = 10;
        }
        if (workingVersion < 11)
        {
            // Central publisher-policy synchronization is not an endpoint-specific opt-in.
            // It only installs an identity-bound trust policy; it does not authorize MSI/EXE
            // operations. Server flag, RBAC, signed policy, package/profile approval and the
            // operation capabilities remain independent gates.
            config.AllowedJobTypes ??= new List<string>();
            AddDefault(config.AllowedJobTypes, "sync_software_publisher_policy", addedAllowedJobTypes);
            workingVersion = 11;
        }
        config.ConfigMigrationVersion = Math.Max(workingVersion, CurrentConfigMigrationVersion);
        return new ConfigMigrationResult(
            Applied: fromVersion < config.ConfigMigrationVersion || addedAllowedJobTypes.Count > 0,
            FromVersion: fromVersion,
            ToVersion: config.ConfigMigrationVersion,
            AddedAllowedJobTypes: addedAllowedJobTypes,
            SoftwareMsiOperationsEnabled: config.SoftwareMsiOperationsEnabled,
            SoftwareExeOperationsEnabled: config.SoftwareExeOperationsEnabled);
    }

    private static void AddDefault(List<string> values, string value, List<string> added)
    {
        if (!values.Contains(value, StringComparer.OrdinalIgnoreCase))
        {
            values.Add(value);
            added.Add(value);
        }
    }

    private static List<string> NormalizeAllowedJobTypes(List<string>? allowedJobTypes)
    {
        List<string> normalized = new();
        HashSet<string> seen = new(StringComparer.OrdinalIgnoreCase);
        foreach (string jobType in allowedJobTypes ?? new List<string>())
        {
            string value = (jobType ?? "").Trim();
            if (string.IsNullOrWhiteSpace(value) || !seen.Add(value))
            {
                continue;
            }
            normalized.Add(value);
        }
        return normalized;
    }

    private static void WriteConfigMigrationLog(ConfigMigrationResult result)
    {
        try
        {
            NightOwlPaths paths = NightOwlPaths.Current;
            Directory.CreateDirectory(Path.GetDirectoryName(paths.AgentLogPath) ?? ".");
            RotatingJsonlLog.Append(paths.AgentLogPath, BuildConfigMigrationLogLine(result, "config.migration.applied"));
        }
        catch
        {
            // Config migration is still persisted; logging is best effort.
        }
    }

    private static void WriteConfigMigrationFailureLog(ConfigMigrationResult result, string errorMessage)
    {
        try
        {
            NightOwlPaths paths = NightOwlPaths.Current;
            Directory.CreateDirectory(Path.GetDirectoryName(paths.AgentLogPath) ?? ".");
            RotatingJsonlLog.Append(paths.AgentLogPath, BuildConfigMigrationLogLine(result, "config.migration.persist_failed", SanitizeLogMessage(errorMessage)));
        }
        catch
        {
            // Persistence failure is retried on next startup; logging is best effort.
        }
    }

    internal static string BuildConfigMigrationLogLine(ConfigMigrationResult result, string eventType, string errorMessage = "")
    {
        var payload = new
        {
            timestamp = DateTimeOffset.UtcNow,
            event_type = eventType,
            component = "agent",
            from_version = result.FromVersion,
            to_version = result.ToVersion,
            added_allowed_job_types = result.AddedAllowedJobTypes,
            software_msi_operations_enabled = result.SoftwareMsiOperationsEnabled,
            software_exe_operations_enabled = result.SoftwareExeOperationsEnabled,
            error_message = string.IsNullOrWhiteSpace(errorMessage) ? null : SanitizeLogMessage(errorMessage)
        };
        return JsonSerializer.Serialize(payload, JsonOptions);
    }

    private static string SanitizeLogMessage(string value)
    {
        string sanitized = NightOwlSanitizer.SanitizeText(value ?? "").Value
            .Replace("\r", " ", StringComparison.Ordinal)
            .Replace("\n", " ", StringComparison.Ordinal)
            .Trim();
        return sanitized.Length <= 500 ? sanitized : sanitized[..500];
    }

    private static bool PersistCanonicalConfig(string configPath, AgentConfig config, out string errorMessage)
    {
        errorMessage = "";
        if (!SamePath(configPath, NightOwlPaths.Current.ConfigPath))
        {
            return false;
        }

        return PersistConfigAtomic(configPath, config, out errorMessage);
    }

    internal static bool PersistConfigAtomic(string configPath, AgentConfig config, out string errorMessage)
    {
        errorMessage = "";
        try
        {
            WriteConfigAtomic(configPath, config);
            return true;
        }
        catch (Exception ex)
        {
            errorMessage = ex.GetType().Name;
            return false;
        }
    }

    internal static void PersistTelemetry(string configPath, TelemetrySettings settings)
    {
        var root = System.Text.Json.Nodes.JsonNode.Parse(File.ReadAllText(configPath))?.AsObject()
            ?? throw new InvalidOperationException("Telemetry configuration unavailable.");
        root["telemetryEnabled"] = settings.Enabled;
        root["telemetrySampleSeconds"] = settings.SampleSeconds;
        root["telemetryFlushSeconds"] = settings.FlushSeconds;
        string temp = Path.Combine(Path.GetDirectoryName(configPath)!, $".telemetry-{Guid.NewGuid():N}.tmp");
        try
        {
            File.WriteAllText(temp, root.ToJsonString(JsonOptions), new UTF8Encoding(false));
            // Replace retains the destination security descriptor on Windows.
            File.Replace(temp, configPath, null);
        }
        finally { if (File.Exists(temp)) File.Delete(temp); }
    }

    private static void WriteConfigAtomic(string configPath, AgentConfig config)
    {
        string json = JsonSerializer.Serialize(config, JsonOptions);
        Encoding encoding = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false);
        NightOwlFileStore.WriteAllText(configPath, json, encoding);
    }

    private static bool SamePath(string left, string right)
    {
        if (string.IsNullOrWhiteSpace(left) || string.IsNullOrWhiteSpace(right))
        {
            return false;
        }

        return string.Equals(Path.GetFullPath(left).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar),
            Path.GetFullPath(right).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar),
            StringComparison.OrdinalIgnoreCase);
    }

    private static string DeriveServerBaseUrl(string url)
    {
        string value = (url ?? "").Trim().TrimEnd('/');
        string suffix = "/api/agent/heartbeat";
        if (value.EndsWith(suffix, StringComparison.OrdinalIgnoreCase))
        {
            return value[..^suffix.Length].TrimEnd('/');
        }
        return value;
    }

    private static MachineIdentity ResolveMachineIdentity(AgentConfig config, string configPath)
    {
        string configured = NormalizeMachineId(config.MachineId);
        if (!string.IsNullOrWhiteSpace(configured))
        {
            return new MachineIdentity(configured, "config");
        }

        foreach ((string Path, string Source) candidate in new[]
        {
            (config.StatePath, "dotnet_state"),
            (NightOwlPaths.Current.IdentityPath, "identity"),
            (NightOwlPaths.Current.LegacyStatePath, "legacy_dotnet_state"),
            (Path.Combine(NightOwlPaths.Current.Root, "Agent", "agent.state.json"), "powershell_state"),
            (@"C:\RMM\agent.state.json", "legacy_rmm_state"),
        })
        {
            string stateMachineId = NormalizeMachineId(ReadMachineIdFromJson(candidate.Path));
            if (!string.IsNullOrWhiteSpace(stateMachineId))
            {
                return new MachineIdentity(stateMachineId, candidate.Source);
            }
        }

        string machineGuid = NormalizeMachineId(ReadMachineGuid());
        if (!string.IsNullOrWhiteSpace(machineGuid))
        {
            return new MachineIdentity(machineGuid, "machine_guid");
        }

        return new MachineIdentity(Guid.NewGuid().ToString(), "generated");
    }

    private static string NormalizeMachineId(string? value)
    {
        string machineId = (value ?? "").Trim();
        if (string.IsNullOrWhiteSpace(machineId))
        {
            return "";
        }
        if (machineId.Equals(Environment.MachineName, StringComparison.OrdinalIgnoreCase))
        {
            return "";
        }
        if (machineId.Equals("HOSTNAME", StringComparison.OrdinalIgnoreCase) || machineId.Equals("MACHINE_ID", StringComparison.OrdinalIgnoreCase))
        {
            return "";
        }
        return machineId;
    }

    private static string ReadMachineIdFromJson(string path)
    {
        if (string.IsNullOrWhiteSpace(path) || !File.Exists(path))
        {
            return "";
        }
        try
        {
            using JsonDocument document = JsonDocument.Parse(File.ReadAllText(path));
            JsonElement root = document.RootElement;
            foreach (string propertyName in new[] { "machine_id", "machineId", "MachineId", "agent_id", "agentId" })
            {
                if (root.TryGetProperty(propertyName, out JsonElement value) && value.ValueKind == JsonValueKind.String)
                {
                    return value.GetString() ?? "";
                }
            }
        }
        catch
        {
            return "";
        }
        return "";
    }

    private static string ReadMachineGuid()
    {
        try
        {
            using RegistryKey? key = Registry.LocalMachine.OpenSubKey(@"SOFTWARE\Microsoft\Cryptography");
            return key?.GetValue("MachineGuid")?.ToString() ?? "";
        }
        catch
        {
            return "";
        }
    }

    private static void EnsureStateMachineId(AgentConfig config, string machineId)
    {
        try
        {
            Directory.CreateDirectory(Path.GetDirectoryName(config.StatePath) ?? ".");
            AgentState state = StateService.Load(config.StatePath, machineId);
            if (string.IsNullOrWhiteSpace(state.MachineId))
            {
                state.MachineId = machineId;
                StateService.Save(config.StatePath, state, machineId);
            }
        }
        catch
        {
            // State persistence is retried by StateService during normal execution.
        }
    }

    private sealed record MachineIdentity(string MachineId, string Source);
}

public sealed record ConfigMigrationResult(
    bool Applied,
    int FromVersion,
    int ToVersion,
    IReadOnlyList<string> AddedAllowedJobTypes,
    bool SoftwareMsiOperationsEnabled,
    bool SoftwareExeOperationsEnabled);
