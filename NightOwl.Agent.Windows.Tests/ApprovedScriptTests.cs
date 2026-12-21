using System.Diagnostics;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using NightOwl.Agent.Shared;
using NightOwl.Agent.Windows.Collectors;
using NightOwl.Agent.Windows.Jobs;
using NightOwl.Agent.Windows.Models;
using NightOwl.Agent.Windows.Services;

internal static class ApprovedScriptTests
{
    private static void Check(bool value, string message) { if (!value) throw new Exception(message); }
    private static AgentJobRequest Job(object? reference = null) => new()
    {
        Id = Guid.NewGuid().ToString(), Type = "operational_action", TimeoutSeconds = 5,
        Payload = new() { ["action_id"] = "run_approved_script", ["action_version"] = 1,
            ["parameters"] = reference ?? new { script_id = ApprovedScripts.Id, script_version = 1,
                sha256 = ApprovedScripts.Sha256, parameters = new { } } }
    };

    internal static async Task RunAsync()
    {
        string root = Path.Combine(Path.GetTempPath(), "nightowl-approved-script-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(root);
        try
        {
            AgentConfig config = new() { MachineId = Guid.NewGuid().ToString(), JobsPath = Path.Combine(root, "jobs"),
                StatePath = Path.Combine(root, "state.json"), PendingResultsPath = Path.Combine(root, "results"),
                LogPath = Path.Combine(root, "log.jsonl"), OperationalActionsEnabled = true };
            config.AllowedJobTypes.Add("operational_action");
            config.AllowedOperationalActions.Add("run_approved_script");
            JobExecutionPolicy policy = new(new JobStore(config.JobsPath));
            Check(!policy.Prepare(config, Job()).ShouldExecute
                && !OperationalActions.Capabilities(config).Contains(ApprovedScripts.Capability),
                "Default script gate open");
            ConfigService.ApplyConfigMigrations(config);
            Check(config.ApprovedScriptsEnabled && config.AllowedScriptVersions.Contains("environment_diagnostic:1"),
                "RC49 configuration migration did not provision the approved script catalog");
            Check(OperationalActions.Capabilities(config).Contains(ApprovedScripts.Capability), "Pinned capability missing");
            var timedJob = Job();
            timedJob.TimeoutSeconds = 60;
            Check(JobExecutionPolicy.ResolveTimeoutSeconds(timedJob) == 60,
                "Approved script timeout was capped by the generic operational-action timeout.");
            var good = new Dictionary<string, object?> { ["script_id"] = ApprovedScripts.Id,
                ["script_version"] = 1, ["sha256"] = ApprovedScripts.Sha256, ["parameters"] = new { } };
            foreach (var (field, value) in new (string, object?)[] { ("script_id", "unknown"), ("script_version", 2),
                ("script_version", true), ("script_version", "1"), ("sha256", new string('0', 64)),
                ("parameters", new { command = "whoami" }), ("content", "whoami"), ("runtime", "cmd.exe"), ("path", "C:\\anything.ps1") })
            {
                var bad = new Dictionary<string, object?>(good) { [field] = value };
                Check(!policy.Prepare(config, Job(bad)).ShouldExecute, "Untrusted script reference accepted");
            }
            string content = ApprovedScripts.Content();
            Check(Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(content))).ToLowerInvariant() == ApprovedScripts.Sha256,
                "Actual embedded bytes mismatch");
            await ProcessLimits();
            JsonlLogger logger = new(config.LogPath);
            JobExecutor executor = new(new WindowsInventoryCollector(logger, _ => throw new Exception("No inventory")), logger, policy);
            var job = Job();
            job.TimeoutSeconds = ApprovedScripts.TimeoutSeconds(job);
            JobExecutionResult result = await executor.ExecuteAsync(config, job, CancellationToken.None);
            Check(result.Status == "completed" && result.ExitCode == 0 && result.Stderr == "" && result.Stdout.Contains("powershell_version"),
                "Actual diagnostic script failed: " + JsonSerializer.Serialize(result.Result));
            using var output = JsonDocument.Parse(JsonSerializer.Serialize(result.Result));
            Check(output.RootElement.GetProperty("output").GetProperty("sha256").GetString() == ApprovedScripts.Sha256,
                "Execution provenance lost");
            Check(result.DurationSeconds >= 0 && policy.Store.Load(job.Id)!.Status == "completed", "Result not persisted");
            Check((await executor.ExecuteAsync(config, job, CancellationToken.None)).Status == "duplicate", "Duplicate script executed");
            var diagnostics = new (string Id, int Version, string Hash, object Parameters, string ExpectedField)[]
            {
                ("connectivity_dns", 1, "1b7a6d2653d88ea2df2d76c0e1f4e87bd0e5c30c7ed48d84570a8bfe2b10d757",
                    new { hostname = "localhost" }, "resolution"),
                ("domain_secure_channel", 1, "d2e5b9e96e15a17a5046694afe5381ac0b60da7b61df32549ebc33b36024d75f",
                    new { }, "secure_channel"),
                ("printer_spooler", 1, "15a7f939bbe761ce21108cb986966767c67c4080fa6460657f30580b15dd270d",
                    new { }, "spooler_state"),
                ("storage_diagnostic", 1, "b10f0a5569e88e91b9f19c74ff8c7196443d529678f0043c0c73ca48c09a2e6c",
                    new { }, "volumes"),
                ("connectivity_dns", 2, "857cb587cd3ac5d5c01554e7e6ce82ed18dc8873cc3d9bcb00159354e8608031",
                    new { hostname = "localhost" }, "query_status"),
                ("domain_secure_channel", 2, "d79eacedbedbb56e77392c2bb30fdef0de69d1290be383d6bf7cb13c497957bf",
                    new { }, "domain_membership"),
                ("printer_spooler", 2, "5496f39c28d75f37e5d61cac00546d3379846f6c199c0387e82e63ed88de4398",
                    new { }, "collection_status"),
                ("storage_diagnostic", 2, "222a0e78f0c3a914b412d6dffd881d520140f52bc33e8f099f07650e8355bf91",
                    new { }, "query_status")
            };
            foreach (var diagnostic in diagnostics)
            {
                config.AllowedScriptVersions.Add(diagnostic.Id + ":" + diagnostic.Version);
                var parameters = JsonSerializer.SerializeToElement(diagnostic.Parameters);
                var reference = JsonSerializer.SerializeToElement(new { script_id = diagnostic.Id, script_version = diagnostic.Version,
                    sha256 = diagnostic.Hash, parameters });
                var request = new AgentJobRequest { Id = Guid.NewGuid().ToString(), Type = "operational_action",
                    TimeoutSeconds = ApprovedScripts.TimeoutSeconds(new AgentJobRequest { Payload = new()
                        { ["parameters"] = new Dictionary<string, object?> { ["script_id"] = diagnostic.Id, ["script_version"] = diagnostic.Version } } }),
                    Payload = new() { ["action_id"] = "run_approved_script", ["action_version"] = 1,
                        ["parameters"] = reference } };
                var execution = await ApprovedScripts.ExecuteAsync(config, request, CancellationToken.None);
                using var diagnosticOutput = JsonDocument.Parse(JsonSerializer.Serialize(execution.Output));
                Check(diagnosticOutput.RootElement.GetProperty("script_id").GetString() == diagnostic.Id &&
                    diagnosticOutput.RootElement.GetProperty("diagnostic").TryGetProperty(diagnostic.ExpectedField, out _),
                    "Approved diagnostic did not return its typed result: " + diagnostic.Id);
            }
            ValidateDiagnosticContracts();
            config.AllowedScriptVersions.Clear();
            Check(!policy.Prepare(config, Job()).ShouldExecute
                && !OperationalActions.Capabilities(config).Contains(ApprovedScripts.Capability), "Local revocation ignored");
            Console.WriteLine("PASS approved scripts: embedded v1/v2 diagnostics executed in Windows PowerShell 5.1; pinned bytes, result certainty, gates/schema, persistence/duplicate, revocation, cancellation/timeout, bounded output and child denial.");
        }
        finally { Directory.Delete(root, true); }
    }

    private static void ValidateDiagnosticContracts()
    {
        static void Accept(string id, string json)
        {
            using JsonDocument document = JsonDocument.Parse(json);
            ApprovedScripts.ValidateDiagnostic(id, 2, document.RootElement);
        }
        static void Reject(string id, string json)
        {
            try { Accept(id, json); throw new Exception("Inconsistent diagnostic result accepted: " + id); }
            catch (ScriptExecutionFailure) { }
        }
        Accept("connectivity_dns", """{"hostname":"absent.example","query_status":"complete","resolution":"no_ip_records","addresses":[]}""");
        Accept("connectivity_dns", """{"hostname":"absent.example","query_status":"failed","resolution":"indeterminate","addresses":[]}""");
        Reject("connectivity_dns", """{"hostname":"absent.example","query_status":"failed","resolution":"no_ip_records","addresses":[]}""");
        Accept("domain_secure_channel", """{"computer_name":"TEST","query_status":"failed","domain_membership":"indeterminate","domain":null,"secure_channel":"indeterminate"}""");
        Reject("domain_secure_channel", """{"computer_name":"TEST","query_status":"failed","domain_membership":"not_joined","domain":null,"secure_channel":"not_applicable"}""");
        Accept("printer_spooler", """{"collection_status":"partial","service_query_status":"complete","spooler_state":"Running","startup_query_status":"complete","startup_type":"Automatic","queue_query_status":"failed","queue_count":null}""");
        Reject("printer_spooler", """{"collection_status":"partial","service_query_status":"complete","spooler_state":"Running","startup_query_status":"complete","startup_type":"Automatic","queue_query_status":"failed","queue_count":0}""");
        Accept("storage_diagnostic", """{"query_status":"complete","volumes":[]}""");
        Accept("storage_diagnostic", """{"query_status":"failed","volumes":null}""");
        Reject("storage_diagnostic", """{"query_status":"failed","volumes":[]}""");
    }

    private static async Task ProcessLimits()
    {
        string runtime = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System), "WindowsPowerShell", "v1.0", "powershell.exe");
        string[] args = { "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "-" };
        string? previous = Environment.GetEnvironmentVariable("NIGHTOWL_SCRIPT_TEST_SECRET");
        try
        {
            Environment.SetEnvironmentVariable("NIGHTOWL_SCRIPT_TEST_SECRET", "synthetic-never-output");
            var clean = await OwnedProcess.CaptureAsync(runtime, args,
                "if($env:NIGHTOWL_SCRIPT_TEST_SECRET){exit 9}; [Console]::WriteLine('ENVIRONMENT_CLEAN')\n", 1024, CancellationToken.None);
            Check(clean.ExitCode == 0 && clean.Stdout.Contains("ENVIRONMENT_CLEAN"), "Parent secret environment inherited");
        }
        finally { Environment.SetEnvironmentVariable("NIGHTOWL_SCRIPT_TEST_SECRET", previous); }
        // Synthetic helper inputs are test-only, never exposed by the approved script API.
        var large = await OwnedProcess.CaptureAsync(runtime, args, "[Console]::Write(('x' * 100000))\n", 1024, CancellationToken.None);
        Check(large.OutputLimitReached && Encoding.UTF8.GetByteCount(large.Stdout + large.Stderr) <= 1024, "Output not bounded during read");
        var failure = await OwnedProcess.CaptureAsync(runtime, args, "[Console]::Error.WriteLine('synthetic-error'); exit 7\n", 1024, CancellationToken.None);
        Check(failure.ExitCode == 7 && failure.Stderr.Contains("synthetic-error"), "Exit/stderr not captured");
        foreach (var capture in new[] { new OwnedProcess.Capture(7, "synthetic-private-output", "synthetic-private-error", false),
            new OwnedProcess.Capture(0, "{\"secret\":\"synthetic-private-output\"}", "", false),
            new OwnedProcess.Capture(1, "synthetic-private-output", "", true) })
        {
            try { ApprovedScripts.Confirm(capture); throw new Exception("Invalid result accepted"); }
            catch (ScriptExecutionFailure error)
            {
                Check(error.ExitCode == capture.ExitCode && error.Message.StartsWith("SCRIPT_") && !error.ToString().Contains("synthetic-private"),
                    "Exit code lost or private output leaked");
            }
        }
        foreach (bool timeout in new[] { false, true })
        {
            using CancellationTokenSource stop = new();
            var pending = OwnedProcess.CaptureAsync(runtime, args, "while ($true) { Start-Sleep -Milliseconds 50 }\n\n", 1024, stop.Token);
            if (timeout) stop.CancelAfter(700); else { await Task.Delay(700); stop.Cancel(); }
            Stopwatch elapsed = Stopwatch.StartNew();
            try { await pending; throw new Exception("Cancelled process returned success"); }
            catch (OperationCanceledException) { }
            Check(elapsed.Elapsed < TimeSpan.FromSeconds(10), "Process cancellation did not complete");
        }
        var child = await OwnedProcess.CaptureAsync(runtime, args,
            "$ErrorActionPreference='Stop'; try { $p=[Diagnostics.Process]::Start($PSHOME+'\\powershell.exe','-NoProfile -NonInteractive -Command exit'); if($null -ne $p){ $p.WaitForExit(); [Console]::WriteLine('CHILD_RAN') } } catch { [Console]::WriteLine('CHILD_DENIED') }\n\n",
            4096, CancellationToken.None);
        Check(child.Stdout.Contains("CHILD_DENIED") && !child.Stdout.Contains("CHILD_RAN"), "Single-process limit not enforced");
    }
}
