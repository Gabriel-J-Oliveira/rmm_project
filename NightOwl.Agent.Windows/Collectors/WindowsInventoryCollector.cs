using System.Diagnostics;
using NightOwl.Agent.Shared;
using System.Globalization;
using System.Net.NetworkInformation;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using Microsoft.Win32;
using NightOwl.Agent.Windows.Models;
using NightOwl.Agent.Windows.Jobs;
using NightOwl.Agent.Windows.Services;

namespace NightOwl.Agent.Windows.Collectors;

public sealed class WindowsInventoryCollector
{
    private static long _powerShellStarted;
    internal static long PowerShellStarted => Interlocked.Read(ref _powerShellStarted);
    private readonly JsonlLogger _logger;
    private readonly object _collectionGate = new();
    private readonly Func<AgentConfig, AgentCollectPayload>? _collect;

    public WindowsInventoryCollector(JsonlLogger logger)
    {
        _logger = logger;
    }

    internal WindowsInventoryCollector(JsonlLogger logger, Func<AgentConfig, AgentCollectPayload> collect)
        : this(logger) => _collect = collect;

    internal T RunExclusiveCollection<T>(Func<T> collect)
    {
        // A timed-out caller does not release ownership of a still-running collection.
        if (!Monitor.TryEnter(_collectionGate))
            throw new InvalidOperationException(JobErrorCodes.JobConcurrencyLimit);
        try { return collect(); }
        finally { Monitor.Exit(_collectionGate); }
    }

    public AgentHeartbeatPayload BuildHeartbeat(AgentConfig config)
    {
        string? domain = null;
        List<string> ips = new();
        try { domain = IPGlobalProperties.GetIPGlobalProperties().DomainName.Trim().TrimEnd('.'); }
        catch (NetworkInformationException) { }
        try
        {
            ips = NetworkInterface.GetAllNetworkInterfaces()
                .Where(n => n.OperationalStatus == OperationalStatus.Up && n.NetworkInterfaceType != NetworkInterfaceType.Loopback)
                .SelectMany(n => n.GetIPProperties().UnicastAddresses)
                .Where(a => a.Address.AddressFamily == AddressFamily.InterNetwork && !System.Net.IPAddress.IsLoopback(a.Address))
                .Select(a => a.Address.ToString()).Distinct().ToList();
        }
        catch (NetworkInformationException) { }
        DateTimeOffset now = DateTimeOffset.UtcNow;
        FileVersionDetails trayVersion = GetFileVersionDetails(Path.Combine(config.InstallPath, "NightOwl.Agent.Tray.exe"));
        FileVersionDetails updaterVersion = GetFileVersionDetails(Path.Combine(config.InstallPath, "NightOwl.Agent.Updater.exe"));

        return new AgentHeartbeatPayload
        {
            AgentId = config.MachineId,
            MachineId = config.MachineId,
            Hostname = Environment.MachineName,
            Fqdn = string.IsNullOrWhiteSpace(domain) ? null : Environment.MachineName + "." + domain,
            Domain = string.IsNullOrWhiteSpace(domain) ? null : domain,
            IpAddress = ips.FirstOrDefault(),
            AgentVersion = NormalizeFunctionalVersion(config.AgentVersion),
            TrayVersion = trayVersion.FunctionalVersion,
            UpdaterVersion = updaterVersion.FunctionalVersion,
            AgentMode = "dotnet-service",
            InstallMode = "dotnet-service",
            Ips = ips.Count == 0 ? null : ips,
            UptimeSeconds = Math.Max(0, Environment.TickCount64 / 1000),
            Agent = BuildAgentMetadata(config, trayVersion, updaterVersion),
            HeartbeatAt = now,
            Timestamp = now
        };
    }

    public AgentCollectPayload BuildCollectPayload(AgentConfig config)
    {
        AgentCollectPayload payload = BuildScheduledPayload(config, new(true, true, true, true, true));
        payload.CollectionScope = "full";
        return payload;
    }

    internal AgentCollectPayload BuildScheduledPayload(AgentConfig config, InventoryPlan plan)
        => RunExclusiveCollection(() => _collect is null ? BuildCollectPayloadCore(config, plan) : _collect(config));

    private AgentCollectPayload BuildCollectPayloadCore(AgentConfig config, InventoryPlan plan)
    {
        DateTimeOffset collectedAt = DateTimeOffset.UtcNow;
        Dictionary<string, object?> states = new();
        Dictionary<string, object?> platform = plan.Basic || plan.Detailed
            ? CollectSection("platform", () => ReadPlatform(plan.Detailed), new Dictionary<string, object?>()) : new();
        Dictionary<string, object?> system = plan.Basic && platform.Count > 0 ? MapSystem(platform) : new();
        Dictionary<string, object?> hardware = platform.Count > 0
            ? plan.Detailed ? GetHardware(platform) : GetBasicHardware(platform) : new();
        if (plan.Detailed)
        {
            Dictionary<string, object?> details = CollectSection("asset_hardware", GetAssetHardwareDetails, new Dictionary<string, object?>());
            Dictionary<string, object?> storage = CollectSection("physical_disks", GetPhysicalDisksRaw, new Dictionary<string, object?>());
            states["cpu"] = hardware.GetValueOrDefault("cpu") is Dictionary<string, object?> processor
                ? processor.GetValueOrDefault("status") : "failed";
            states["baseboard"] = hardware.GetValueOrDefault("baseboard") is Dictionary<string, object?> board
                ? board.GetValueOrDefault("status") : "failed";
            hardware = MergeHardwareSections(hardware, details, storage, Environment.GetEnvironmentVariable("SystemDrive") ?? "");
            // Empty/failed enrichment is omitted; the backend retains the previous valid section.
            if (details.Count > 0)
            {
                if (details.GetValueOrDefault("modules_query_succeeded") is true &&
                    details.GetValueOrDefault("arrays_query_succeeded") is true &&
                    details.GetValueOrDefault("battery") is Dictionary<string, object?> batteryResult &&
                    batteryResult.GetValueOrDefault("query_succeeded") is true && storage.GetValueOrDefault("query_succeeded") is true &&
                    Equals(states["cpu"], "available"))
                    hardware["detailed_collected_at"] = collectedAt;
                states["hardware_details"] = hardware.ContainsKey("detailed_collected_at") ? "available" : "failed";
                states["memory"] = ((Dictionary<string, object?>)hardware["memory"]!).GetValueOrDefault("status");
                states["battery"] = details.GetValueOrDefault("battery") is Dictionary<string, object?> battery &&
                    battery.GetValueOrDefault("query_succeeded") is true
                    ? battery.GetValueOrDefault("present") is true ? "available" : "not_present" : "failed";
            }
            else states["hardware_details"] = "failed";
            states["physical_disks"] = storage.GetValueOrDefault("query_succeeded") is true ? "available" : "failed";
        }
        Dictionary<string, object?> network = plan.Network ? CollectSection("network", GetNetwork, new Dictionary<string, object?>()) : new();
        Dictionary<string, object?> bitlocker = plan.Volumes || plan.Ancillary
            ? CollectSection("bitlocker", GetBitLockerSummary, new Dictionary<string, object?>()) : new();
        bool diskSucceeded = false;
        List<Dictionary<string, object?>> disks = plan.Volumes ? CollectSection("disks", () =>
        {
            List<Dictionary<string, object?>> result = GetDisksCore(bitlocker);
            diskSucceeded = true;
            return result;
        }, new List<Dictionary<string, object?>>()) : new();
        List<Dictionary<string, object?>> software = plan.Ancillary ? CollectSection("software", GetSoftware, new List<Dictionary<string, object?>>()) : new();
        Dictionary<string, object?> security = plan.Ancillary ? CollectSection("security", () => GetSecurityCore(software, bitlocker), new Dictionary<string, object?>()) : new();
          Dictionary<string, object?> patches = plan.Ancillary ? CollectSection("patches", () => GetPatchStatus(config.MachineId), new Dictionary<string, object?>()) : new();
        Dictionary<string, object?> winrm = plan.Basic ? CollectWinRm() : new();

        foreach ((string name, Dictionary<string, object?> section, bool requested) in new[] {
            ("system", system, plan.Basic), ("hardware", hardware, plan.Basic || plan.Detailed),
            ("network", network, plan.Network), ("security", security, plan.Ancillary), ("patches", patches, plan.Ancillary) })
        {
            if (!requested) continue;
            states[name] = section.Count > 0 ? "available" : "failed";
            if (section.Count > 0) section["collected_at"] = collectedAt;
        }
        if (plan.Volumes) states["disk"] = diskSucceeded ? "available" : "failed";

        return new AgentCollectPayload
        {
            MachineId = config.MachineId,
            AgentVersion = config.AgentVersion,
            AgentMode = "dotnet-service",
            CollectedAt = collectedAt,
            SectionStates = states,
            CollectionScope = "scheduled",
            System = system,
            Hardware = hardware,
            Network = network,
            Disks = disks,
            Software = software,
            Security = security,
            Patches = patches,
            WinRm = winrm
        };
    }

