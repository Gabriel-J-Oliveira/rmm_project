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
$printer = if ($printers.Count -eq 1) { $printers[0] } else { $null }
function Test-ProfileDriver($candidate) {
  if (-not $candidate) { return $false }
  if ($d.strategy -eq 'server_managed') { return $true }
  return [string]::Equals([string]$candidate.DriverName, [string]$d.name, [StringComparison]::OrdinalIgnoreCase)
}
function Test-DriverArchitecture {
  if ($d.strategy -eq 'server_managed') { return $true }
  $drivers = @(Get-PrinterDriver -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.Name, [string]$d.name, [StringComparison]::OrdinalIgnoreCase) })
  $expected = switch ([string]$d.architecture) { 'x64' {'Windows x64'} 'x86' {'Windows NT x86'} 'arm64' {'Windows ARM64'} default {''} }
  return ($expected -and ($drivers | Where-Object { $_.PrinterEnvironment -eq $expected }).Count -gt 0)
}
function Test-TcpPort($candidate) {
  if (-not $candidate -or $candidate.PortMonitor -ne 'Standard TCP/IP Port' -or -not [string]::Equals([string]$candidate.PrinterHostAddress, [string]$c.address, [StringComparison]::OrdinalIgnoreCase)) { return $false }
  $provider = @(Get-CimInstance -ClassName Win32_TCPIPPrinterPort -ErrorAction Stop | Where-Object {
    [string]::Equals([string]$_.Name, [string]$candidate.Name, [StringComparison]::OrdinalIgnoreCase)
  })
  if ($provider.Count -ne 1) { return $false }
  $effectiveProtocol = if ([int]$provider[0].Protocol -eq 1) { 'raw' } elseif ([int]$provider[0].Protocol -eq 2) { 'lpr' } else { '' }
  if ($effectiveProtocol -ne $c.protocol -or
      -not [string]::Equals([string]$provider[0].HostAddress, [string]$c.address, [StringComparison]::OrdinalIgnoreCase)) { return $false }
  if ($c.protocol -eq 'raw') {
    return ([int]$provider[0].PortNumber -eq [int]$c.protocol_parameters.port -and
      [int]$candidate.PortNumber -eq [int]$c.protocol_parameters.port)
  }
  if ($c.protocol -eq 'lpr') {
    return ([int]$provider[0].PortNumber -eq 515 -and [int]$candidate.PortNumber -eq 515 -and
      [string]::Equals([string]$provider[0].Queue, [string]$c.protocol_parameters.remote_queue_name, [StringComparison]::Ordinal) -and
      [string]::Equals([string]$candidate.LprQueueName, [string]$c.protocol_parameters.remote_queue_name, [StringComparison]::Ordinal) -and
      [bool]$provider[0].ByteCount -eq [bool]$c.protocol_parameters.byte_counting -and
      [bool]$candidate.LprByteCounting -eq [bool]$c.protocol_parameters.byte_counting)
  }
  return $false
}
function Get-Observation {
  $found = @(Get-Printer -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.Name, $queue, [StringComparison]::OrdinalIgnoreCase) })
  if ($found.Count -gt 1) { return @{observation='divergent';context='service';session_effectiveness=if($c.type -eq 'shared_unc'){'unavailable'}else{'not_applicable'};queue=$null;port=$null} }
  if (-not $found) { return @{observation='absent';context='service';session_effectiveness=if($c.type -eq 'shared_unc'){'unavailable'}else{'not_applicable'};queue=$null;port=$null} }
  $q = $found[0]
  $architecture = $null
  if ($c.type -eq 'tcp_ip' -or $d.strategy -eq 'preinstalled') {
    $driver = @(Get-PrinterDriver -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.Name, [string]$q.DriverName, [StringComparison]::OrdinalIgnoreCase) })
    if ($driver.Count -eq 1) { $architecture = [string]$driver[0].PrinterEnvironment }
  }
  $queueData = @{name=[string]$q.Name;driver_name=[string]$q.DriverName;driver_architecture=$architecture;port_name=[string]$q.PortName;computer_name=[string]$q.ComputerName;shared=[bool]$q.Shared;share_name=[string]$q.ShareName}
  $portData = $null
  if ($c.type -eq 'tcp_ip') {
    $got = @(Get-PrinterPort -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.Name, [string]$q.PortName, [StringComparison]::OrdinalIgnoreCase) })
    if ($got.Count -eq 1) {
      $provider = @(Get-CimInstance -ClassName Win32_TCPIPPrinterPort -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.Name, [string]$q.PortName, [StringComparison]::OrdinalIgnoreCase) })
      if ($provider.Count -eq 1) {
        $protocol = if ([int]$provider[0].Protocol -eq 1) {'raw'} elseif ([int]$provider[0].Protocol -eq 2) {'lpr'} else {'unknown'}
        $portData = @{name=[string]$got[0].Name;port_monitor=[string]$got[0].PortMonitor;protocol=$protocol;address=[string]$provider[0].HostAddress;port_number=[int]$provider[0].PortNumber;lpr_queue_name=if($protocol -eq 'lpr'){[string]$provider[0].Queue}else{$null};lpr_byte_counting=if($protocol -eq 'lpr'){[bool]$provider[0].ByteCount}else{$null}}
      }
    }
    if (-not $portData) { return @{observation='partial';context='service';session_effectiveness='not_applicable';queue=$queueData;port=$null} }
  }
  return @{observation='present';context='service';session_effectiveness=if($c.type -eq 'shared_unc'){'unavailable'}else{'not_applicable'};queue=$queueData;port=$portData}
}
function Test-SameObservation($left, $right) {
  if (-not $left -or -not $right -or $left.observation -ne $right.observation -or $left.context -ne $right.context -or $left.session_effectiveness -ne $right.session_effectiveness) { return $false }
  foreach ($field in @('name','driver_name','driver_architecture','port_name','computer_name','shared','share_name')) {
    if (($left.queue.$field -as [string]) -ne ($right.queue.$field -as [string])) { return $false }
  }
  foreach ($field in @('name','port_monitor','protocol','address','port_number','lpr_queue_name','lpr_byte_counting')) {
    if (($left.port.$field -as [string]) -ne ($right.port.$field -as [string])) { return $false }
  }
  return $true
}
try { $before = Get-Observation } catch {
  $before = @{observation='unavailable';context='unavailable';session_effectiveness=if($c.type -eq 'shared_unc'){'unavailable'}else{'not_applicable'};queue=$null;port=$null}
  $result = @{schema_version=2;action_id='printer_profile_operation';action_version=2;success=$false;machine_id=$p.machine_id;profile_id=$profile.profile_id;revision=$profile.revision;configuration_sha256=$profile.configuration_sha256;operation=$p.operation;state='inconclusive';queue_name=$queue;changed=$false;requires_logon=$false;error_code='printer_state_inconclusive';evidence=@{before=$before;after=$before}}
  $result | ConvertTo-Json -Compress -Depth 10
  exit 0
}
if ($p.operation -ne 'verify' -and $p.expected_observation_json) {
  $expectedBefore = ConvertFrom-Json -InputObject $p.expected_observation_json
  if (-not (Test-SameObservation $before $expectedBefore)) {
    $result = @{schema_version=2;action_id='printer_profile_operation';action_version=2;success=$false;machine_id=$p.machine_id;profile_id=$profile.profile_id;revision=$profile.revision;configuration_sha256=$profile.configuration_sha256;operation=$p.operation;state='divergent';queue_name=$queue;changed=$false;requires_logon=$false;error_code='printer_external_management_conflict';evidence=@{before=$expectedBefore;after=$before}}
    $result | ConvertTo-Json -Compress -Depth 10
    exit 0
  }
}
if ($p.operation -eq 'verify') {
  $state = 'inconclusive'; $errorCode = 'printer_state_inconclusive'; $requiresLogon = $false
  if ($c.type -eq 'shared_unc') {
    if ($p.owned_state -eq 'pending_install') { $state='pending_install';$errorCode='';$requiresLogon=$true }
    elseif ($p.owned_state -eq 'pending_remove') { $state='pending_remove';$errorCode='';$requiresLogon=$true }
    elseif ($before.observation -eq 'present') { $state='divergent';$errorCode='printer_external_management_conflict' }
  } elseif ($before.observation -eq 'absent') { $state='not_present';$errorCode='' }
  elseif ($before.observation -eq 'present' -and (Test-ProfileDriver $printer) -and (Test-DriverArchitecture) -and (Test-TcpPort (Get-PrinterPort -Name $printer.PortName -ErrorAction Stop))) { $state='verified';$errorCode='' }
  elseif ($before.observation -in @('present','partial','divergent')) { $state='divergent';$errorCode='printer_external_management_conflict' }
  $result = @{schema_version=2;action_id='printer_profile_operation';action_version=2;success=($state -in @('verified','not_present','pending_install','pending_remove'));machine_id=$p.machine_id;profile_id=$profile.profile_id;revision=$profile.revision;configuration_sha256=$profile.configuration_sha256;operation=$p.operation;state=$state;queue_name=$queue;changed=$false;requires_logon=$requiresLogon;error_code=$errorCode;evidence=@{before=$before;after=$before}}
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
  if ($p.operation -eq 'remove') { $verb = '/gd' } else { $verb = '/ga' }
  $exe = Join-Path $env:SystemRoot 'System32\rundll32.exe'
  & $exe 'printui.dll,PrintUIEntry' $verb ('/n' + $queue) | Out-Null
  if ($LASTEXITCODE -ne 0) { throw 'printer_connection_request_failed' }
  $state = if ($p.operation -eq 'remove') {'pending_remove'} else {'pending_install'}; $changed = $true; $requiresLogon = $true
} elseif ($c.type -eq 'tcp_ip') {
  if ($d.strategy -ne 'preinstalled') { throw 'printer_driver_strategy_unsupported' }
  $drivers = @(Get-PrinterDriver -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.Name, [string]$d.name, [StringComparison]::OrdinalIgnoreCase) })
  if (-not $drivers) { throw 'printer_driver_unavailable' }
  $expected = switch ([string]$d.architecture) { 'x64' {'Windows x64'} 'x86' {'Windows NT x86'} 'arm64' {'Windows ARM64'} default {''} }
  if ($p.operation -ne 'remove' -and (-not $expected -or -not ($drivers | Where-Object { $_.PrinterEnvironment -eq $expected }))) { throw 'printer_driver_architecture_unverified' }
  $port = [string]$p.port_name
  $ports = @(Get-PrinterPort -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.Name, $port, [StringComparison]::OrdinalIgnoreCase) })
  if ($p.operation -eq 'remove') {
    $changed = $null -ne $printer
    if ($printer) { Remove-Printer -Name $queue -Confirm:$false -ErrorAction Stop }
    $check = @(Get-Printer -ErrorAction Stop | Where-Object { [string]::Equals([string]$_.Name, $queue, [StringComparison]::OrdinalIgnoreCase) })
    if ($check) { throw 'printer_removal_unconfirmed' }
    $state = if ($printer) {'removed'} else {'not_present'}; $requiresLogon = $false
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
    $state = 'verified'; $connectionState = 'present'; $changed = -not ($wasExact -and $ports); $requiresLogon = $false
  }
} else { throw 'printer_connection_unsupported' }
try { $after = Get-Observation } catch { $after = @{observation='unavailable';context='unavailable';session_effectiveness=if($c.type -eq 'shared_unc'){'unavailable'}else{'not_applicable'};queue=$null;port=$null} }
if ($after.observation -eq 'unavailable') { $state='partial';$errorCode='printer_operation_partial' }
if ($c.type -eq 'tcp_ip' -and $p.operation -ne 'remove' -and ($after.observation -ne 'present' -or $after.queue.driver_name -ne $d.name -or $after.queue.port_name -ne $port -or -not (Test-DriverArchitecture) -or -not (Test-TcpPort (Get-PrinterPort -Name $port -ErrorAction Stop)))) { $state='divergent';$success=$false;$errorCode='printer_external_management_conflict' }
if ($c.type -eq 'tcp_ip' -and $p.operation -eq 'remove' -and $after.observation -ne 'absent') { $state='partial';$success=$false;$errorCode='printer_operation_partial' }
$result = @{schema_version=2;action_id='printer_profile_operation';action_version=2;success=($state -in @('verified','removed','pending_install','pending_remove'));machine_id=$p.machine_id;profile_id=$profile.profile_id;revision=$profile.revision;configuration_sha256=$profile.configuration_sha256;operation=$p.operation;state=$state;queue_name=$queue;changed=$changed;requires_logon=$requiresLogon;error_code=if($state -in @('divergent','partial','inconclusive')){$errorCode}else{''};evidence=@{before=$before;after=$after}}
$result | ConvertTo-Json -Compress -Depth 10
";

    internal static string ScriptForTests => Script;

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
        string mutexId = Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(config.MachineId)))[..24];
        using Mutex processMutex = new(false, "Local\\NightOwlPrinterOwnership-" + mutexId);
        bool mutexTaken = false;
        try
        {
        mutexTaken = processMutex.WaitOne(TimeSpan.FromSeconds(30));
        if (!mutexTaken) throw new PrinterOperationFailure("printer_operation_lock_timeout");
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
            if (request.Operation != "verify" && current?.State.StartsWith("intent_", StringComparison.Ordinal) == true)
                throw new PrinterOperationFailure("printer_operation_reconciliation_required");

            string portName = "NW-" + Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(request.ProfileSnapshotJson)))[..24];
            string ownedDigest = owned ? current!.ConfigurationSha256 : "";
            string Encode(string operation) => Convert.ToBase64String(Encoding.UTF8.GetBytes(JsonSerializer.Serialize(new
            {
                operation,
                machine_id = config.MachineId,
                owned,
                owned_configuration_sha256 = ownedDigest,
                owned_state = current?.State ?? "",
                owned_fingerprint = owned ? current!.ObservedFingerprint : "",
                port_name = portName,
                owned_port_name = owned ? current!.PortName : "",
                profile_snapshot_json = request.ProfileSnapshotJson,
            }, Json)));
            string beforeFingerprint = "";
            string expectedObservationJson = "";
            if (request.Operation != "verify")
            {
                string preflight = RunPowerShell(Encode("verify"));
                using JsonDocument preflightDocument = JsonDocument.Parse(preflight);
                JsonElement observed = preflightDocument.RootElement.GetProperty("evidence").GetProperty("after");
                expectedObservationJson = observed.GetRawText();
                beforeFingerprint = Fingerprint(observed);
                string observation = observed.GetProperty("observation").GetString() ?? "unavailable";
                string? blockedCode = null;
                string? blockedState = null;
                if (observation == "unavailable") { blockedState = "inconclusive"; blockedCode = "printer_state_inconclusive"; }
                else if (observation is "partial" or "divergent")
                { blockedState = observation; blockedCode = observation == "partial" ? "printer_operation_partial" : "printer_external_management_conflict"; }
                if (connectionType == "tcp_ip")
                {
                    bool absent = observation == "absent";
                    if (request.Operation == "install" && !absent)
                    { blockedState = "divergent"; blockedCode = "printer_external_management_conflict"; }
                    if (request.Operation != "install" && observation != "present")
                    { blockedState = observation == "absent" ? "inconclusive" : blockedState; blockedCode = "printer_state_inconclusive"; }
                }
                if (blockedState is not null)
                    return FailureResult(profile, config.MachineId, request.Operation, queueName, observed, blockedState, blockedCode!);
                if (request.Operation != "install" && (!owned || string.IsNullOrEmpty(current!.ObservedFingerprint)
                    || !string.Equals(beforeFingerprint, current.ObservedFingerprint, StringComparison.Ordinal)))
                    return FailureResult(profile, config.MachineId, request.Operation, queueName, observed,
                        "divergent", "printer_external_management_conflict");
                if (connectionType == "shared_unc" && current is not null
                    && ((current.State == "pending_install" && request.Operation != "remove")
                        || (current.State == "pending_remove" && request.Operation != "install")))
                    throw new PrinterOperationFailure("printer_operation_reconciliation_required");

                ownership.Entries.RemoveAll(item => item.ConnectionKey == key);
                ownership.Entries.Add(new OwnershipEntry(request.ConfirmedEndpointId.ToString("D"),
                    profile.GetProperty("profile_id").GetString()!, profile.GetProperty("revision").GetInt32(),
                    profile.GetProperty("configuration_sha256").GetString()!, key, "intent_" + request.Operation,
                    owned ? current!.PortName : "", request.RequestId.ToString("D"), beforeFingerprint));
                WriteOwnership(journal, ownership); // Durable intent precedes every Windows mutation.
            }
            string mutationPayload = Encode(request.Operation);
            if (request.Operation != "verify")
            {
                using JsonDocument payloadDoc = JsonDocument.Parse(Convert.FromBase64String(mutationPayload));
                Dictionary<string, object?> payload = JsonSerializer.Deserialize<Dictionary<string, object?>>(payloadDoc.RootElement.GetRawText(), Json)!;
                payload["expected_observation_json"] = expectedObservationJson;
                mutationPayload = Convert.ToBase64String(Encoding.UTF8.GetBytes(JsonSerializer.Serialize(payload, Json)));
            }
            string raw = RunPowerShell(mutationPayload);
            using JsonDocument response = JsonDocument.Parse(raw);
            JsonElement output = response.RootElement;
            string state = output.GetProperty("state").GetString() ?? "";
            if (request.Operation != "verify" && output.GetProperty("success").GetBoolean())
            {
                if (request.Operation == "remove" && (state is "removed" or "not_present"))
                    ownership.Entries.RemoveAll(item => item.ConnectionKey == key);
                else if (output.GetProperty("success").GetBoolean())
                {
                    ownership.Entries.RemoveAll(item => item.ConnectionKey == key);
                    string afterFingerprint = Fingerprint(output.GetProperty("evidence").GetProperty("after"));
                    ownership.Entries.Add(new OwnershipEntry(request.ConfirmedEndpointId.ToString("D"),
                        profile.GetProperty("profile_id").GetString()!, profile.GetProperty("revision").GetInt32(),
                        profile.GetProperty("configuration_sha256").GetString()!, key,
                        state, connectionType == "tcp_ip" ? portName : "", request.RequestId.ToString("D"), afterFingerprint));
                }
                WriteOwnership(journal, ownership);
            }
            else if (request.Operation == "verify" && owned && connectionType == "tcp_ip")
            {
                string actualFingerprint = Fingerprint(output.GetProperty("evidence").GetProperty("after"));
                if (current!.State.StartsWith("intent_", StringComparison.Ordinal)
                    && output.GetProperty("success").GetBoolean() && state == "verified")
                {
                    ownership.Entries.RemoveAll(item => item.ConnectionKey == key);
                    ownership.Entries.Add(current with { State = "verified", ObservedFingerprint = actualFingerprint });
                    WriteOwnership(journal, ownership);
                }
                else if (current.State == "intent_remove" && output.GetProperty("success").GetBoolean() && state == "not_present")
                {
                    ownership.Entries.RemoveAll(item => item.ConnectionKey == key);
                    WriteOwnership(journal, ownership);
                }
                else if (!current.State.StartsWith("intent_", StringComparison.Ordinal)
                    && output.GetProperty("success").GetBoolean() && state == "verified"
                    && string.Equals(actualFingerprint, current.ObservedFingerprint, StringComparison.Ordinal))
                {
                    // Exact current configuration still matches the agent's previously observed owned state.
                }
                else if (state == "verified" || state == "not_present")
                {
                    string unresolvedState = current.State.StartsWith("intent_", StringComparison.Ordinal) ? current.State : "intent_reconcile";
                    ownership.Entries.RemoveAll(item => item.ConnectionKey == key);
                    ownership.Entries.Add(current with { State = unresolvedState });
                    WriteOwnership(journal, ownership);
                }
            }
            return JsonSerializer.Deserialize<JsonElement>(raw);
        }
        }
        finally { if (mutexTaken) processMutex.ReleaseMutex(); }
    }

    private static string Fingerprint(JsonElement observation) =>
        Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(CanonicalJson(observation)))).ToLowerInvariant();

    private static object FailureResult(JsonElement profile, string machineId, string operation, string queueName,
        JsonElement observed, string state, string errorCode) => new
        {
            schema_version = 2, action_id = "printer_profile_operation", action_version = 2,
            success = false, machine_id = machineId,
            profile_id = profile.GetProperty("profile_id").GetString(),
            revision = profile.GetProperty("revision").GetInt32(),
            configuration_sha256 = profile.GetProperty("configuration_sha256").GetString(),
            operation, state, queue_name = queueName, changed = false, requires_logon = false,
            error_code = errorCode, evidence = new { before = observed, after = observed }
        };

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
                || state.SchemaVersion is not (1 or 2) || !string.Equals(state.MachineId, machineId, StringComparison.OrdinalIgnoreCase)
                || state.Entries.Count > 5000 || state.Entries.Any(item => !Guid.TryParse(item.ProfileId, out _)
                    || !Guid.TryParse(item.EndpointId, out _) || item.ConfigurationSha256.Length != 64
                    || item.ConnectionKey.Length > 800 || item.State is not ("managed" or "verified" or "pending_install" or "pending_remove" or "pending_logon" or "intent_reconcile"
                        or "intent_install" or "intent_update" or "intent_repair" or "intent_remove")
                    || item.PortName.Length > 255 || item.RequestId.Length > 36
                    || (item.RequestId.Length > 0 && !Guid.TryParse(item.RequestId, out _))
                    || (item.ObservedFingerprint.Length != 0 && item.ObservedFingerprint.Length != 64)
                    || item.ObservedFingerprint.Any(character => !Uri.IsHexDigit(character))))
                throw new InvalidDataException();
            if (state.SchemaVersion == 1)
            {
                state.Entries = state.Entries.Select(item => item with { State = item.State == "pending_logon" ? "pending_install" : item.State }).ToList();
                state.SchemaVersion = 2;
            }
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
        [JsonPropertyName("schema_version")] public int SchemaVersion { get; set; } = 2;
        [JsonPropertyName("machine_id")] public string MachineId { get; set; } = "";
        [JsonPropertyName("entries")] public List<OwnershipEntry> Entries { get; set; } = new();
        [JsonPropertyName("updated_at")] public DateTimeOffset UpdatedAt { get; set; }
    }
    private sealed record OwnershipEntry(string EndpointId, string ProfileId, int Revision,
        string ConfigurationSha256, string ConnectionKey, string State, string PortName = "",
        string RequestId = "", string ObservedFingerprint = "");
}

public sealed class PrinterOperationFailure(string errorCode) : InvalidOperationException(errorCode)
{
    public string ErrorCode { get; } = errorCode;
}
