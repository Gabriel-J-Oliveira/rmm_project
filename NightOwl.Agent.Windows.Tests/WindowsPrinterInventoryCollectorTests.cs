using NightOwl.Agent.Windows.Collectors;
using NightOwl.Agent.Windows.Jobs;
using NightOwl.Agent.Windows.Models;

internal static class WindowsPrinterInventoryCollectorTests
{
    internal static void Run()
    {
        TestTypedReadOnlyOutputAndUnknownContext();
        TestSourceUnavailableIsNotReportedAsAbsence();
        TestBoundsRemainExplicitlyPartial();
        TestJobIdentityIsBoundToAgent();
        TestGetPrinterProviderPropertiesWhenAvailable();
        Console.WriteLine("Windows printer inventory collector tests passed (5 groups).");
    }

    private static void TestTypedReadOnlyOutputAndUnknownContext()
    {
        int timeout = 0;
        string script = "";
        object? Source(string value, int seconds)
        {
            script = value; timeout = seconds;
            return new Dictionary<string, object?>
            {
                ["schema_version"] = 1, ["read_only"] = true,
                ["collected_at"] = DateTimeOffset.UtcNow.ToString("O"), ["collection_status"] = "available",
                ["context"] = new Dictionary<string, object?> { ["scope"] = "machine", ["default_printer_status"] = "unavailable", ["default_printer"] = null },
                ["spooler"] = new Dictionary<string, object?> { ["status"] = "running", ["information_status"] = "available" },
                ["total_printers"] = 1, ["error_code"] = null,
                ["printers"] = new List<object?>
                {
                    new Dictionary<string, object?>
                    {
                        ["name"] = "Fixture Printer", ["queue_type"] = "local", ["server"] = null, ["share_name"] = null,
                        ["driver"] = new Dictionary<string, object?> { ["name"] = "Fixture Driver", ["version"] = null, ["architecture"] = "Windows x64", ["information_status"] = "available" },
                        ["port"] = new Dictionary<string, object?> { ["name"] = "USB001", ["protocol"] = null, ["address"] = null, ["information_status"] = "available" },
                        ["queue_status"] = "ready", ["context"] = "machine", ["gpo_origin"] = "unknown", ["default_status"] = "unavailable"
                    }
                }
            };
        }

        PrinterInventoryResult result = WindowsPrinterInventoryCollector.Collect("fixture-machine", Source);
        if (!result.ReadOnly || result.CollectionStatus != "available" || result.Printers.Count != 1 ||
            result.MachineId != "fixture-machine" || result.Context.DefaultPrinter is not null ||
            result.Context.DefaultPrinterStatus != "unavailable" || result.Printers[0].GpoOrigin != "unknown" ||
            timeout != 25 || !script.Contains("Get-Printer", StringComparison.Ordinal) ||
            script.Contains("Get-PrintJob", StringComparison.OrdinalIgnoreCase) ||
            script.Contains("Remove-Printer", StringComparison.OrdinalIgnoreCase) ||
            script.Contains("Set-Printer", StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException("Printer inventory output violated its read-only machine-scope contract.");
    }

    private static void TestSourceUnavailableIsNotReportedAsAbsence()
    {
        PrinterInventoryResult result = WindowsPrinterInventoryCollector.Collect("fixture-machine", (_, _) => null);
        if (result.CollectionStatus != "failed" || result.ErrorCode != "PRINTER_QUERY_FAILED" || result.TotalPrinters != 0)
            throw new InvalidOperationException("Unavailable source was conflated with an empty printer inventory.");
        PrinterInventoryResult unavailable = WindowsPrinterInventoryCollector.Failure("fixture-machine", "PRINTER_QUERY_UNAVAILABLE");
        if (unavailable.CollectionStatus != "unavailable")
            throw new InvalidOperationException("Missing platform provider was not represented as unavailable.");
    }

    private static void TestBoundsRemainExplicitlyPartial()
    {
        PrinterQueue[] rows = Enumerable.Range(0, 201).Select(index => new PrinterQueue(
            $"Printer-{index:000}", "local", null, null,
            new PrinterDriver("Driver", null, null, "unavailable"),
            new PrinterPort("Port", null, null, "unavailable"), "unknown", "machine", "unknown", "unavailable")).ToArray();
        PrinterInventoryResult source = new(1, "fixture-machine", true, DateTimeOffset.UtcNow, "available",
            new("machine", "unavailable", null), new("unknown", "unavailable"), rows.Length, rows, null);
        PrinterInventoryResult bounded = WindowsPrinterInventoryCollector.Bound(source);
        if (bounded.Printers.Count > 200 || bounded.Printers.Count >= bounded.TotalPrinters || bounded.TotalPrinters != 201 ||
            bounded.CollectionStatus != "partial" || bounded.ErrorCode != "PRINTER_LIMIT_REACHED")
            throw new InvalidOperationException($"Printer cap was not explicit: rows={bounded.Printers.Count}, total={bounded.TotalPrinters}, status={bounded.CollectionStatus}, error={bounded.ErrorCode ?? "<null>"}.");
    }

    private static void TestJobIdentityIsBoundToAgent()
    {
        string statePath = Path.Combine(Path.GetTempPath(), "nightowl-printer-policy-" + Guid.NewGuid().ToString("N"));
        var store = new NightOwl.Agent.Shared.JobStore(statePath);
        JobExecutionPolicy policy = new(store);
        AgentConfig config = new() { MachineId = "machine-A", AllowedJobTypes = new List<string> { "collect_printers" } };
        AgentJobRequest wrong = new() { Id = Guid.NewGuid().ToString(), Type = "collect_printers", Attempt = 1,
            Payload = new Dictionary<string, object?> { ["schema_version"] = 1, ["endpoint_machine_id"] = "machine-B" } };
        if (policy.Prepare(config, wrong).ShouldExecute)
            throw new InvalidOperationException("Printer job with another machine identity was accepted.");
        AgentJobRequest valid = new() { Id = Guid.NewGuid().ToString(), Type = "collect_printers", Attempt = 1,
            Payload = new Dictionary<string, object?> { ["schema_version"] = 1, ["endpoint_machine_id"] = "machine-A" } };
        if (!policy.Prepare(config, valid).ShouldExecute)
            throw new InvalidOperationException("Valid, capability-gated printer inventory envelope was rejected.");
        try { if (Directory.Exists(statePath)) Directory.Delete(statePath, recursive: true); } catch { }
    }

    private static void TestGetPrinterProviderPropertiesWhenAvailable()
    {
        const string script = """
            $available = $null -ne (Get-Command Get-Printer -ErrorAction SilentlyContinue)
            $rows = @()
            if ($available) { try { $rows = @(Get-Printer -ErrorAction Stop) } catch { $available = $false } }
            $properties = @()
            if ($available -and $rows.Count -gt 0) { $properties = @($rows[0].PSObject.Properties.Name) }
            [pscustomobject]@{ available=$available; count=$rows.Count; properties=$properties }
            """;
        object? raw = WindowsInventoryCollector.RunPowerShellJson(script, 15);
        if (raw is not Dictionary<string, object?> data || data.GetValueOrDefault("available") is not bool available)
            throw new InvalidOperationException("Get-Printer provider probe did not return a typed result.");
        if (!available || Convert.ToInt32(data.GetValueOrDefault("count")) == 0)
        {
            Console.WriteLine("Get-Printer Windows provider property probe skipped: provider unavailable or no queues present.");
            return;
        }
        if (data.GetValueOrDefault("properties") is not List<object?> properties)
            throw new InvalidOperationException("Get-Printer provider properties were not returned as a list.");
        string[] names = properties.OfType<string>().ToArray();
        string[] required = { "Name", "Type", "ComputerName", "Shared", "ShareName", "DriverName", "PortName", "PrinterStatus" };
        string[] missing = required.Where(name => !names.Contains(name, StringComparer.OrdinalIgnoreCase)).ToArray();
        if (missing.Length > 0)
            throw new InvalidOperationException("Get-Printer provider is missing classification properties: " + string.Join(",", missing));
    }
}