    internal static Dictionary<string, object?> CollectWinRm()
    {
        Dictionary<string, object?> result;
        try
        {
            result = RunPowerShellObject("""
$errorsFound = @(); $service = $null; $listeners = @(); $profiles = @(); $firewall = @(); $policy = @()
try { $s = Get-CimInstance Win32_Service -Filter "Name='WinRM'" -ErrorAction Stop; if ($s) { $service = @{ state=[string]$s.State; startup=[string]$s.StartMode } } else { $errorsFound += 'service_missing' } } catch { $errorsFound += 'service_unavailable' }
try { foreach ($item in @(Get-ChildItem 'WSMan:\localhost\Listener' -ErrorAction Stop)) { $v=@{}; foreach ($entry in @(Get-ChildItem -LiteralPath $item.PSPath -ErrorAction Stop)) { $v[[string]$entry.Name]=[string]$entry.Value }; $listeners += @{ transport=$v.Transport; port=$v.Port; enabled=$v.Enabled } } } catch { $errorsFound += 'listener_unavailable' }
try { $profiles = @(Get-NetConnectionProfile -ErrorAction Stop | Select-Object -First 16 -ExpandProperty NetworkCategory | ForEach-Object { [string]$_ }) } catch { $errorsFound += 'profile_unavailable' }
try { foreach ($rule in @(Get-NetFirewallRule -PolicyStore ActiveStore -Enabled True -Direction Inbound -ErrorAction Stop)) { $ports=@($rule | Get-NetFirewallPortFilter -ErrorAction Stop); foreach ($p in $ports) { $relevant=$false; if ([string]$p.Protocol -in @('TCP','6','Any')) { foreach ($port in ([string]$p.LocalPort -split ',')) { $port=$port.Trim(); if ($port -in @('Any','5985','5986')) { $relevant=$true } elseif ($port -match '^(\d+)-(\d+)$') { if ([int]$matches[1] -le 5986 -and [int]$matches[2] -ge 5985) { $relevant=$true } } elseif ($port -notmatch '^\d+$') { $relevant=$true; $errorsFound += 'firewall_port_uninterpreted' } } }; if ($relevant) { $addresses=@($rule | Get-NetFirewallAddressFilter -ErrorAction Stop | ForEach-Object { $_.RemoteAddress }); $firewall += @{ action=[string]$rule.Action; profile=[string]$rule.Profile; port=[string]$p.LocalPort; remote_addresses=@($addresses | Select-Object -First 32) }; if ($addresses.Count -gt 32) { $errorsFound += 'firewall_scope_truncated' }; if ($firewall.Count -ge 32) { $errorsFound += 'firewall_rules_truncated'; break } } }; if ($firewall.Count -ge 32) { break } } } catch { $errorsFound += 'firewall_unavailable' }
try { foreach ($path in @('HKLM:\SOFTWARE\Policies\Microsoft\Windows\WinRM\Service','HKLM:\SOFTWARE\Policies\Microsoft\WindowsFirewall\DomainProfile','HKLM:\SOFTWARE\Policies\Microsoft\WindowsFirewall\FirewallRules')) { if (Test-Path $path) { $policy += 'policy_present'; break } } } catch { $errorsFound += 'policy_unavailable' }
@{ version=1; service=$service; listeners=@($listeners | Select-Object -First 16); profiles=$profiles; firewall=$firewall; policy=$policy; errors=$errorsFound; result=$(if ($errorsFound.Count) {'partial'} else {'ok'}) }
""", 12);
        }
        catch (OperationCanceledException) { throw; }
        catch { result = new(); }
        if (result.Count == 0) result = new() { ["version"] = 1, ["result"] = "failed", ["errors"] = new[] { "collection_unavailable" } };
        result["collected_at"] = DateTimeOffset.UtcNow;
        return result;
    }

    public List<Dictionary<string, object?>> GetDisks()
        => RunExclusiveCollection(() => GetDisksCore());

    internal static Dictionary<string, object?> GetBasicHardware(Dictionary<string, object?> platform) => new()
    {
        ["manufacturer"] = platform.GetValueOrDefault("manufacturer")?.ToString() ?? "",
        ["model"] = platform.GetValueOrDefault("model")?.ToString() ?? "",
        ["serial_number"] = platform.GetValueOrDefault("serial_number")?.ToString() ?? "",
        ["memory_total_bytes"] = platform.GetValueOrDefault("total_memory_bytes"),
        ["total_memory_bytes"] = platform.GetValueOrDefault("total_memory_bytes"),
        ["collected_at"] = DateTimeOffset.UtcNow
    };

    internal static Dictionary<string, object?> MergeHardwareSections(Dictionary<string, object?> core,
        Dictionary<string, object?> details, Dictionary<string, object?> storage, string systemDrive)
    {
        // MergeHardware already normalizes physical disks when enrichment is available.
        if (details.Count > 0) return HardwareInventoryNormalizer.MergeHardware(core, details, storage, systemDrive);
        if (storage.GetValueOrDefault("query_succeeded") is true)
            core["physical_disks"] = HardwareInventoryNormalizer.PhysicalDisks(storage, systemDrive);
        return core;
    }

    private List<Dictionary<string, object?>> GetDisksCore(Dictionary<string, object?>? collectedBitlocker = null)
    {
        Dictionary<string, string> bitlocker = GetBitLockerMap(collectedBitlocker);
        Dictionary<string, string> volumeHealth = GetVolumeHealthMap();
        string systemDrive = (Environment.GetEnvironmentVariable("SystemDrive") ?? "C:").TrimEnd('\\');
        DateTimeOffset now = DateTimeOffset.UtcNow;

        return DriveInfo.GetDrives()
            .Where(d => d.IsReady)
            .Select(d =>
            {
                long total = d.TotalSize;
                long free = d.AvailableFreeSpace;
                long used = Math.Max(total - free, 0);
                string letter = d.Name.TrimEnd('\\');
                double usedPercent = total <= 0 ? 0 : Math.Round(((double)used / total) * 100, 2);
                string key = letter.TrimEnd(':').ToUpperInvariant();
                return new Dictionary<string, object?>
                {
                    ["name"] = letter,
                    ["letter"] = letter,
                    ["label"] = d.VolumeLabel,
                    ["volume_name"] = d.VolumeLabel,
                    ["filesystem"] = d.DriveFormat,
                    ["drive_type"] = d.DriveType.ToString(),
                    ["size_bytes"] = total,
                    ["total_bytes"] = total,
                    ["free_bytes"] = free,
                    ["used_bytes"] = used,
                    ["used_percent"] = usedPercent,
                    ["is_system_drive"] = string.Equals(letter, systemDrive, StringComparison.OrdinalIgnoreCase),
                    ["bitlocker_status"] = bitlocker.GetValueOrDefault(key) ?? "unknown",
                    ["health_status"] = volumeHealth.GetValueOrDefault(key) ?? "unknown",
                    ["collected_at"] = now
                };
            })
            .ToList();
    }

    public List<Dictionary<string, object?>> GetSoftware()
        => RunExclusiveCollection(GetSoftwareCore);

    private List<Dictionary<string, object?>> GetSoftwareCore()
    {
        List<Dictionary<string, object?>> rows = new();
        ReadUninstallKey(rows, RegistryView.Registry64, "x64", "HKLM64");
        ReadUninstallKey(rows, RegistryView.Registry32, "x86", "HKLM32");
        return rows
            .Where(r => !string.IsNullOrWhiteSpace(r.GetValueOrDefault("display_name")?.ToString()))
            .GroupBy(r => $"{NormalizeKey(r.GetValueOrDefault("display_name"))}|{NormalizeKey(r.GetValueOrDefault("display_version"))}|{NormalizeKey(r.GetValueOrDefault("publisher"))}|{r.GetValueOrDefault("architecture")}")
            .Select(g => g.First())
            .OrderBy(r => r.GetValueOrDefault("display_name")?.ToString(), StringComparer.OrdinalIgnoreCase)
            .ToList();
    }

    public Dictionary<string, object?> GetSecurity()
        => RunExclusiveCollection(() => GetSecurityCore());

