using System.Text.Json;
using System.Diagnostics;
using NightOwl.Agent.Windows.Jobs;
using NightOwl.Agent.Windows.Models;

internal static class DiskCleanupTests
{
    private static void Check(bool value, string message)
    {
        if (!value) throw new Exception(message);
    }

    public static void Run()
    {
        string sandbox = Path.Combine(Path.GetTempPath(), "nightowl-disk-cleanup-test-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(sandbox);
        try
        {
            string rootPath = Path.Combine(sandbox, "Temp");
            Directory.CreateDirectory(rootPath);
            Check(DiskCleanupAgent.TryCanonicalRoot(rootPath, out string canonical), "Synthetic root did not open safely");
            var root = new DiskCleanupAgent.Root("windows_temp", rootPath, canonical, Path.GetPathRoot(rootPath)![..2]);
            string machine = Guid.NewGuid().ToString();
            DateTime old = DateTime.UtcNow.AddDays(-30);

            string lockedPath = Path.Combine(rootPath, "locked.tmp");
            File.WriteAllText(lockedPath, "synthetic only");
            File.SetLastWriteTimeUtc(lockedPath, old);
            var lockedRows = new List<DiskCleanupAgent.Candidate>();
            DiskCleanupAgent.AddCandidate(lockedPath, root, machine, DateTime.UtcNow.AddDays(-15), lockedRows);
            Check(lockedRows.Count == 1, "Old synthetic file was not included in preview discovery");
            using (new FileStream(lockedPath, FileMode.Open, FileAccess.ReadWrite, FileShare.None))
            {
                var locked = DiskCleanupAgent.TryDelete(lockedRows[0], root.Volume, machine, DateTime.UtcNow.AddDays(-15));
                Check(Equals(locked["status"], "skipped") && Equals(locked["reason"], "in_use"),
                    "Locked file was not skipped as in_use");
            }
            Check(File.Exists(lockedPath), "Locked file was deleted");

            string changedPath = Path.Combine(rootPath, "changed.tmp");
            File.WriteAllText(changedPath, "preview identity");
            File.SetLastWriteTimeUtc(changedPath, old);
            var changedRows = new List<DiskCleanupAgent.Candidate>();
            DiskCleanupAgent.AddCandidate(changedPath, root, machine, DateTime.UtcNow.AddDays(-15), changedRows);
            Check(changedRows.Count == 1, "Mutation fixture was not discovered");
            string movedPath = changedPath + ".moved";
            File.Move(changedPath, movedPath);
            File.WriteAllText(changedPath, "replacement object");
            File.SetLastWriteTimeUtc(changedPath, old);
            var changed = DiskCleanupAgent.TryDelete(changedRows[0], root.Volume, machine, DateTime.UtcNow.AddDays(-15));
            Check(Equals(changed["status"], "skipped") && Equals(changed["reason"], "changed"),
                "A path replacement after preview was not detected");
            Check(File.Exists(changedPath) && File.Exists(movedPath), "Path race deleted one of the replacement objects");

            string external = Path.Combine(sandbox, "outside");
            Directory.CreateDirectory(external);
            string externalFile = Path.Combine(external, "outside.tmp");
            File.WriteAllText(externalFile, "outside authorized root");
            string link = Path.Combine(rootPath, "redirect");
            try
            {
                using Process junction = Process.Start(new ProcessStartInfo("cmd.exe")
                {
                    UseShellExecute = false, CreateNoWindow = true,
                    ArgumentList = { "/c", "mklink", "/J", link, external },
                    RedirectStandardError = true, RedirectStandardOutput = true
                }) ?? throw new IOException("Could not start junction fixture command.");
                junction.WaitForExit();
                if (junction.ExitCode != 0) throw new IOException("Junction fixture is unavailable.");
                var linkRows = new List<DiskCleanupAgent.Candidate>();
                DiskCleanupAgent.AddCandidate(Path.Combine(link, "outside.tmp"), root, machine, DateTime.UtcNow.AddDays(-15), linkRows);
                Check(linkRows.Count == 0 && File.Exists(externalFile), "Reparse point was followed during discovery");
            }
            catch (Exception ex) when (ex is UnauthorizedAccessException or IOException or System.ComponentModel.Win32Exception)
            {
                Console.WriteLine("Disk cleanup junction fixture skipped: runner policy does not allow junction creation.");
            }

            using JsonDocument parameters = JsonDocument.Parse("""{"mode":"preview","categories":["windows_temp"],"min_age_days":15,"max_bytes":1048576,"volume":"C:"}""");
            AgentConfig config = new() { MachineId = machine, OperationalActionsEnabled = true };
            config.AllowedJobTypes.Add("operational_action");
            config.AllowedOperationalActions.Add("disk_cleanup");
            var job = new AgentJobRequest { Id = Guid.NewGuid().ToString(), Type = "operational_action", Payload = new() };
            DiskCleanupAgent.ValidateParameters(config, job, parameters.RootElement, "preview");
            using JsonDocument arbitraryVolume = JsonDocument.Parse("""{"mode":"preview","categories":["windows_temp"],"min_age_days":15,"max_bytes":1048576,"volume":"C:\\Temp"}""");
            bool rejected = false;
            try { DiskCleanupAgent.ValidateParameters(config, job, arbitraryVolume.RootElement, "preview"); }
            catch (InvalidOperationException) { rejected = true; }
            Check(rejected, "An arbitrary filesystem path was accepted as a volume");
            string previewId = Guid.NewGuid().ToString();
            string previewItemId = new string('a', 64);
            string digest = DiskCleanupAgent.Digest(machine, previewId, new Dictionary<string, object?> {
                ["mode"] = "preview", ["categories"] = new[] { "windows_temp" }, ["min_age_days"] = 15,
                ["max_bytes"] = 1048576L, ["volume"] = "C:" }, new[] { previewItemId });
            string crossLanguageDigest = DiskCleanupAgent.Digest("1eca4af2-4950-4a2d-9b9f-fa7010a62464",
                "a1093421-0123-4b98-8123-456789abcdef", new Dictionary<string, object?> {
                    ["mode"] = "preview", ["categories"] = new[] { "windows_temp" }, ["min_age_days"] = 15,
                    ["max_bytes"] = 1048576L, ["volume"] = "C:" }, new[] { previewItemId });
            Check(crossLanguageDigest == "d71675cbdcf4a6c3738840f9e4a2102712363cae6ebe03420db4d6e5a8704960",
                "Preview digest does not match the Django canonical JSON contract");
            using JsonDocument executeManifest = JsonDocument.Parse(JsonSerializer.Serialize(new {
                mode = "execute", categories = new[] { "windows_temp" }, min_age_days = 15, max_bytes = 1048576,
                volume = "C:", preview_job_id = previewId, preview_sha256 = digest, confirm_cleanup = true,
                items = new[] { new { item_id = previewItemId, category = "windows_temp", size_bytes = 100,
                    last_write_utc = "2026-01-01T00:00:00.0000000Z" } }
            }));
            Check(DiskCleanupAgent.PreviewDigestMatches(machine, executeManifest.RootElement),
                "Python-compatible preview digest did not validate for the immutable manifest");
            using JsonDocument changedManifest = JsonDocument.Parse(JsonSerializer.Serialize(new {
                mode = "execute", categories = new[] { "windows_temp" }, min_age_days = 15, max_bytes = 1048576,
                volume = "C:", preview_job_id = previewId, preview_sha256 = new string('0', 64), confirm_cleanup = true,
                items = new[] { new { item_id = previewItemId, category = "windows_temp", size_bytes = 100,
                    last_write_utc = "2026-01-01T00:00:00.0000000Z" } }
            }));
            Check(!DiskCleanupAgent.PreviewDigestMatches(machine, changedManifest.RootElement),
                "A changed preview digest was accepted by the local agent contract");
            Check(OperationalActions.Capabilities(config).Contains("disk_cleanup:1"), "Explicit cleanup capability missing");

            var nonAdmin = new TestNative { IsAdministrator = false };
            var fakeCleanup = new TestCleanup();
            var actionJob = new AgentJobRequest { Id = Guid.NewGuid().ToString(), Type = "operational_action",
                Payload = new() { ["action_id"] = "disk_cleanup", ["action_version"] = 1,
                    ["parameters"] = new { mode = "preview", categories = new[] { "windows_temp" },
                        min_age_days = 15, max_bytes = 1024, volume = "C:" } } };
            try { new OperationalActions(native: nonAdmin, diskCleanup: fakeCleanup).Execute(config, actionJob, CancellationToken.None);
                throw new Exception("Disk cleanup was allowed without an elevated service identity"); }
            catch (InvalidOperationException ex) when (ex.Message == "action_admin_required") { }
            Check(fakeCleanup.Calls == 0, "Cleanup executor ran before the administrator gate");
            nonAdmin.IsAdministrator = true;
            new OperationalActions(native: nonAdmin, diskCleanup: fakeCleanup).Execute(config, actionJob, CancellationToken.None);
            Check(fakeCleanup.Calls == 1, "Authorized elevated service did not reach the cleanup executor");

            var timeoutJob = new AgentJobRequest { Id = Guid.NewGuid().ToString(), Type = "operational_action",
                TimeoutSeconds = 3600, Payload = new() { ["action_id"] = "disk_cleanup", ["action_version"] = 1,
                    ["parameters"] = new { mode = "policy", categories = new[] { "windows_temp" },
                        min_age_days = 15, max_bytes = 1024, volume = "C:" } } };
            Check(JobExecutionPolicy.ResolveTimeoutSeconds(timeoutJob) == 900,
                "Disk cleanup timeout was not clamped to the catalog limit");
        }
        finally { try { Directory.Delete(sandbox, recursive: true); } catch { } }
        Console.WriteLine("Disk cleanup safety tests passed.");
    }

    private sealed class TestNative : IOperationalActionNative
    {
        public bool IsAdministrator { get; set; }
        public void FlushDns() { }
        public string QueryService(string name) => "Running";
    }

    private sealed class TestCleanup : IDiskCleanupAction
    {
        public int Calls { get; private set; }
        public object Execute(AgentConfig config, AgentJobRequest job, CancellationToken ct)
        { Calls++; return new { accepted = true }; }
    }
}
