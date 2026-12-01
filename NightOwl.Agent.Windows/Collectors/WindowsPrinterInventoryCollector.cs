using System.Text.Json;
using System.Text.Json.Serialization;

namespace NightOwl.Agent.Windows.Collectors;

internal static class WindowsPrinterInventoryCollector
{
    internal const int MaxPrinters = 200;
    internal const int MaxResultBytes = 48 * 1024;

    private const string Script = """
        $now = [DateTimeOffset]::UtcNow.ToString('o')
        $status = 'available'; $errorCode = $null; $spoolerStatus = 'unknown'; $spoolerInfo = 'unavailable'
        $rows = @(); $total = 0
        function clip($value, $max) {
          if ($null -eq $value) { return $null }
          $text = [string]$value
          if ($text.Length -gt $max) { return $text.Substring(0, $max) }
          return $text
        }
        try {
          try {
            $spooler = Get-Service -Name Spooler -ErrorAction Stop
            $spoolerStatus = if ($spooler.Status -eq 'Running') { 'running' } elseif ($spooler.Status -eq 'Stopped') { 'stopped' } else { 'unknown' }
            $spoolerInfo = 'available'
          } catch { $spoolerStatus = 'unknown'; $spoolerInfo = 'unavailable' }
          $printers = @(Get-Printer -ErrorAction Stop)
          $total = $printers.Count
          $drivers = @(); $ports = @()
          try { $drivers = @(Get-PrinterDriver -ErrorAction Stop) } catch { }
          try { $ports = @(Get-PrinterPort -ErrorAction Stop) } catch { }
          foreach ($printer in ($printers | Select-Object -First 200)) {
            $driver = $drivers | Where-Object { $_.Name -eq $printer.DriverName } | Select-Object -First 1
            $driverVersion = if ($driver -and $driver.PSObject.Properties['DriverVersion']) { $driver.DriverVersion } elseif ($driver -and $driver.PSObject.Properties['Version']) { $driver.Version } else { $null }
            $portName = [string]$printer.PortName
            $port = $ports | Where-Object { $_.Name -eq $portName } | Select-Object -First 1
            $providerType = if ($printer.PSObject.Properties['Type']) { [string]$printer.Type } else { '' }
            $computerName = if ($printer.PSObject.Properties['ComputerName']) { [string]$printer.ComputerName } else { '' }
            $isRemoteConnection = $providerType -match '(?i)connection'
            $isLocalQueue = $providerType -match '(?i)^local$'
            $queueType = if ($isRemoteConnection) { 'remote_connection' }
              elseif ($isLocalQueue -and ($printer.Shared -or $printer.ShareName)) { 'local_shared' }
              elseif ($isLocalQueue) { 'local' }
              else { 'unknown' }
            $server = if ($isRemoteConnection) { clip $computerName 128 } else { $null }
            $queueState = switch ([string]$printer.PrinterStatus) {
              'Normal' { 'ready' } 'Printing' { 'printing' } 'Paused' { 'paused' }
              'Error' { 'error' } 'Offline' { 'error' } 'PaperOut' { 'error' }
              default { if ($printer.WorkOffline) { 'error' } else { 'unknown' } }
            }
            $type = if ($printer.Shared) { 'shared' } elseif ($printer.Local) { 'local' } else { 'unknown' }
            $protocol = if ($null -ne $port -and $null -ne $port.Protocol) { [string]$port.Protocol } else { $null }
            $rows += [pscustomobject]@{
              name = (clip $printer.Name 128); queue_type = $queueType
              server = $server; share_name = (clip $printer.ShareName 128)
              driver = @{ name=(clip $printer.DriverName 128); version=(clip $driverVersion 40); architecture=(clip $driver.PrinterEnvironment 40); information_status=$(if ($driver) { 'available' } else { 'unavailable' }) }
              port = @{ name=(clip $portName 128); protocol=(clip $protocol 32); address=(clip $port.PrinterHostAddress 128); information_status=$(if ($port) { 'available' } else { 'unavailable' }) }
              queue_status = $queueState; context = 'machine'; gpo_origin = 'unknown'; default_status = 'unavailable'
            }
          }
          if ($total -eq 0) { $status = 'not_present' }
          elseif ($total -gt 200) { $status = 'partial'; $errorCode = 'PRINTER_LIMIT_REACHED' }
        } catch {
          $status = if (Get-Command Get-Printer -ErrorAction SilentlyContinue) { 'failed' } else { 'unavailable' }
          $errorCode = if ($status -eq 'failed') { 'PRINTER_QUERY_FAILED' } else { 'PRINTER_QUERY_UNAVAILABLE' }
          $rows = @(); $total = 0
        }
        [pscustomobject]@{
          schema_version=1; read_only=$true; collected_at=$now; collection_status=$status
          context=@{ scope='machine'; default_printer_status='unavailable'; default_printer=$null }
          spooler=@{ status=$spoolerStatus; information_status=$spoolerInfo }
          total_printers=$total; printers=@($rows); error_code=$errorCode
        }
        """;