    private Dictionary<string, object?> GetSecurityCore(List<Dictionary<string, object?>>? collectedSoftware = null,
        Dictionary<string, object?>? collectedBitlocker = null)
    {
        Dictionary<string, object?> defender = GetDefenderStatus();
        Dictionary<string, object?> firewall = GetFirewallStatus();
        List<Dictionary<string, object?>> antivirusProducts = GetAntivirusProducts();
        Dictionary<string, object?> bitlocker = collectedBitlocker ?? GetBitLockerSummary();
        List<string> localAdmins = GetLocalAdmins();
        List<Dictionary<string, object?>> software = collectedSoftware ?? GetSoftware();
        string[] remoteTools = { "AnyDesk", "TeamViewer", "UltraVNC", "TightVNC", "RealVNC", "RustDesk", "Chrome Remote Desktop" };
        List<string> detectedRemoteTools = software
            .Where(s => remoteTools.Any(tool => (s.GetValueOrDefault("display_name")?.ToString() ?? "").Contains(tool, StringComparison.OrdinalIgnoreCase)))
            .Select(s => s.GetValueOrDefault("display_name")?.ToString() ?? "")
            .Where(name => !string.IsNullOrWhiteSpace(name))
            .Distinct(StringComparer.OrdinalIgnoreCase)
            .OrderBy(name => name)
            .ToList();

        bool? defenderPresent = ToBool(defender.GetValueOrDefault("defender_present"));
        bool? defenderEnabled = ToBool(defender.GetValueOrDefault("defender_enabled"));
        bool? realtimeEnabled = ToBool(defender.GetValueOrDefault("realtime_protection_enabled"));
        bool hasThirdPartyAv = antivirusProducts.Count > 0;
        bool firewallWarning = firewall.Values.Any(value => value is bool enabled && !enabled);
        bool rdpEnabled = IsRdpEnabled();
        string overall = "ok";
        if ((defenderPresent == false || (defenderPresent == true && (defenderEnabled == false || realtimeEnabled == false))) && !hasThirdPartyAv)
        {
            overall = "critical";
        }
        else if (firewallWarning || rdpEnabled || detectedRemoteTools.Count > 0)
        {
            overall = "warning";
        }
        else if (defenderPresent != true || defenderEnabled != true || realtimeEnabled != true)
        {
            overall = "unknown";
        }

        return new Dictionary<string, object?>
        {
            ["overall_status"] = overall,
            ["defender_present"] = defenderPresent,
            ["defender_enabled"] = defenderEnabled,
            ["realtime_protection_enabled"] = realtimeEnabled,
            ["antivirus_signature_version"] = defender.GetValueOrDefault("antivirus_signature_version"),
            ["antivirus_signature_last_updated"] = defender.GetValueOrDefault("antivirus_signature_last_updated"),
            ["antispyware_signature_version"] = defender.GetValueOrDefault("antispyware_signature_version"),
            ["last_quick_scan"] = defender.GetValueOrDefault("last_quick_scan"),
            ["last_full_scan"] = defender.GetValueOrDefault("last_full_scan"),
            ["defender"] = new Dictionary<string, object?>
            {
                ["defender_present"] = defenderPresent,
                ["defender_enabled"] = defenderEnabled,
                ["antivirus_enabled"] = defenderEnabled,
                ["realtime_protection_enabled"] = realtimeEnabled,
                ["real_time_protection_enabled"] = realtimeEnabled,
                ["antivirus_signature_version"] = defender.GetValueOrDefault("antivirus_signature_version"),
                ["antivirus_signature_last_updated"] = defender.GetValueOrDefault("antivirus_signature_last_updated"),
                ["antispyware_signature_version"] = defender.GetValueOrDefault("antispyware_signature_version"),
                ["last_quick_scan"] = defender.GetValueOrDefault("last_quick_scan"),
                ["last_full_scan"] = defender.GetValueOrDefault("last_full_scan"),
                ["engine_version"] = defender.GetValueOrDefault("engine_version"),
                ["product_version"] = defender.GetValueOrDefault("product_version"),
                ["raw"] = defender
            },
            ["firewall"] = firewall,
            ["firewall_domain_enabled"] = firewall.GetValueOrDefault("domain_enabled"),
            ["firewall_private_enabled"] = firewall.GetValueOrDefault("private_enabled"),
            ["firewall_public_enabled"] = firewall.GetValueOrDefault("public_enabled"),
            ["detected_antivirus_products"] = antivirusProducts,
            ["antivirus_products"] = antivirusProducts,
            ["local_admins"] = localAdmins,
            ["local_administrators"] = localAdmins.Select(name => new Dictionary<string, object?> { ["name"] = name }).ToList(),
            ["rdp_enabled"] = rdpEnabled,
            ["uac_enabled"] = IsUacEnabled(),
            ["bitlocker"] = bitlocker,
            ["bitlocker_summary"] = bitlocker,
            ["remote_access_tools"] = detectedRemoteTools,
            ["collected_at"] = DateTimeOffset.UtcNow
        };
    }

    public Dictionary<string, object?> GetPatchStatus(string machineId = "")
        => RunExclusiveCollection(() => GetPatchStatusCore(machineId));

    private Dictionary<string, object?> GetPatchStatusCore(string machineId)
    {
        Dictionary<string, object?> rebootEvidence = new WindowsRestartNative().ReadRebootEvidence(machineId);
        string rebootState = rebootEvidence.GetValueOrDefault("state")?.ToString() ?? "indeterminate";
        var rebootSources = rebootEvidence.GetValueOrDefault("sources") as List<Dictionary<string, object?>>
            ?? new List<Dictionary<string, object?>>();
        List<string> rebootReasons = rebootSources
            .Where(source => Equals(source.GetValueOrDefault("state"), "pending"))
            .Select(source => source.GetValueOrDefault("source")?.ToString() ?? "")
            .Where(source => source.Length > 0).Distinct().ToList();
        Dictionary<string, object?> updateInfo = GetWindowsUpdateInfo();
        List<Dictionary<string, object?>> hotfixes = GetInstalledHotfixes();

        IReadOnlyList<Dictionary<string, object?>> availableUpdates;
        string availableUpdatesError = "";
        Dictionary<string, object?>? availableUpdatesErrorDetails = null;
        try { availableUpdates = NightOwl.Agent.Windows.Jobs.WindowsUpdateAgent.QueryAvailable(machineId); }
        catch (NightOwl.Agent.Windows.Jobs.WindowsUpdateAgent.WindowsUpdateScanException exception)
        {
            availableUpdates = Array.Empty<Dictionary<string, object?>>();
            availableUpdatesError = "windows_update_source_unavailable";
            availableUpdatesErrorDetails = NightOwl.Agent.Windows.Jobs.WindowsUpdateAgent.BuildScanFailureEvidence(exception);
        }
        catch
        {
            availableUpdates = Array.Empty<Dictionary<string, object?>>();
            availableUpdatesError = "windows_update_source_unavailable";
            availableUpdatesErrorDetails = new Dictionary<string, object?> { ["stage"] = "unknown" };
        }
        return new Dictionary<string, object?>
        {
            ["status"] = "partial",
            ["machine_id"] = machineId,
            ["reboot_pending"] = rebootState switch { "pending" => true, "not_pending" => false, _ => null },
            ["reboot_pending_state"] = rebootState,
            ["reboot_pending_reasons"] = rebootReasons,
            ["reboot_evidence"] = rebootSources,
            ["last_windows_update_check"] = updateInfo.GetValueOrDefault("last_windows_update_check"),
            ["last_windows_update_install"] = updateInfo.GetValueOrDefault("last_windows_update_install"),
            ["pending_updates_count"] = updateInfo.GetValueOrDefault("pending_updates_count"),
            ["available_updates"] = availableUpdates,
            ["available_updates_error"] = availableUpdatesError,
            ["available_updates_error_details"] = availableUpdatesErrorDetails,
            ["pending_updates_error"] = updateInfo.GetValueOrDefault("pending_updates_error"),
            ["installed_hotfixes"] = hotfixes.Take(80).ToList(),
            ["installed_hotfix_count"] = hotfixes.Count,
            ["windows_build"] = Environment.OSVersion.Version.Build.ToString(CultureInfo.InvariantCulture),
            ["servicing_stack_info"] = updateInfo.GetValueOrDefault("servicing_stack_info"),
            ["collected_at"] = DateTimeOffset.UtcNow
        };
    }

    public Dictionary<string, object?> GetSystem()
        => MapSystem(ReadPlatform());

