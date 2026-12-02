using System.Diagnostics;
using System.Security.Cryptography;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.Json.Serialization;
using NightOwl.Agent.Shared;
using NightOwl.Agent.Windows.Models;

namespace NightOwl.Agent.Windows.Jobs;

/// <summary>Applies only approved, machine-scoped printer profile snapshots.</summary>
public sealed class PrinterProfileOperationAgent : IPrinterProfileOperationAction
{
    private const int ProcessTimeoutSeconds = 110;
    private const int MaxOutputBytes = 32 * 1024;
    private static readonly JsonSerializerOptions Json = new(JsonSerializerDefaults.Web)
    { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping };
    private static readonly object OwnershipGate = new();

    private const string Script = @"
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$p = ConvertFrom-Json -InputObject ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($env:NIGHTOWL_PRINTER_OPERATION)))
$profile = ConvertFrom-Json -InputObject $p.profile_snapshot_json
$c = $profile.configuration.connection
$d = $profile.configuration.driver
$queue = if ($c.type -eq 'shared_unc') { [string]$c.path } else { [string]$c.queue_name }
$printers = @(Get-Printer -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.Name, $queue, [StringComparison]::OrdinalIgnoreCase) })
if ($printers.Count -gt 1) { throw 'printer_queue_ambiguous' }
$printer = if ($printers.Count -eq 1) { $printers[0] } else { $null }
function Test-ProfileDriver($candidate) {
  if (-not $candidate) { return $false }
  if ($d.strategy -eq 'server_managed') { return $true }
  return [string]::Equals([string]$candidate.DriverName, [string]$d.name, [StringComparison]::OrdinalIgnoreCase)
}
function Test-TcpPort($candidate) {
  if (-not $candidate -or -not [string]::Equals([string]$candidate.PrinterHostAddress, [string]$c.address, [StringComparison]::OrdinalIgnoreCase)) { return $false }
  if ($c.protocol -eq 'raw') {
    return ([int]$candidate.PortNumber -eq [int]$c.protocol_parameters.port)
  }
  if ($c.protocol -eq 'lpr') {
    return ([int]$candidate.PortNumber -eq 515 -and
      [string]::Equals([string]$candidate.LprQueueName, [string]$c.protocol_parameters.remote_queue_name, [StringComparison]::Ordinal) -and
      [bool]$candidate.LprByteCounting -eq [bool]$c.protocol_parameters.byte_counting)
  }
  return $false
}
if ($p.operation -eq 'verify') {
  if (-not $printer -and $c.type -eq 'shared_unc' -and $p.owned_state -in @('pending_logon','pending_remove')) {
    $state = 'pending_logon'; $connectionState = 'unknown'; $requiresLogon = $true
  } elseif (-not $printer) { $state = 'not_present'; $connectionState = 'absent'; $requiresLogon = $false }
  else {
    if (-not (Test-ProfileDriver $printer)) { throw 'printer_profile_state_mismatch' }
    if ($c.type -eq 'tcp_ip') {
      $actualPort = @(Get-PrinterPort -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.Name, [string]$printer.PortName, [StringComparison]::OrdinalIgnoreCase) })
      if ($actualPort.Count -ne 1 -or -not (Test-TcpPort $actualPort[0])) { throw 'printer_profile_state_mismatch' }
    }
    $state = 'verified'; $connectionState = 'present'; $requiresLogon = $false
  }
  $result = @{schema_version=1;action_id='printer_profile_operation';action_version=1;success=$true;machine_id=$p.machine_id;profile_id=$profile.profile_id;revision=$profile.revision;configuration_sha256=$profile.configuration_sha256;operation=$p.operation;state=$state;queue_name=$queue;connection_state=$connectionState;changed=$false;requires_logon=$requiresLogon;error_code=''}
  $result | ConvertTo-Json -Compress -Depth 10
  exit 0
}
$knownPolicy = $false
$policyRoot = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows NT\Printers'
if (Test-Path -LiteralPath $policyRoot) {
  try {
    $keys = @(Get-Item -LiteralPath $policyRoot -ErrorAction Stop) + @(Get-ChildItem -LiteralPath $policyRoot -Recurse -ErrorAction Stop)
    if ($keys.Count -gt 4096) { throw 'printer_policy_inspection_incomplete' }
    foreach ($key in $keys) {
      $values = Get-ItemProperty -LiteralPath $key.PSPath -ErrorAction Stop
      if ($values) { foreach ($property in $values.PSObject.Properties) {
        if ($property.Value -is [string] -and [string]::Equals($property.Value, $queue, [StringComparison]::OrdinalIgnoreCase)) { $knownPolicy = $true }
      } }
    }
  } catch { throw 'printer_policy_inspection_incomplete' }
}
if ($knownPolicy) { throw 'printer_gpo_managed_conflict' }
if ($p.operation -ne 'install' -and -not $p.owned) { throw 'printer_not_owned_by_nightowl' }
if ($printer -and -not $p.owned -and $p.operation -eq 'install') { throw 'printer_external_management_conflict' }
if ($c.type -eq 'shared_unc') {
  if ($d.strategy -notin @('server_managed','preinstalled')) { throw 'printer_driver_strategy_unsupported' }
  if ($p.operation -ne 'remove' -and $d.strategy -eq 'preinstalled') {
    $drivers = @(Get-PrinterDriver -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.Name, [string]$d.name, [StringComparison]::OrdinalIgnoreCase) })
    if (-not $drivers) { throw 'printer_driver_unavailable' }
    $expected = switch ([string]$d.architecture) { 'x64' {'Windows x64'} 'x86' {'Windows NT x86'} 'arm64' {'Windows ARM64'} default {''} }
    if (-not $expected -or -not ($drivers | Where-Object { $_.PrinterEnvironment -eq $expected })) { throw 'printer_driver_architecture_unverified' }
  }
  if ($p.operation -eq 'install' -and $printer -and $p.owned -and $p.owned_configuration_sha256 -eq $profile.configuration_sha256) {
    $state = 'verified'; $connectionState = 'present'; $changed = $false; $requiresLogon = $false
  } else {
  if ($p.operation -eq 'remove') { $verb = '/gd' } else { $verb = '/ga' }
  $exe = Join-Path $env:SystemRoot 'System32\rundll32.exe'
  & $exe 'printui.dll,PrintUIEntry' $verb ('/n' + $queue) | Out-Null
  if ($LASTEXITCODE -ne 0) { throw 'printer_connection_request_failed' }
  $state = 'pending_logon'; $connectionState = 'unknown'; $changed = if ($p.operation -eq 'remove') { $p.owned_state -ne 'pending_remove' } else { -not ($p.owned -and $p.owned_configuration_sha256 -eq $profile.configuration_sha256 -and $printer) }; $requiresLogon = $true
  }
} elseif ($c.type -eq 'tcp_ip') {
  if ($d.strategy -ne 'preinstalled') { throw 'printer_driver_strategy_unsupported' }
  $drivers = @(Get-PrinterDriver -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.Name, [string]$d.name, [StringComparison]::OrdinalIgnoreCase) })
  if (-not $drivers) { throw 'printer_driver_unavailable' }
  $expected = switch ([string]$d.architecture) { 'x64' {'Windows x64'} 'x86' {'Windows NT x86'} 'arm64' {'Windows ARM64'} default {''} }
  if ($p.operation -ne 'remove' -and (-not $expected -or -not ($drivers | Where-Object { $_.PrinterEnvironment -eq $expected }))) { throw 'printer_driver_architecture_unverified' }
  $port = [string]$p.port_name
  $ports = @(Get-PrinterPort -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.Name, $port, [StringComparison]::OrdinalIgnoreCase) })
  $oldPortName = [string]$p.owned_port_name
  if ($p.operation -eq 'remove') {
    $changed = $null -ne $printer
    if ($printer) { Remove-Printer -Name $queue -Confirm:$false -ErrorAction Stop }
    foreach ($removePort in (@($oldPortName) | Where-Object { $_ })) {
      $remaining = @(Get-Printer -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.PortName, $removePort, [StringComparison]::OrdinalIgnoreCase) })
      $foundPort = @(Get-PrinterPort -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.Name, $removePort, [StringComparison]::OrdinalIgnoreCase) })
      if (-not $remaining -and $foundPort) { Remove-PrinterPort -Name $removePort -Confirm:$false -ErrorAction Stop }
    }
    $check = @(Get-Printer -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.Name, $queue, [StringComparison]::OrdinalIgnoreCase) })
    if ($check) { throw 'printer_removal_unconfirmed' }
    $state = 'removed'; $connectionState = 'absent'; $requiresLogon = $false
  } else {
    if ($p.operation -eq 'install' -and $printer -and -not $p.owned) { throw 'printer_external_management_conflict' }
    $wasExact = $printer -and $printer.DriverName -eq $d.name -and $printer.PortName -eq $port
    if ($ports -and -not (Test-TcpPort $ports[0])) { throw 'printer_port_configuration_conflict' }
    if (-not $ports) {
      if ($c.protocol -eq 'raw') { Add-PrinterPort -Name $port -PrinterHostAddress ([string]$c.address) -PortNumber ([int]$c.protocol_parameters.port) -ErrorAction Stop | Out-Null }
      elseif ($c.protocol -eq 'lpr' -and [int]$c.protocol_parameters.port -eq 515) { Add-PrinterPort -Name $port -LprHostAddress ([string]$c.address) -LprQueueName ([string]$c.protocol_parameters.remote_queue_name) -LprByteCounting ([bool]$c.protocol_parameters.byte_counting) -ErrorAction Stop | Out-Null }
      else { throw 'printer_protocol_unsupported' }
      $createdPort = @(Get-PrinterPort -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.Name, $port, [StringComparison]::OrdinalIgnoreCase) })
      if ($createdPort.Count -ne 1 -or -not (Test-TcpPort $createdPort[0])) { throw 'printer_port_configuration_conflict' }
    }
    if ($printer) { Set-Printer -Name $queue -DriverName ([string]$d.name) -PortName $port -ErrorAction Stop }
    else { Add-Printer -Name $queue -DriverName ([string]$d.name) -PortName $port -ErrorAction Stop | Out-Null }
    $check = @(Get-Printer -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.Name, $queue, [StringComparison]::OrdinalIgnoreCase) })
    if ($check.Count -ne 1 -or $check[0].DriverName -ne $d.name -or $check[0].PortName -ne $port) { throw 'printer_install_unconfirmed' }
    if ($oldPortName -and $oldPortName -ne $port) {
      $oldUsers = @(Get-Printer -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.PortName, $oldPortName, [StringComparison]::OrdinalIgnoreCase) })
      $oldPort = @(Get-PrinterPort -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.Name, $oldPortName, [StringComparison]::OrdinalIgnoreCase) })
      if (-not $oldUsers -and $oldPort) { Remove-PrinterPort -Name $oldPortName -Confirm:$false -ErrorAction Stop }
    }
    $state = 'verified'; $connectionState = 'present'; $changed = -not ($wasExact -and $ports); $requiresLogon = $false
  }
} else { throw 'printer_connection_unsupported' }
$result = @{schema_version=1;action_id='printer_profile_operation';action_version=1;success=$true;machine_id=$p.machine_id;profile_id=$profile.profile_id;revision=$profile.revision;configuration_sha256=$profile.configuration_sha256;operation=$p.operation;state=$state;queue_name=$queue;connection_state=$connectionState;changed=$changed;requires_logon=$requiresLogon;error_code=''}
$result | ConvertTo-Json -Compress -Depth 10
";

    public static bool CanAdvertise(AgentConfig config)
    {
        if (!OperatingSystem.IsWindows() || !config.OperationalActionsEnabled ||
            !config.AllowedJobTypes.Contains("operational_action", StringComparer.Ordinal) ||
            !config.AllowedOperationalActions.Contains("printer_profile_operation", StringComparer.Ordinal)) return false;
        try { return new System.Security.Principal.WindowsPrincipal(System.Security.Principal.WindowsIdentity.GetCurrent())
                .IsInRole(System.Security.Principal.WindowsBuiltInRole.Administrator); }
        catch (Exception) { return false; }
    }

    public object Execute(AgentConfig config, AgentJobRequest job, PrinterProfileOperationRequest request, CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested();
        if (!CanAdvertise(config)) throw new InvalidOperationException("printer_operation_not_authorized_locally");
        using JsonDocument snapshot = JsonDocument.Parse(request.ProfileSnapshotJson);
        JsonElement profile = snapshot.RootElement;
        ValidateSnapshot(profile);
        string connectionType = profile.GetProperty("configuration").GetProperty("connection").GetProperty("type").GetString()!;
        string queueName = connectionType == "shared_unc"
            ? profile.GetProperty("configuration").GetProperty("connection").GetProperty("path").GetString()!
            : profile.GetProperty("configuration").GetProperty("connection").GetProperty("queue_name").GetString()!;
        string key = connectionType + ":" + queueName.ToUpperInvariant();
        string stateRoot = Path.Combine(config.JobsPath, "printer-profile-operations");
        Directory.CreateDirectory(stateRoot);
        if (new DirectoryInfo(stateRoot).Attributes.HasFlag(FileAttributes.ReparsePoint))
            throw new PrinterOperationFailure("printer_ownership_path_reparse");
        string journal = Path.Combine(stateRoot, "ownership.json");
        lock (OwnershipGate)
        {
            var ownership = ReadOwnership(journal, config.MachineId);
            OwnershipEntry? current = ownership.Entries.SingleOrDefault(item => item.ConnectionKey == key);
            bool owned = current is not null && current.ProfileId == profile.GetProperty("profile_id").GetString()
                && string.Equals(current.EndpointId, request.ConfirmedEndpointId.ToString("D"), StringComparison.OrdinalIgnoreCase);
            if (request.Operation != "verify" && request.Operation != "install" && !owned)
                throw new PrinterOperationFailure("printer_not_owned_by_nightowl");
            if (request.Operation == "install" && current is not null && !owned)
                throw new PrinterOperationFailure("printer_external_management_conflict");

            string portName = "NW-" + Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(request.ProfileSnapshotJson)))[..24];
            string ownedDigest = owned ? current!.ConfigurationSha256 : "";
            var processPayload = new
            {
                operation = request.Operation,
                machine_id = config.MachineId,
                owned,
                owned_configuration_sha256 = ownedDigest,
                owned_state = current?.State ?? "",
                port_name = portName,
                owned_port_name = owned ? current!.PortName : "",
                profile_snapshot_json = request.ProfileSnapshotJson,
            };
            string encoded = Convert.ToBase64String(Encoding.UTF8.GetBytes(JsonSerializer.Serialize(processPayload, Json)));
            string raw = RunPowerShell(encoded);
            using JsonDocument response = JsonDocument.Parse(raw);
            JsonElement output = response.RootElement;
            string state = output.GetProperty("state").GetString() ?? "";
            if (state is "verified" or "pending_logon" or "removed")
            {
                if (request.Operation == "remove" && (state is "verified" or "removed"))
                    ownership.Entries.RemoveAll(item => item.ConnectionKey == key);
                else if (request.Operation != "verify")
                {
                    ownership.Entries.RemoveAll(item => item.ConnectionKey == key);
                    ownership.Entries.Add(new OwnershipEntry(request.ConfirmedEndpointId.ToString("D"),
                        profile.GetProperty("profile_id").GetString()!, profile.GetProperty("revision").GetInt32(),
                        profile.GetProperty("configuration_sha256").GetString()!, key,
                        connectionType == "shared_unc" ? (request.Operation == "remove" ? "pending_remove" : "pending_logon") :
                            (request.Operation == "remove" ? "pending_remove" : "managed"),
                        connectionType == "tcp_ip" && request.Operation != "remove" ? portName : ""));
                }
                WriteOwnership(journal, ownership);
            }
            else if (state == "not_present" && current?.State == "pending_remove")
            {
                ownership.Entries.RemoveAll(item => item.ConnectionKey == key);
                WriteOwnership(journal, ownership);
            }
            return JsonSerializer.Deserialize<JsonElement>(raw);
        }
    }

    private static string RunPowerShell(string encoded)
    {
        string windows = Environment.GetFolderPath(Environment.SpecialFolder.Windows);
        string system32 = Path.Combine(windows, "System32");
        string executable = Path.Combine(system32, "WindowsPowerShell", "v1.0", "powershell.exe");
        if (!File.Exists(executable)) throw new PrinterOperationFailure("printer_management_runtime_unavailable");
        ProcessStartInfo start = new(executable)
        {
            UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true,
            RedirectStandardError = true, WorkingDirectory = system32,
        };
        start.ArgumentList.Add("-NoLogo"); start.ArgumentList.Add("-NoProfile");
        start.ArgumentList.Add("-NonInteractive"); start.ArgumentList.Add("-Command"); start.ArgumentList.Add(Script);
        start.Environment.Clear();
        start.Environment["SystemRoot"] = windows;
        start.Environment["WINDIR"] = windows;
        start.Environment["SystemDrive"] = Path.GetPathRoot(windows) ?? "C:\\";
        start.Environment["PATH"] = string.Join(";", system32, Path.Combine(system32, "WindowsPowerShell", "v1.0"), Path.Combine(windows, "System32", "Wbem"));
        start.Environment["PSModulePath"] = Path.Combine(windows, "System32", "WindowsPowerShell", "v1.0", "Modules");
        start.Environment["NIGHTOWL_PRINTER_OPERATION"] = encoded;
        using Process process = new() { StartInfo = start };
        try { if (!process.Start()) throw new PrinterOperationFailure("printer_management_runtime_unavailable"); }
        catch (PrinterOperationFailure) { throw; }
        catch (Exception) { throw new PrinterOperationFailure("printer_management_runtime_unavailable"); }
        Task<string> stdout = process.StandardOutput.ReadToEndAsync();
        Task<string> stderr = process.StandardError.ReadToEndAsync();
        if (!process.WaitForExit(ProcessTimeoutSeconds * 1000))
        {
            try { process.Kill(entireProcessTree: true); } catch (Exception) { }
            throw new PrinterOperationFailure("printer_operation_timeout_reconciliation_required");
        }
        Task.WaitAll(stdout, stderr);
        if (Encoding.UTF8.GetByteCount(stdout.Result) > MaxOutputBytes || process.ExitCode != 0)
        {
            string category = stderr.Result.Contains("printer_gpo_managed_conflict", StringComparison.Ordinal) ? "printer_gpo_managed_conflict"
                : stderr.Result.Contains("printer_not_owned_by_nightowl", StringComparison.Ordinal) ? "printer_not_owned_by_nightowl"
                : stderr.Result.Contains("printer_external_management_conflict", StringComparison.Ordinal) ? "printer_external_management_conflict"
                : stderr.Result.Contains("printer_driver_unavailable", StringComparison.Ordinal) ? "printer_driver_unavailable"
                : stderr.Result.Contains("printer_driver_architecture_unverified", StringComparison.Ordinal) ? "printer_driver_architecture_unverified"
                : stderr.Result.Contains("printer_policy_inspection_incomplete", StringComparison.Ordinal) ? "printer_policy_inspection_incomplete"
                : stderr.Result.Contains("printer_profile_state_mismatch", StringComparison.Ordinal) ? "printer_profile_state_mismatch"
                : stderr.Result.Contains("printer_port_configuration_conflict", StringComparison.Ordinal) ? "printer_port_configuration_conflict"
                : "printer_operation_failed";
            throw new PrinterOperationFailure(category);
        }
        return stdout.Result.Trim();
    }

    internal static void ValidateSnapshot(JsonElement root)
    {
        JsonElement config = root.GetProperty("configuration");
        string expected = root.GetProperty("configuration_sha256").GetString() ?? "";
        string canonical = CanonicalJson(config);
        string actual = ComputeConfigurationDigest(canonical);
        if (!string.Equals(expected, actual, StringComparison.Ordinal) || config.GetProperty("schema_version").GetInt32() != 2)
            throw new PrinterOperationFailure("printer_profile_digest_invalid");
    }

    internal static string ComputeConfigurationDigest(JsonElement configuration) =>
        ComputeConfigurationDigest(CanonicalJson(configuration));

    private static string ComputeConfigurationDigest(string canonical) =>
        Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(canonical))).ToLowerInvariant();

    private static string CanonicalJson(JsonElement element)
    {
        using MemoryStream stream = new();
        using (Utf8JsonWriter writer = new(stream, new JsonWriterOptions { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping }))
            WriteCanonical(writer, element);
        return Encoding.UTF8.GetString(stream.ToArray());
    }

    private static void WriteCanonical(Utf8JsonWriter writer, JsonElement element)
    {
        switch (element.ValueKind)
        {
            case JsonValueKind.Object:
                writer.WriteStartObject();
                foreach (JsonProperty property in element.EnumerateObject().OrderBy(item => item.Name, StringComparer.Ordinal))
                { writer.WritePropertyName(property.Name); WriteCanonical(writer, property.Value); }
                writer.WriteEndObject(); break;
            case JsonValueKind.Array:
                writer.WriteStartArray(); foreach (JsonElement item in element.EnumerateArray()) WriteCanonical(writer, item); writer.WriteEndArray(); break;
            default: element.WriteTo(writer); break;
        }
    }

    private static OwnershipState ReadOwnership(string path, string machineId)
    {
        if (!File.Exists(path)) return new OwnershipState { MachineId = machineId, Entries = new List<OwnershipEntry>() };
        try
        {
            if (File.GetAttributes(path).HasFlag(FileAttributes.ReparsePoint) || new FileInfo(path).Length > 256 * 1024)
                throw new InvalidDataException();
            OwnershipState state = JsonSerializer.Deserialize<OwnershipState>(File.ReadAllText(path), Json)
                ?? throw new InvalidDataException();
        if (File.GetAttributes(path).HasFlag(FileAttributes.ReparsePoint)
                || state.SchemaVersion != 1 || !string.Equals(state.MachineId, machineId, StringComparison.OrdinalIgnoreCase)
                || state.Entries.Count > 5000 || state.Entries.Any(item => !Guid.TryParse(item.ProfileId, out _)
                    || !Guid.TryParse(item.EndpointId, out _) || item.ConfigurationSha256.Length != 64
                    || item.ConnectionKey.Length > 800 || item.State is not ("managed" or "pending_remove" or "pending_logon")
                    || item.PortName.Length > 255))
                throw new InvalidDataException();
            return state;
        }
        catch (Exception) { throw new PrinterOperationFailure("printer_ownership_journal_invalid"); }
    }

    private static void WriteOwnership(string path, OwnershipState state)
    {
        state.UpdatedAt = DateTimeOffset.UtcNow;
        NightOwlFileStore.WriteAllTextDurable(path, JsonSerializer.Serialize(state, Json));
    }

    private sealed class OwnershipState
    {
        [JsonPropertyName("schema_version")] public int SchemaVersion { get; init; } = 1;
        [JsonPropertyName("machine_id")] public string MachineId { get; set; } = "";
        [JsonPropertyName("entries")] public List<OwnershipEntry> Entries { get; set; } = new();
        [JsonPropertyName("updated_at")] public DateTimeOffset UpdatedAt { get; set; }
    }
    private sealed record OwnershipEntry(string EndpointId, string ProfileId, int Revision,
        string ConfigurationSha256, string ConnectionKey, string State, string PortName = "");
}

public sealed class PrinterOperationFailure(string errorCode) : InvalidOperationException(errorCode)
{
    public string ErrorCode { get; } = errorCode;
}