    private static readonly JsonSerializerOptions JsonOptions = new(JsonSerializerDefaults.Web);

    internal static PrinterInventoryResult Collect(string machineId)
        => Collect(machineId, WindowsInventoryCollector.RunPowerShellJson);

    internal static PrinterInventoryResult Collect(string machineId, Func<string, int, object?> runPowerShell)
    {
        object? raw = runPowerShell(Script, 25);
        if (raw is null) return Failure(machineId, "PRINTER_QUERY_FAILED");
        try
        {
            string json = JsonSerializer.Serialize(raw, JsonOptions);
            PrinterInventoryResult? result = JsonSerializer.Deserialize<PrinterInventoryResult>(json, JsonOptions);
            return Bound((result ?? Failure(machineId, "PRINTER_OUTPUT_INVALID")) with { MachineId = machineId });
        }
        catch (Exception)
        {
            return Failure(machineId, "PRINTER_OUTPUT_INVALID");
        }
    }

    internal static PrinterInventoryResult Bound(PrinterInventoryResult value)
    {
        if (value.Printers.Count > MaxPrinters)
            value = value with { Printers = value.Printers.Take(MaxPrinters).ToArray(), CollectionStatus = "partial", ErrorCode = "PRINTER_LIMIT_REACHED" };
        while (JsonSerializer.SerializeToUtf8Bytes(value, JsonOptions).Length > MaxResultBytes && value.Printers.Count > 0)
            value = value with { Printers = value.Printers.Take(value.Printers.Count - 1).ToArray(), CollectionStatus = "partial", ErrorCode = "PRINTER_LIMIT_REACHED" };
        return value;
    }

    internal static PrinterInventoryResult Failure(string machineId, string code) => new(1, machineId, true, DateTimeOffset.UtcNow,
        code == "PRINTER_QUERY_UNAVAILABLE" ? "unavailable" : "failed",
        new("machine", "unavailable", null), new("unknown", "unavailable"), 0,
        Array.Empty<PrinterQueue>(), code);
}

internal sealed record PrinterInventoryResult(
    [property: JsonPropertyName("schema_version")] int SchemaVersion,
    [property: JsonPropertyName("machine_id")] string MachineId,
    [property: JsonPropertyName("read_only")] bool ReadOnly,
    [property: JsonPropertyName("collected_at")] DateTimeOffset CollectedAt,
    [property: JsonPropertyName("collection_status")] string CollectionStatus,
    [property: JsonPropertyName("context")] PrinterContext Context,
    [property: JsonPropertyName("spooler")] PrinterSpooler Spooler,
    [property: JsonPropertyName("total_printers")] int TotalPrinters,
    [property: JsonPropertyName("printers")] IReadOnlyList<PrinterQueue> Printers,
    [property: JsonPropertyName("error_code")] string? ErrorCode);

internal sealed record PrinterContext(
    [property: JsonPropertyName("scope")] string Scope,
    [property: JsonPropertyName("default_printer_status")] string DefaultPrinterStatus,
    [property: JsonPropertyName("default_printer")] string? DefaultPrinter);

internal sealed record PrinterSpooler(
    [property: JsonPropertyName("status")] string Status,
    [property: JsonPropertyName("information_status")] string InformationStatus);

internal sealed record PrinterQueue(
    [property: JsonPropertyName("name")] string Name,
    [property: JsonPropertyName("queue_type")] string QueueType,
    [property: JsonPropertyName("server")] string? Server,
    [property: JsonPropertyName("share_name")] string? ShareName,
    [property: JsonPropertyName("driver")] PrinterDriver Driver,
    [property: JsonPropertyName("port")] PrinterPort Port,
    [property: JsonPropertyName("queue_status")] string QueueStatus,
    [property: JsonPropertyName("context")] string Context,
    [property: JsonPropertyName("gpo_origin")] string GpoOrigin,
    [property: JsonPropertyName("default_status")] string DefaultStatus);

internal sealed record PrinterDriver(
    [property: JsonPropertyName("name")] string? Name,
    [property: JsonPropertyName("version")] string? Version,
    [property: JsonPropertyName("architecture")] string? Architecture,
    [property: JsonPropertyName("information_status")] string InformationStatus);

internal sealed record PrinterPort(
    [property: JsonPropertyName("name")] string? Name,
    [property: JsonPropertyName("protocol")] string? Protocol,
    [property: JsonPropertyName("address")] string? Address,
    [property: JsonPropertyName("information_status")] string InformationStatus);