    private static Dictionary<string, object?> MapSystem(Dictionary<string, object?> ps)
    {
        Dictionary<string, object?> os = new()
        {
            ["name"] = ps.GetValueOrDefault("os_name")?.ToString() ?? RuntimeInformation.OSDescription,
            ["version"] = ps.GetValueOrDefault("os_version")?.ToString() ?? Environment.OSVersion.VersionString,
            ["build"] = ps.GetValueOrDefault("os_build")?.ToString() ?? Environment.OSVersion.Version.Build.ToString(CultureInfo.InvariantCulture),
            ["architecture"] = ps.GetValueOrDefault("os_architecture")?.ToString() ?? RuntimeInformation.OSArchitecture.ToString()
        };

        return new Dictionary<string, object?>
        {
            ["hostname"] = ps.GetValueOrDefault("hostname")?.ToString() ?? Environment.MachineName,
            ["fqdn"] = ps.GetValueOrDefault("fqdn")?.ToString() ?? TryGetFqdn(),
            ["domain"] = ps.GetValueOrDefault("domain")?.ToString() ?? Environment.UserDomainName,
            ["workgroup"] = ps.GetValueOrDefault("workgroup")?.ToString() ?? "",
            ["logged_user"] = ps.GetValueOrDefault("logged_user")?.ToString(),
            ["os_name"] = os["name"],
            ["os_version"] = os["version"],
            ["os_build"] = os["build"],
            ["os_architecture"] = os["architecture"],
            ["os"] = os,
            ["install_date"] = ps.GetValueOrDefault("install_date"),
            ["last_boot_time"] = ps.GetValueOrDefault("last_boot_time"),
            ["uptime_seconds"] = ToLong(ps.GetValueOrDefault("uptime_seconds")) ?? Environment.TickCount64 / 1000,
            ["timezone"] = ps.GetValueOrDefault("timezone")?.ToString() ?? TimeZoneInfo.Local.Id,
            ["locale"] = ps.GetValueOrDefault("locale")?.ToString() ?? CultureInfo.CurrentCulture.Name,
            ["language"] = ps.GetValueOrDefault("locale")?.ToString() ?? CultureInfo.CurrentUICulture.Name,
            ["machine_type"] = ps.GetValueOrDefault("machine_type")?.ToString() ?? "unknown",
            ["product_type"] = ps.GetValueOrDefault("product_type"),
            ["manufacturer"] = ps.GetValueOrDefault("manufacturer")?.ToString() ?? "",
            ["model"] = ps.GetValueOrDefault("model")?.ToString() ?? "",
            ["serial_number"] = ps.GetValueOrDefault("serial_number")?.ToString() ?? "",
            ["collected_at"] = DateTimeOffset.UtcNow
        };
    }

    public Dictionary<string, object?> GetHardware()
        => GetHardware(ReadPlatform());

    private static Dictionary<string, object?> ReadPlatform(bool detailed = true) => RunPowerShellObject(
        "$includeDetails=" + (detailed ? "$true;" : "$false;") + """
            $cs = Get-CimInstance Win32_ComputerSystem -ErrorAction Stop
            $os = Get-CimInstance Win32_OperatingSystem -ErrorAction Stop
            $bios = Get-CimInstance Win32_BIOS -ErrorAction Stop
            $cpu = $null; $board = $null; $product = $null; $processors = @()
            if ($includeDetails) {
              $processors = @(Get-CimInstance Win32_Processor -ErrorAction SilentlyContinue)
              $cpu = $processors | Select-Object -First 1
              $board = Get-CimInstance Win32_BaseBoard -ErrorAction SilentlyContinue | Select-Object -First 1
              $product = Get-CimInstance Win32_ComputerSystemProduct -ErrorAction SilentlyContinue | Select-Object -First 1
            }
            $tpm = $null
            if ($includeDetails) { try { $tpm = Get-CimInstance -Namespace "root\cimv2\Security\MicrosoftTpm" -ClassName Win32_Tpm -ErrorAction Stop | Select-Object -First 1 } catch {} }
            [pscustomobject]@{
              hostname = $env:COMPUTERNAME
              fqdn = if ($cs.PartOfDomain) { "$($env:COMPUTERNAME).$($cs.Domain)" } else { $env:COMPUTERNAME }
              domain = if ($cs.PartOfDomain) { $cs.Domain } else { "" }
              workgroup = if (-not $cs.PartOfDomain) { $cs.Workgroup } else { "" }
              logged_user = $cs.UserName
              os_name = $os.Caption; os_version = $os.Version; os_build = $os.BuildNumber
              os_architecture = $os.OSArchitecture
              install_date = if ($os.InstallDate) { ([DateTime]$os.InstallDate).ToUniversalTime().ToString("o") } else { $null }
              last_boot_time = if ($os.LastBootUpTime) { ([DateTime]$os.LastBootUpTime).ToUniversalTime().ToString("o") } else { $null }
              uptime_seconds = if ($os.LastBootUpTime) { [int64]((Get-Date) - ([DateTime]$os.LastBootUpTime)).TotalSeconds } else { $null }
              timezone = [TimeZoneInfo]::Local.Id; locale = [System.Globalization.CultureInfo]::CurrentCulture.Name
              product_type = $os.ProductType
              machine_type = if ($os.ProductType -in @(2, 3)) { "server" } elseif ($os.ProductType -eq 1 -and $cs.PCSystemTypeEx -eq 2) { "notebook" } elseif ($os.ProductType -eq 1) { "workstation" } else { "unknown" }
              manufacturer = $cs.Manufacturer
              model = $cs.Model
              system_sku = $cs.SystemSKUNumber; system_family = $cs.SystemFamily
              oem_product = if ($product) { [pscustomobject]@{
                name=$product.Name; version=$product.Version; vendor=$product.Vendor
                sku=$product.SKUNumber; identifying_number=$product.IdentifyingNumber
                smbios_uuid=$product.UUID
                hypervisor_present=$cs.HypervisorPresent
              } } else { $null }
              board_manufacturer = $board.Manufacturer; board_product = $board.Product
              board_version = $board.Version; board_serial_number = $board.SerialNumber
              serial_number = $bios.SerialNumber
              bios_version = (($bios.SMBIOSBIOSVersion, $bios.Version) | Where-Object { $_ } | Select-Object -First 1)
              bios_release_date = if ($bios.ReleaseDate) { ([DateTime]$bios.ReleaseDate).ToUniversalTime().ToString("o") } else { $null }
              motherboard = if ($board) { "$($board.Manufacturer) $($board.Product)" } else { $null }
              cpu_name = $cpu.Name
              cpu_manufacturer = $cpu.Manufacturer
              physical_cores = if ($processors.Count -gt 0 -and @($processors | Where-Object { -not $_.NumberOfCores }).Count -eq 0) { ($processors | Measure-Object NumberOfCores -Sum).Sum } else { $null }
              logical_processors = if ($processors.Count -gt 0 -and @($processors | Where-Object { -not $_.NumberOfLogicalProcessors }).Count -eq 0) { ($processors | Measure-Object NumberOfLogicalProcessors -Sum).Sum } else { $null }
              processors = @($processors | ForEach-Object { [pscustomobject]@{
                name=$_.Name; manufacturer=$_.Manufacturer; socket=$_.SocketDesignation
                processor_id=$_.ProcessorId; max_clock_mhz=$_.MaxClockSpeed
                physical_cores=$_.NumberOfCores; logical_processors=$_.NumberOfLogicalProcessors
              } })
              cpu_max_clock_mhz = $cpu.MaxClockSpeed
              cpu_socket = $cpu.SocketDesignation
              cpu_processor_id = $cpu.ProcessorId
              total_memory_bytes = if ($cs.TotalPhysicalMemory) { [int64]$cs.TotalPhysicalMemory } else { $null }
              available_memory_bytes = if ($os.FreePhysicalMemory) { [int64]$os.FreePhysicalMemory * 1024 } else { $null }
              tpm_present = if ($tpm) { $true } else { $null }
              tpm_enabled = if ($tpm) { [bool]$tpm.IsEnabled_InitialValue } else { $null }
            }
        """, timeoutSeconds: 12);

