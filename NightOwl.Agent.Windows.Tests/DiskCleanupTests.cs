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
            string volume = Path.GetPathRoot(rootPath)![..2];
            Check(DiskCleanupAgent.TryValidatePathChain(rootPath, volume, out string canonical,
                out uint volumeSerial, out _, requireDirectory: true), "Synthetic root did not open safely");
            var root = new DiskCleanupAgent.Root("windows_temp", rootPath, canonical, volume, volumeSerial);
            string machine = Guid.NewGuid().ToString();
            DateTime old = DateTime.UtcNow.AddDays(-30);

            DateTime ageThreshold = DateTime.UtcNow.AddDays(-16);
            Check(DiskCleanupAgent.IsAtLeastAge(ageThreshold.ToFileTimeUtc(), ageThreshold),
                "A file exactly at the age threshold was not considered eligible");
            Check(DiskCleanupAgent.IsAtLeastAge(ageThreshold.AddTicks(-1).ToFileTimeUtc(), ageThreshold),
                "An older file was not considered eligible");
            Check(!DiskCleanupAgent.IsAtLeastAge(ageThreshold.AddTicks(1).ToFileTimeUtc(), ageThreshold),
                "A recent file past the threshold was considered eligible");

            var cancellationRows = new List<DiskCleanupAgent.Candidate>
            {
                new(new string('a', 64), "windows_temp", "synthetic-a", canonical, 10, old.ToFileTimeUtc(), volumeSerial),
                new(new string('b', 64), "windows_temp", "synthetic-b", canonical, 20, old.ToFileTimeUtc(), volumeSerial)
            };
            using (var cancellation = new CancellationTokenSource())
            {
                DiskCleanupAgent.ApplyResult partial = DiskCleanupAgent.ApplyCandidates(cancellationRows, candidate =>
                {
                    cancellation.Cancel();
                    return new Dictionary<string, object?> { ["item_id"] = candidate.Id,
                        ["status"] = "removed", ["reason"] = "" };
                }, null, cancellation.Token);
                Check(partial.InterruptedAfterMutation
                    && Equals(partial.Outcomes[0]["status"], "removed")
                    && Equals(partial.Outcomes[1]["reason"], "cancelled"),
                    "Cancellation after a removal did not preserve completed and pending item evidence");
            }
            using (var cancellation = new CancellationTokenSource())
            {
                cancellation.Cancel();
                bool cancelledWithoutMutation = false;
                try { _ = DiskCleanupAgent.ApplyCandidates(cancellationRows, _ => throw new Exception("must not run"), null, cancellation.Token); }
                catch (OperationCanceledException) { cancelledWithoutMutation = true; }
                Check(cancelledWithoutMutation, "Cancellation before mutation should remain a cancellation, not a partial result");
            }

            string ageRecent = Path.Combine(rootPath, "recent.tmp");
            File.WriteAllText(ageRecent, "recent synthetic file");
            File.SetLastWriteTimeUtc(ageRecent, ageThreshold.AddMinutes(1));
            var recentRows = new List<DiskCleanupAgent.Candidate>();
            DiskCleanupAgent.AddCandidate(ageRecent, root, machine, ageThreshold, recentRows);
            Check(recentRows.Count == 0, "A recent synthetic file was included in preview discovery");
            string ageExact = Path.Combine(rootPath, "exact-boundary.tmp");
            File.WriteAllText(ageExact, "exact synthetic file");
            File.SetLastWriteTimeUtc(ageExact, ageThreshold);
            DateTime exactStored = File.GetLastWriteTimeUtc(ageExact);
            var exactRows = new List<DiskCleanupAgent.Candidate>();
            DiskCleanupAgent.AddCandidate(ageExact, root, machine, exactStored, exactRows);
            Check(exactRows.Count == 1, "A synthetic file exactly at the stored age boundary was excluded");
            string ageOld = Path.Combine(rootPath, "old-boundary.tmp");
            File.WriteAllText(ageOld, "old synthetic file");
            File.SetLastWriteTimeUtc(ageOld, ageThreshold.AddMinutes(-1));
            var ageOldRows = new List<DiskCleanupAgent.Candidate>();
            DiskCleanupAgent.AddCandidate(ageOld, root, machine, ageThreshold, ageOldRows);
            Check(ageOldRows.Count == 1, "An old synthetic file was excluded from preview discovery");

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

            string modifiedPath = Path.Combine(rootPath, "modified-after-preview.tmp");
            File.WriteAllText(modifiedPath, "old content");
            File.SetLastWriteTimeUtc(modifiedPath, old);
            var modifiedRows = new List<DiskCleanupAgent.Candidate>();
            DiskCleanupAgent.AddCandidate(modifiedPath, root, machine, DateTime.UtcNow.AddDays(-15), modifiedRows);
            Check(modifiedRows.Count == 1, "Age revalidation fixture was not discovered");
            File.SetLastWriteTimeUtc(modifiedPath, DateTime.UtcNow);
            var modified = DiskCleanupAgent.TryDelete(modifiedRows[0], root.Volume, machine, DateTime.UtcNow.AddDays(-15));
            Check(Equals(modified["status"], "skipped") && File.Exists(modifiedPath),
                "A file whose age changed after preview was deleted");

            string external = Path.Combine(sandbox, "outside");
            Directory.CreateDirectory(external);
            string externalFile = Path.Combine(external, "outside.tmp");
            File.WriteAllText(externalFile, "outside authorized root");
            string intermediate = Path.Combine(rootPath, "parent");
            Directory.CreateDirectory(intermediate);
            string link = Path.Combine(intermediate, "redirect");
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
                string redirectedPath = Path.Combine(link, "outside.tmp");
                DiskCleanupAgent.AddCandidate(redirectedPath, root, machine, DateTime.UtcNow.AddDays(-15), linkRows);
                Check(linkRows.Count == 0 && File.Exists(externalFile), "An intermediate reparse point was followed during discovery");
                Check(!DiskCleanupAgent.TryValidatePathChain(externalFile, volume, out _, out _, out _, canonical),
                    "An arbitrary target outside the trusted profile/root was accepted");
            }
            catch (Exception ex) when (ex is UnauthorizedAccessException or IOException or System.ComponentModel.Win32Exception)
            {
                Console.WriteLine("Disk cleanup junction fixture skipped: runner policy does not allow junction creation.");
            }

            string hardLinkSource = Path.Combine(rootPath, "hardlink-source.tmp");
            string hardLinkAlias = Path.Combine(rootPath, "hardlink-alias.tmp");
            File.WriteAllText(hardLinkSource, "shared synthetic data");
            File.SetLastWriteTimeUtc(hardLinkSource, old);
            try
            {
                using Process hardLink = Process.Start(new ProcessStartInfo("cmd.exe")
                {
                    UseShellExecute = false, CreateNoWindow = true,
                    ArgumentList = { "/c", "mklink", "/H", hardLinkAlias, hardLinkSource },
                    RedirectStandardError = true, RedirectStandardOutput = true
                }) ?? throw new IOException("Could not start hard-link fixture command.");
                hardLink.WaitForExit();
                if (hardLink.ExitCode != 0) throw new IOException("Hard-link fixture is unavailable.");
                var hardLinkRows = new List<DiskCleanupAgent.Candidate>();
                DiskCleanupAgent.AddCandidate(hardLinkSource, root, machine, DateTime.UtcNow.AddDays(-15), hardLinkRows);
                Check(hardLinkRows.Count == 0 && File.Exists(hardLinkSource) && File.Exists(hardLinkAlias),
                    "A multiply linked file was selected for deletion");
            }
            catch (Exception ex) when (ex is UnauthorizedAccessException or IOException or System.ComponentModel.Win32Exception)
            {
                Console.WriteLine("Disk cleanup hard-link fixture skipped: runner policy does not allow hard-link creation.");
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