    internal static Dictionary<string, object?> GetHardware(Dictionary<string, object?> ps)
    {
        Dictionary<string, object?> cpu = new()
        {
            ["status"] = string.IsNullOrWhiteSpace(ps.GetValueOrDefault("cpu_name")?.ToString()) ? "unknown" : "available",
            ["source"] = "Win32_Processor",
            ["name"] = ps.GetValueOrDefault("cpu_name")?.ToString(),
            ["manufacturer"] = ps.GetValueOrDefault("cpu_manufacturer")?.ToString() ?? "",
            ["physical_cores"] = ToLong(ps.GetValueOrDefault("physical_cores")),
            ["logical_processors"] = ToLong(ps.GetValueOrDefault("logical_processors")),
            ["max_clock_mhz"] = ToLong(ps.GetValueOrDefault("cpu_max_clock_mhz")),
            ["max_clock_ghz"] = ToLong(ps.GetValueOrDefault("cpu_max_clock_mhz")) is > 0 and var mhz ? mhz / 1000d : null,
            ["clock_source"] = "Win32_Processor.MaxClockSpeed",
            ["clock_kind"] = "reported_maximum_not_instantaneous",
            ["processors"] = ps.GetValueOrDefault("processors"),
            ["socket"] = ps.GetValueOrDefault("cpu_socket")?.ToString()?.Trim(),
            ["processor_id"] = ps.GetValueOrDefault("cpu_processor_id")?.ToString()?.Trim()
        };

        return new Dictionary<string, object?>
        {
            ["manufacturer"] = ps.GetValueOrDefault("manufacturer")?.ToString() ?? "",
            ["model"] = ps.GetValueOrDefault("model")?.ToString() ?? "",
            ["system_sku"] = ps.GetValueOrDefault("system_sku"),
            ["system_family"] = ps.GetValueOrDefault("system_family"),
            ["oem_product"] = ps.GetValueOrDefault("oem_product"),
            ["baseboard"] = new Dictionary<string, object?>
            {
                ["status"] = string.IsNullOrWhiteSpace(ps.GetValueOrDefault("board_product")?.ToString()) ? "unknown" : "available",
                ["source"] = "Win32_BaseBoard",
                ["manufacturer"] = ps.GetValueOrDefault("board_manufacturer"),
                ["product"] = ps.GetValueOrDefault("board_product"),
                ["version"] = ps.GetValueOrDefault("board_version"),
                ["serial_number"] = ps.GetValueOrDefault("board_serial_number")
            },
            ["serial_number"] = ps.GetValueOrDefault("serial_number")?.ToString() ?? "",
            ["bios_version"] = ps.GetValueOrDefault("bios_version")?.ToString() ?? "",
            ["bios_release_date"] = ps.GetValueOrDefault("bios_release_date"),
            ["motherboard"] = ps.GetValueOrDefault("motherboard")?.ToString() ?? "",
            ["cpu_name"] = cpu["name"],
            ["cpu_manufacturer"] = cpu["manufacturer"],
            ["physical_cores"] = cpu["physical_cores"],
            ["logical_processors"] = cpu["logical_processors"],
            ["cpu"] = cpu,
            ["memory_total_bytes"] = ps.GetValueOrDefault("total_memory_bytes"),
            ["total_memory_bytes"] = ps.GetValueOrDefault("total_memory_bytes"),
            ["available_memory_bytes"] = ps.GetValueOrDefault("available_memory_bytes"),
            ["bios"] = new Dictionary<string, object?>
            {
                ["version"] = ps.GetValueOrDefault("bios_version"),
                ["release_date"] = ps.GetValueOrDefault("bios_release_date"),
                ["serial_number"] = ps.GetValueOrDefault("serial_number")
            },
            ["tpm_present"] = ToBool(ps.GetValueOrDefault("tpm_present")),
            ["tpm_enabled"] = ToBool(ps.GetValueOrDefault("tpm_enabled")),
            ["tpm"] = new Dictionary<string, object?>
            {
                ["present"] = ToBool(ps.GetValueOrDefault("tpm_present")),
                ["enabled"] = ToBool(ps.GetValueOrDefault("tpm_enabled"))
            },
            ["collected_at"] = DateTimeOffset.UtcNow
        };
    }

    private Dictionary<string, object?> GetAssetHardwareDetails()
    {
        return RunPowerShellObject("""
            $modules = @(); $arrays = @(); $modulesQuerySucceeded = $false; $arraysQuerySucceeded = $false
            $battery = $null; $batteries = @(); $batteryQuerySucceeded = $false
            try {
              $modules = @(Get-CimInstance Win32_PhysicalMemory -ErrorAction Stop)
              $modulesQuerySucceeded = $true
            } catch {}
            try { $arrays = @(Get-CimInstance Win32_PhysicalMemoryArray -ErrorAction Stop | Where-Object { $_.Use -eq 3 }); $arraysQuerySucceeded = $true } catch {}
            try {
              $batteries = @(Get-CimInstance Win32_Battery -ErrorAction Stop)
              $battery = $batteries | Select-Object -First 1
              $batteryQuerySucceeded = $true
            } catch {}
            $design = $null; $full = $null; $cycles = $null; $static = $null
            if ($battery -and $batteries.Count -eq 1) {
              try {
                $rows = @(Get-CimInstance -Namespace root\wmi -ClassName BatteryStaticData -ErrorAction Stop)
                if ($rows.Count -eq 1) { $static = $rows[0]; $design = $static.DesignedCapacity }
              } catch {}
              try {
                $rows = @(Get-CimInstance -Namespace root\wmi -ClassName BatteryFullChargedCapacity -ErrorAction Stop)
                if ($rows.Count -eq 1) { $full = $rows[0].FullChargedCapacity }
              } catch {}
              try {
                $rows = @(Get-CimInstance -Namespace root\wmi -ClassName BatteryCycleCount -ErrorAction Stop)
                if ($rows.Count -eq 1) { $cycles = $rows[0].CycleCount }
              } catch {}
            }
            [pscustomobject]@{
              modules = @($modules | ForEach-Object {
                [pscustomobject]@{
                  device_locator = $_.DeviceLocator; bank_label = $_.BankLabel
                  capacity_bytes = $_.Capacity; speed_mhz = $_.Speed
                  configured_speed_mhz = $_.ConfiguredClockSpeed
                  manufacturer = $_.Manufacturer; part_number = $_.PartNumber
                  serial_number = $_.SerialNumber; form_factor = $_.FormFactor
                  memory_type = if ($_.SMBIOSMemoryType) { $_.SMBIOSMemoryType } else { $_.MemoryType }
                }
              })
              memory_slots = @($arrays | ForEach-Object { $_.MemoryDevices })
              maximum_capacity_bytes = @($arrays | ForEach-Object {
                if ($_.MaxCapacityEx -gt 0) { [int64]$_.MaxCapacityEx * 1024 }
                else { $null }
              })
              memory_arrays = @($arrays | ForEach-Object { [pscustomobject]@{
                memory_devices=$_.MemoryDevices; max_capacity_raw=$_.MaxCapacity; max_capacity_ex_kib=$_.MaxCapacityEx
              } })
              arrays_query_succeeded = $arraysQuerySucceeded
              modules_query_succeeded = $modulesQuerySucceeded
              battery = [pscustomobject]@{
                query_succeeded = $batteryQuerySucceeded
                present = [bool]$battery
                status_code = if ($battery) { $battery.BatteryStatus } else { $null }
                estimated_charge_remaining = if ($battery) { $battery.EstimatedChargeRemaining } else { $null }
                design_capacity_mwh = $design
                full_charge_capacity_mwh = $full
                cycle_count = $cycles
                manufacturer = if ($static) { $static.ManufactureName } else { $null }
                model = if ($static) { $static.DeviceName } elseif ($battery) { $battery.Name } else { $null }
                serial_number = if ($static) { $static.SerialNumber } else { $null }
                device_id = if ($battery) { $battery.DeviceID } else { $null }
                part_number = $null
              }
            }
        """, timeoutSeconds: 15);
    }

    private Dictionary<string, object?> GetPhysicalDisksRaw()
    {
        return RunPowerShellObject("""
            $modern = @(); $physical = @(); $wmi = @(); $osRows = @(); $querySucceeded = $false
            try { $physical = @(Get-PhysicalDisk -ErrorAction Stop); $querySucceeded = $true } catch {}
            try { $wmi = @(Get-CimInstance Win32_DiskDrive -ErrorAction Stop); $querySucceeded = $true } catch {}
            try { $modern = @(Get-Disk -ErrorAction Stop) } catch {}
            foreach ($disk in $modern) {
              $letters = @()
              try {
                $letters = @(Get-Partition -DiskNumber $disk.Number -ErrorAction Stop |
                  Where-Object { $_.DriveLetter } | ForEach-Object { "$($_.DriveLetter):" })
              } catch {}
              $osRows += [pscustomobject]@{
                  disk_number = $disk.Number
                  unique_id = $disk.UniqueId
                  serial_number = $disk.SerialNumber
                  model = $disk.Model
                  friendly_name = $disk.FriendlyName
                  bus_type = [string]$disk.BusType
                  drive_letters = $letters
              }
            }
            [pscustomobject]@{
              query_succeeded = $querySucceeded
              physical_disks = @($physical | ForEach-Object {
                [pscustomobject]@{
                  device_id = $_.DeviceId; friendly_name = $_.FriendlyName
                  model = $_.Model; manufacturer = $_.Manufacturer
                  serial_number = $_.SerialNumber; unique_id = $_.UniqueId
                  firmware_version = $_.FirmwareVersion; size_bytes = $_.Size
                  media_type = [string]$_.MediaType; bus_type = [string]$_.BusType
                  health_status = [string]$_.HealthStatus
                  operational_status = (@($_.OperationalStatus) -join ',')
                }
              })
              os_disks = $osRows
              wmi_disks = @($wmi | ForEach-Object {
                [pscustomobject]@{
                  disk_number = $_.Index; device_id = $_.DeviceID
                  pnp_device_id = $_.PNPDeviceID
                  model = $_.Model; manufacturer = $_.Manufacturer
                  serial_number = $_.SerialNumber; firmware_version = $_.FirmwareRevision
                  size_bytes = $_.Size; media_type = $_.MediaType
                  bus_type = $_.InterfaceType; health_status = $null
                  operational_status = $_.Status
                }
              })
            }
        """, timeoutSeconds: 18);
    }

    private Dictionary<string, object?> GetNetwork()
    {
        var adapters = NetworkInterface.GetAllNetworkInterfaces()
            .Where(n => n.NetworkInterfaceType != NetworkInterfaceType.Loopback)
            .Select(n =>
            {
                IPInterfaceProperties props = n.GetIPProperties();
                List<string> ipv4 = props.UnicastAddresses
                    .Where(a => a.Address.AddressFamily == AddressFamily.InterNetwork && !IPAddressIsLoopback(a.Address.ToString()))
                    .Select(a => a.Address.ToString())
                    .Distinct()
                    .ToList();
                List<string> ipv6 = props.UnicastAddresses
                    .Where(a => a.Address.AddressFamily == AddressFamily.InterNetworkV6)
                    .Select(a => a.Address.ToString())
                    .Distinct()
                    .ToList();
                return new Dictionary<string, object?>
                {
                    ["name"] = n.Name,
                    ["description"] = n.Description,
                    ["status"] = n.OperationalStatus.ToString(),
                    ["mac_address"] = FormatMac(n.GetPhysicalAddress().ToString()),
                    ["mac"] = FormatMac(n.GetPhysicalAddress().ToString()),
                    ["ipv4_addresses"] = ipv4,
                    ["ipv6_addresses"] = ipv6,
                    ["ips"] = ipv4,
                    ["gateway"] = props.GatewayAddresses.FirstOrDefault()?.Address.ToString(),
                    ["dns_servers"] = props.DnsAddresses.Select(a => a.ToString()).Distinct().ToList(),
                    ["dns"] = props.DnsAddresses.Select(a => a.ToString()).Distinct().ToList(),
                    ["link_speed"] = n.Speed > 0 ? n.Speed : null,
                    ["adapter_type"] = n.NetworkInterfaceType.ToString(),
                    ["type"] = n.NetworkInterfaceType.ToString()
                };
            })
            .ToList();

        List<Dictionary<string, object?>> activeAdapters = adapters.Where(a => Equals(a.GetValueOrDefault("status"), "Up")).ToList();
        List<string> ips = activeAdapters.SelectMany(a => AsStringList(a.GetValueOrDefault("ipv4_addresses"))).Distinct().ToList();
        Dictionary<string, object?>? primaryAdapter = activeAdapters.FirstOrDefault(a => !string.IsNullOrWhiteSpace(a.GetValueOrDefault("gateway")?.ToString())) ?? activeAdapters.FirstOrDefault();

        return new Dictionary<string, object?>
        {
            ["ips"] = ips,
            ["primary_ip"] = ips.FirstOrDefault(),
            ["primary_mac"] = primaryAdapter?.GetValueOrDefault("mac_address"),
            ["default_gateway"] = primaryAdapter?.GetValueOrDefault("gateway"),
            ["dns_servers"] = adapters.SelectMany(a => AsStringList(a.GetValueOrDefault("dns_servers"))).Distinct().ToList(),
            ["mac_addresses"] = adapters.Select(a => a.GetValueOrDefault("mac_address")?.ToString()).Where(v => !string.IsNullOrWhiteSpace(v)).Distinct().ToList(),
            ["adapters"] = adapters,
            ["interfaces"] = adapters,
            ["collected_at"] = DateTimeOffset.UtcNow
        };
    }

    private T CollectSection<T>(string section, Func<T> collect, T fallback)
    {
        Stopwatch duration = Stopwatch.StartNew();
        LogSection($"collection.{section}.started", $"{section} collection started.", null);
        try
        {
            T result = collect();
            LogSection($"collection.{section}.completed", $"{section} collection completed.", new { duration_ms = duration.ElapsedMilliseconds, result = DescribeSectionResult(result) });
            return result;
        }
        catch (Exception ex)
        {
            LogSection($"collection.{section}.failed", ex.Message, new { exception = ex.ToString() }, "error");
            return fallback;
        }
    }

    private void LogSection(string eventType, string message, object? data = null, string level = "info")
    {
        try
        {
            _logger.LogAsync(eventType, message, data, CancellationToken.None, level).GetAwaiter().GetResult();
        }
        catch
        {
            // Collection logging must never stop the agent.
        }
    }

    private static object DescribeSectionResult(object? result)
    {
        return result switch
        {
            null => new { count = 0 },
            System.Collections.ICollection collection => new { count = collection.Count },
            IDictionary<string, object?> dict => new { keys = dict.Keys.ToArray() },
            _ => new { type = result.GetType().Name }
        };
    }

    private static Dictionary<string, object?> BuildAgentMetadata(AgentConfig config, FileVersionDetails trayVersion, FileVersionDetails updaterVersion)
    {
        return new Dictionary<string, object?>
        {
            ["version"] = NormalizeFunctionalVersion(config.AgentVersion),
            ["tray_version"] = trayVersion.FunctionalVersion,
            ["updater_version"] = updaterVersion.FunctionalVersion,
            ["informational_version"] = updaterVersion.InformationalVersion,
            ["build_id"] = updaterVersion.BuildId,
            ["git_commit"] = updaterVersion.GitCommit,
            ["mode"] = "dotnet-service",
            ["install_mode"] = "dotnet-service",
            ["install_path"] = config.InstallPath,
            ["config_path"] = Environment.GetEnvironmentVariable("NIGHTOWL_AGENT_CONFIG") ?? NightOwlPaths.Current.ConfigPath,
            ["log_path"] = Path.GetDirectoryName(config.LogPath),
            ["log_file"] = config.LogPath,
            ["service_name"] = NightOwlPaths.ServiceName,
            ["service_status"] = "Running",
            ["service_start_type"] = "Automatic",
            ["service_account"] = "LocalSystem",
            ["heartbeat_url"] = config.HeartbeatUrl,
            ["jobs_pull_url"] = config.JobsPullUrl,
            ["jobs_result_url"] = config.JobsResultUrl,
            ["collection_endpoints"] = new Dictionary<string, object?>
            {
                ["collectUrl"] = config.CollectUrl
            },
            ["runtime"] = ".NET",
            ["runtime_version"] = Environment.Version.ToString()
        };
    }

    private static FileVersionDetails GetFileVersionDetails(string path)
    {
        try
        {
            if (!File.Exists(path))
            {
                return FileVersionDetails.Empty;
            }
            FileVersionInfo info = FileVersionInfo.GetVersionInfo(path);
            string informational = info.ProductVersion ?? info.FileVersion ?? "";
            string functional = NormalizeFunctionalVersion(informational);
            if (string.IsNullOrWhiteSpace(functional))
            {
                functional = NormalizeFunctionalVersion(info.FileVersion ?? "");
            }
            string metadata = "";
            int plusIndex = informational.IndexOf('+');
            if (plusIndex >= 0 && plusIndex + 1 < informational.Length)
            {
                metadata = informational[(plusIndex + 1)..];
            }
            string[] metadataParts = metadata.Split('.', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
            return new FileVersionDetails(
                functional,
                informational,
                metadataParts.ElementAtOrDefault(0) ?? "",
                metadataParts.LastOrDefault() ?? "");
        }
        catch
        {
            return FileVersionDetails.Empty;
        }
    }

    private static string NormalizeFunctionalVersion(string value)
    {
        if (string.IsNullOrWhiteSpace(value))
        {
            return "";
        }
        string trimmed = value.Trim();
        int plusIndex = trimmed.IndexOf('+');
        if (plusIndex >= 0)
        {
            trimmed = trimmed[..plusIndex];
        }
        return trimmed.Length <= 50 ? trimmed : trimmed[..50];
    }

    private sealed record FileVersionDetails(string FunctionalVersion, string InformationalVersion, string BuildId, string GitCommit)
    {
        public static FileVersionDetails Empty { get; } = new("", "", "", "");
    }

    private static void ReadUninstallKey(List<Dictionary<string, object?>> rows, RegistryView view, string architecture, string source)
    {
        using RegistryKey baseKey = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, view);
        using RegistryKey? uninstall = baseKey.OpenSubKey(@"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall");
        if (uninstall is null)
        {
            return;
        }

        foreach (string subKeyName in uninstall.GetSubKeyNames())
        {
            using RegistryKey? app = uninstall.OpenSubKey(subKeyName);
            if (app is null)
            {
                continue;
            }

            string name = app.GetValue("DisplayName")?.ToString() ?? "";
            if (string.IsNullOrWhiteSpace(name))
            {
                continue;
            }

            string? installDate = NormalizeInstallDate(app.GetValue("InstallDate")?.ToString());
            rows.Add(new Dictionary<string, object?>
            {
                ["display_name"] = name,
                ["name"] = name,
                ["display_version"] = app.GetValue("DisplayVersion")?.ToString() ?? "",
                ["version"] = app.GetValue("DisplayVersion")?.ToString() ?? "",
                ["publisher"] = app.GetValue("Publisher")?.ToString() ?? "",
                ["install_date"] = installDate,
                ["install_location"] = app.GetValue("InstallLocation")?.ToString() ?? "",
                ["uninstall_string"] = app.GetValue("UninstallString")?.ToString() ?? "",
                ["quiet_uninstall_string"] = app.GetValue("QuietUninstallString")?.ToString() ?? "",
                ["estimated_size"] = app.GetValue("EstimatedSize"),
                ["estimated_size_kb"] = app.GetValue("EstimatedSize"),
                ["registry_key"] = subKeyName,
                ["registry_hive"] = source,
                ["source"] = source,
                ["architecture"] = architecture,
                ["product_code"] = Guid.TryParse(subKeyName.Trim('{', '}'), out _) ? subKeyName : "",
                ["detected_at"] = DateTimeOffset.UtcNow
            });
        }
    }

    private static Dictionary<string, object?> GetDefenderStatus()
    {
        Dictionary<string, object?> result = RunPowerShellObject("""
            try {
              $mp = Get-MpComputerStatus -ErrorAction Stop
              [pscustomobject]@{
                defender_present = $true
                defender_enabled = [bool]$mp.AntivirusEnabled
                realtime_protection_enabled = [bool]$mp.RealTimeProtectionEnabled
                antivirus_signature_version = $mp.AntivirusSignatureVersion
                antivirus_signature_last_updated = if ($mp.AntivirusSignatureLastUpdated) { ([DateTime]$mp.AntivirusSignatureLastUpdated).ToUniversalTime().ToString("o") } else { $null }
                antispyware_signature_version = $mp.AntispywareSignatureVersion
                last_quick_scan = if ($mp.QuickScanEndTime) { ([DateTime]$mp.QuickScanEndTime).ToUniversalTime().ToString("o") } else { $null }
                last_full_scan = if ($mp.FullScanEndTime) { ([DateTime]$mp.FullScanEndTime).ToUniversalTime().ToString("o") } else { $null }
                engine_version = $mp.AMEngineVersion
                product_version = $mp.AMProductVersion
              }
            } catch {
              [pscustomobject]@{ defender_present = $null; error = 'collection_failed' }
            }
        """, timeoutSeconds: 10);
        return result;
    }

    private static Dictionary<string, object?> GetFirewallStatus()
    {
        Dictionary<string, object?> result = RunPowerShellObject("""
            $profiles = Get-NetFirewallProfile -ErrorAction SilentlyContinue
            [pscustomobject]@{
              domain_enabled = [bool](($profiles | Where-Object Name -eq "Domain" | Select-Object -First 1).Enabled)
              private_enabled = [bool](($profiles | Where-Object Name -eq "Private" | Select-Object -First 1).Enabled)
              public_enabled = [bool](($profiles | Where-Object Name -eq "Public" | Select-Object -First 1).Enabled)
            }
        """, timeoutSeconds: 8);
        return result.Count == 0
            ? new Dictionary<string, object?> { ["domain_enabled"] = null, ["private_enabled"] = null, ["public_enabled"] = null }
            : result;
    }

    private static List<Dictionary<string, object?>> GetAntivirusProducts()
    {
        List<Dictionary<string, object?>> products = RunPowerShellList("""
            try {
              Get-CimInstance -Namespace root/SecurityCenter2 -ClassName AntivirusProduct -ErrorAction Stop |
                ForEach-Object {
                  [pscustomobject]@{
                    name = $_.displayName
                    instance_guid = $_.instanceGuid
                    path_to_signed_product_exe = $_.pathToSignedProductExe
                    product_state = $_.productState
                  }
                }
            } catch { @() }
        """, timeoutSeconds: 8);
        return products;
    }

    private static Dictionary<string, object?> GetBitLockerSummary()
    {
        List<Dictionary<string, object?>> volumes = RunPowerShellList("""
            try {
              Get-BitLockerVolume -ErrorAction Stop | ForEach-Object {
                [pscustomobject]@{
                  mount_point = $_.MountPoint
                  protection_status = $_.ProtectionStatus.ToString()
                  volume_status = $_.VolumeStatus.ToString()
                  encryption_percentage = $_.EncryptionPercentage
                }
              }
            } catch { @() }
        """, timeoutSeconds: 8);
        int protectedCount = volumes.Count(v => string.Equals(v.GetValueOrDefault("protection_status")?.ToString(), "On", StringComparison.OrdinalIgnoreCase));
        return new Dictionary<string, object?>
        {
            ["volumes"] = volumes,
            ["protected_count"] = protectedCount,
            ["total_count"] = volumes.Count,
            ["status"] = volumes.Count == 0 ? "unknown" : protectedCount == volumes.Count ? "protected" : "attention"
        };
    }

    private static Dictionary<string, string> GetBitLockerMap(Dictionary<string, object?>? summary = null)
    {
        Dictionary<string, string> result = new(StringComparer.OrdinalIgnoreCase);
        foreach (Dictionary<string, object?> row in AsDictList((summary ?? GetBitLockerSummary()).GetValueOrDefault("volumes")))
        {
            string mount = row.GetValueOrDefault("mount_point")?.ToString() ?? "";
            string key = mount.TrimEnd('\\', ':').ToUpperInvariant();
            if (!string.IsNullOrWhiteSpace(key))
            {
                result[key] = row.GetValueOrDefault("protection_status")?.ToString() ?? "unknown";
            }
        }
        return result;
    }

    private static Dictionary<string, string> GetVolumeHealthMap()
    {
        Dictionary<string, string> result = new(StringComparer.OrdinalIgnoreCase);
        foreach (Dictionary<string, object?> row in RunPowerShellList("""
            try {
              Get-Volume -ErrorAction Stop | Where-Object DriveLetter | ForEach-Object {
                [pscustomobject]@{ drive_letter = $_.DriveLetter; health_status = $_.HealthStatus.ToString() }
              }
            } catch { @() }
        """, timeoutSeconds: 8))
        {
            string key = row.GetValueOrDefault("drive_letter")?.ToString() ?? "";
            if (!string.IsNullOrWhiteSpace(key))
            {
                result[key] = row.GetValueOrDefault("health_status")?.ToString() ?? "unknown";
            }
        }
        return result;
    }

    private static List<string> GetLocalAdmins()
    {
        List<Dictionary<string, object?>> rows = RunPowerShellList("""
            try {
              Get-LocalGroupMember -Group Administrators -ErrorAction Stop |
                ForEach-Object { [pscustomobject]@{ name = $_.Name; object_class = $_.ObjectClass; principal_source = $_.PrincipalSource.ToString() } }
            } catch { @() }
        """, timeoutSeconds: 8);
        return rows
            .Select(row => row.GetValueOrDefault("name")?.ToString() ?? "")
            .Where(name => !string.IsNullOrWhiteSpace(name))
            .Distinct(StringComparer.OrdinalIgnoreCase)
            .OrderBy(name => name)
            .ToList();
    }

    private static bool IsRdpEnabled()
    {
        try
        {
            using RegistryKey? key = Registry.LocalMachine.OpenSubKey(@"SYSTEM\CurrentControlSet\Control\Terminal Server");
            return Convert.ToInt32(key?.GetValue("fDenyTSConnections") ?? 1, CultureInfo.InvariantCulture) == 0;
        }
        catch
        {
            return false;
        }
    }

    private static bool? IsUacEnabled()
    {
        try
        {
            using RegistryKey? key = Registry.LocalMachine.OpenSubKey(@"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System");
            return Convert.ToInt32(key?.GetValue("EnableLUA") ?? 0, CultureInfo.InvariantCulture) == 1;
        }
        catch
        {
            return null;
        }
    }

    private static Dictionary<string, object?> GetWindowsUpdateInfo()
    {
        Dictionary<string, object?> info = RunPowerShellObject("""
            $pending = $null
            $pendingError = $null
            try {
              $session = New-Object -ComObject Microsoft.Update.Session
              $searcher = $session.CreateUpdateSearcher()
              $result = $searcher.Search("IsInstalled=0 and IsHidden=0")
              $pending = $result.Updates.Count
            } catch {
              $pendingError = $_.Exception.Message
            }
            $ux = Get-ItemProperty -Path "HKLM:\SOFTWARE\Microsoft\WindowsUpdate\UX\Settings" -ErrorAction SilentlyContinue
            [pscustomobject]@{
              last_windows_update_check = $ux.LastSuccessfulScanTime
              last_windows_update_install = $ux.LastSuccessfulInstallTime
              pending_updates_count = $pending
              pending_updates_error = $pendingError
              servicing_stack_info = $null
            }
        """, timeoutSeconds: 15);
        return info;
    }

    private static List<Dictionary<string, object?>> GetInstalledHotfixes()
    {
        return RunPowerShellList("""
            try {
              Get-HotFix -ErrorAction Stop |
                Sort-Object InstalledOn -Descending |
                Select-Object -First 150 |
                ForEach-Object {
                  [pscustomobject]@{
                    hotfix_id = $_.HotFixID
                    description = $_.Description
                    installed_by = $_.InstalledBy
                    installed_on = if ($_.InstalledOn) { ([DateTime]$_.InstalledOn).ToUniversalTime().ToString("o") } else { $null }
                  }
                }
            } catch { @() }
        """, timeoutSeconds: 12);
    }

    private static Dictionary<string, object?> RunPowerShellObject(string script, int timeoutSeconds)
    {
        object? value = RunPowerShellJson(script, timeoutSeconds);
        if (value is Dictionary<string, object?> dict)
        {
            return dict;
        }
        return new Dictionary<string, object?>();
    }

    private static List<Dictionary<string, object?>> RunPowerShellList(string script, int timeoutSeconds)
    {
        object? value = RunPowerShellJson(script, timeoutSeconds);
        return AsDictList(value);
    }

    private static readonly AsyncLocal<CancellationToken> JobCancellation = new();
    internal static IDisposable WithJobCancellation(CancellationToken token) => new CollectionCancellation(token);
    private sealed class CollectionCancellation : IDisposable
    {
        private readonly CancellationToken _previous = JobCancellation.Value;
        internal CollectionCancellation(CancellationToken token) { JobCancellation.Value=token; }
        public void Dispose() { JobCancellation.Value=_previous; }
    }

    internal static object? RunPowerShellJson(string script, int timeoutSeconds)
    {
        string command = "$ErrorActionPreference='SilentlyContinue'; " + script + " | ConvertTo-Json -Depth 8 -Compress";
        string encodedCommand = Convert.ToBase64String(Encoding.Unicode.GetBytes(command));
        using Process process = new()
        {
            StartInfo = new ProcessStartInfo
            {
                FileName = "powershell.exe",
                Arguments = "-NoProfile -ExecutionPolicy Bypass -EncodedCommand " + encodedCommand,
                UseShellExecute = false,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                CreateNoWindow = true
            }
        };

        JobCancellation.Value.ThrowIfCancellationRequested();
        process.Start();
        Interlocked.Increment(ref _powerShellStarted);
        Task<string> stdout = process.StandardOutput.ReadToEndAsync();
        Task<string> stderr = process.StandardError.ReadToEndAsync();
        using CancellationTokenSource budget = CancellationTokenSource.CreateLinkedTokenSource(JobCancellation.Value);
        budget.CancelAfter(TimeSpan.FromSeconds(timeoutSeconds));
        try { process.WaitForExitAsync(budget.Token).GetAwaiter().GetResult(); }
        catch (OperationCanceledException)
        {
            try
            {
                process.Kill(entireProcessTree: true);
            }
            catch
            {
                // Do not release collector ownership while a child may still be running.
            }
            process.WaitForExit();
            // Caller cancellation aborts the job; an enrichment budget remains missing evidence.
            JobCancellation.Value.ThrowIfCancellationRequested();
            return null;
        }

        string output = stdout.GetAwaiter().GetResult();
        _ = stderr.GetAwaiter().GetResult();
        if (process.ExitCode != 0) return null;
        if (string.IsNullOrWhiteSpace(output))
        {
            return null;
        }

        try
        {
            using JsonDocument doc = JsonDocument.Parse(output);
            return ConvertJsonElement(doc.RootElement);
        }
        catch
        {
            return null;
        }
    }

    private static object? ConvertJsonElement(JsonElement element)
    {
        switch (element.ValueKind)
        {
            case JsonValueKind.Object:
                Dictionary<string, object?> dict = new(StringComparer.OrdinalIgnoreCase);
                foreach (JsonProperty property in element.EnumerateObject())
                {
                    dict[ToSnakeCase(property.Name)] = ConvertJsonElement(property.Value);
                }
                return dict;
            case JsonValueKind.Array:
                return element.EnumerateArray().Select(ConvertJsonElement).ToList();
            case JsonValueKind.String:
                return element.GetString();
            case JsonValueKind.Number:
                if (element.TryGetInt64(out long longValue))
                {
                    return longValue;
                }
                if (element.TryGetDouble(out double doubleValue))
                {
                    return doubleValue;
                }
                return element.GetRawText();
            case JsonValueKind.True:
                return true;
            case JsonValueKind.False:
                return false;
            default:
                return null;
        }
    }

    private static string ToSnakeCase(string value)
    {
        if (string.IsNullOrWhiteSpace(value))
        {
            return value;
        }

        List<char> chars = new(value.Length + 8);
        for (int i = 0; i < value.Length; i++)
        {
            char c = value[i];
            if (char.IsUpper(c) && i > 0 && value[i - 1] != '_')
            {
                chars.Add('_');
            }
            chars.Add(char.ToLowerInvariant(c));
        }
        return new string(chars.ToArray());
    }

    private static List<string> AsStringList(object? value)
    {
        if (value is List<string> strings)
        {
            return strings;
        }
        if (value is IEnumerable<string> enumerable)
        {
            return enumerable.ToList();
        }
        if (value is IEnumerable<object?> objects)
        {
            return objects.Select(item => item?.ToString() ?? "").Where(item => !string.IsNullOrWhiteSpace(item)).ToList();
        }
        return new List<string>();
    }

    private static List<Dictionary<string, object?>> AsDictList(object? value)
    {
        if (value is List<Dictionary<string, object?>> dicts)
        {
            return dicts;
        }
        if (value is Dictionary<string, object?> dict)
        {
            return new List<Dictionary<string, object?>> { dict };
        }
        if (value is IEnumerable<object?> objects)
        {
            return objects
                .Select(AsDict)
                .Where(dict => dict.Count > 0)
                .ToList();
        }
        return new List<Dictionary<string, object?>>();
    }

    private static Dictionary<string, object?> AsDict(object? value)
    {
        if (value is Dictionary<string, object?> dict)
        {
            return dict;
        }
        return new Dictionary<string, object?>();
    }

    private static long? ToLong(object? value)
    {
        if (value is null)
        {
            return null;
        }
        if (value is long longValue)
        {
            return longValue;
        }
        if (long.TryParse(value.ToString(), NumberStyles.Any, CultureInfo.InvariantCulture, out long parsed))
        {
            return parsed;
        }
        return null;
    }

    private static bool? ToBool(object? value)
    {
        if (value is null)
        {
            return null;
        }
        if (value is bool boolValue)
        {
            return boolValue;
        }
        if (bool.TryParse(value.ToString(), out bool parsed))
        {
            return parsed;
        }
        return null;
    }

    private static bool IPAddressIsLoopback(string address)
    {
        return address.StartsWith("127.", StringComparison.Ordinal);
    }

    private static string TryGetFqdn()
    {
        try
        {
            return System.Net.Dns.GetHostEntry(Environment.MachineName).HostName;
        }
        catch
        {
            return Environment.MachineName;
        }
    }

    private static string FormatMac(string value)
    {
        if (string.IsNullOrWhiteSpace(value) || value.Length < 12)
        {
            return value;
        }
        return string.Join(":", Enumerable.Range(0, value.Length / 2).Select(i => value.Substring(i * 2, 2)));
    }

    private static string NormalizeKey(object? value)
    {
        return (value?.ToString() ?? "").Trim().ToLowerInvariant();
    }

    private static string? NormalizeInstallDate(string? value)
    {
        if (string.IsNullOrWhiteSpace(value))
        {
            return null;
        }
        if (DateTime.TryParseExact(value, "yyyyMMdd", CultureInfo.InvariantCulture, DateTimeStyles.AssumeLocal, out DateTime parsed))
        {
            return parsed.ToUniversalTime().ToString("o", CultureInfo.InvariantCulture);
        }
        return value;
    }
}
