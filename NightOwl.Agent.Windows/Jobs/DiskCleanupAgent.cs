using System.Globalization;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.Win32;
using Microsoft.Win32.SafeHandles;
using NightOwl.Agent.Windows.Models;
using System.Runtime.InteropServices;

namespace NightOwl.Agent.Windows.Jobs;

/// <summary>Closed cleanup catalog. Paths are derived only from fixed Windows roots.</summary>
public sealed class DiskCleanupAgent : IDiskCleanupAction
{
    public const int MaxItems = 200;
    public const long MaxBytes = 10L * 1024 * 1024 * 1024;
    private const uint ReadAttributes = 0x80;
    private const uint DeleteAccess = 0x00010000;
    private const uint ShareRead = 0x1, ShareWrite = 0x2;
    private const uint OpenExisting = 3;
    private const uint OpenReparsePoint = 0x00200000, BackupSemantics = 0x02000000;
    private const uint FileDispositionInfo = 4;
    private static readonly HashSet<string> Categories = new(StringComparer.Ordinal)
        { "windows_temp", "user_temp", "wer_reports", "crash_dumps" };

    internal sealed record Root(string Category, string Path, string Canonical, string Volume);
    internal sealed record Candidate(string Id, string Category, string Path, string Root,
        long Size, long LastWriteFileTime);
    internal sealed record DiscoveryResult(List<Candidate> Selected,
        Dictionary<string, int> SkippedByCategoryAndReason, bool ScanLimited);
    private sealed class ScanBudget { public int Visited; public bool Limited; }

    public static void ValidateParameters(AgentConfig config, AgentJobRequest job, JsonElement p, string mode)
    {
        if (!config.AllowedOperationalActions.Contains("disk_cleanup", StringComparer.Ordinal)
            || !config.OperationalActionsEnabled)
            throw new InvalidOperationException("disk_cleanup_not_authorized");
        if (!p.TryGetProperty("categories", out JsonElement categories) || categories.ValueKind != JsonValueKind.Array
            || categories.GetArrayLength() is < 1 or > 4)
            throw new InvalidOperationException("disk_cleanup_invalid_categories");
        var seen = new HashSet<string>(StringComparer.Ordinal);
        foreach (JsonElement category in categories.EnumerateArray())
            if (category.ValueKind != JsonValueKind.String || !Categories.Contains(category.GetString()!)
                || !seen.Add(category.GetString()!))
                throw new InvalidOperationException("disk_cleanup_invalid_categories");
        if (!p.TryGetProperty("min_age_days", out JsonElement age) || !age.TryGetInt32(out int days) || days is < 1 or > 3650
            || !p.TryGetProperty("max_bytes", out JsonElement max) || !max.TryGetInt64(out long maxBytes)
            || maxBytes is < 1 or > MaxBytes)
            throw new InvalidOperationException("disk_cleanup_invalid_limits");
        if (!p.TryGetProperty("volume", out JsonElement volume) || volume.ValueKind != JsonValueKind.String
            || !System.Text.RegularExpressions.Regex.IsMatch(volume.GetString() ?? "", @"\A[A-Za-z]:\z", System.Text.RegularExpressions.RegexOptions.CultureInvariant))
            throw new InvalidOperationException("disk_cleanup_invalid_volume");
        if (mode == "execute")
        {
            if (!Guid.TryParse(p.GetProperty("preview_job_id").GetString(), out _)
                || !System.Text.RegularExpressions.Regex.IsMatch(p.GetProperty("preview_sha256").GetString() ?? "", @"\A[0-9a-f]{64}\z")
                || p.GetProperty("confirm_cleanup").ValueKind != JsonValueKind.True
                || p.GetProperty("items").ValueKind != JsonValueKind.Array
                || p.GetProperty("items").GetArrayLength() is < 1 or > MaxItems)
                throw new InvalidOperationException("disk_cleanup_invalid_confirmation");
            var ids = new HashSet<string>(StringComparer.Ordinal);
            foreach (JsonElement item in p.GetProperty("items").EnumerateArray())
                if (item.ValueKind != JsonValueKind.Object
                    || !item.EnumerateObject().Select(x => x.Name).Order().SequenceEqual(
                        new[] { "category", "item_id", "last_write_utc", "size_bytes" })
                    || !System.Text.RegularExpressions.Regex.IsMatch(item.GetProperty("item_id").GetString() ?? "", @"\A[0-9a-f]{64}\z")
                    || !Categories.Contains(item.GetProperty("category").GetString() ?? "")
                    || !item.GetProperty("size_bytes").TryGetInt64(out long itemSize) || itemSize < 0
                    || !DateTimeOffset.TryParse(item.GetProperty("last_write_utc").GetString(), CultureInfo.InvariantCulture,
                        DateTimeStyles.RoundtripKind, out _)
                    || !ids.Add(item.GetProperty("item_id").GetString()!))
                    throw new InvalidOperationException("disk_cleanup_invalid_item_ids");
        }
        if (mode == "policy" && p.TryGetProperty("confirm_cleanup", out _))
            throw new InvalidOperationException("disk_cleanup_invalid_policy_parameters");
        _ = job;
    }

    public object Execute(AgentConfig config, AgentJobRequest job, CancellationToken ct)
    {
        JsonElement payload = JsonSerializer.SerializeToElement(job.Payload);
        JsonElement p = payload.GetProperty("parameters");
        string mode = p.GetProperty("mode").GetString()!;
        ValidateParameters(config, job, p, mode);
        if (mode == "execute")
        {
            if (!PreviewDigestMatches(config.MachineId, p))
                throw new InvalidOperationException("disk_cleanup_preview_digest_invalid");
        }
        string volume = p.GetProperty("volume").GetString()!.ToUpperInvariant();
        long freeSpaceBefore = ReadFreeBytes(volume);
        Dictionary<string, object?>? policyCondition = null;
        if (mode == "policy")
        {
            policyCondition = WindowsUpdateAgent.EvaluatePolicyConditions(payload.GetProperty("policy_context"));
            if (!string.Equals(policyCondition.GetValueOrDefault("state")?.ToString(), "met", StringComparison.Ordinal))
                return BuildResult(config, job, mode, p, Array.Empty<Dictionary<string, object?>>(),
                    freeSpaceBefore, policyCondition, "completed", freeAfter: freeSpaceBefore);
        }
        ct.ThrowIfCancellationRequested();
        var roots = BuildRoots(volume, p.GetProperty("categories").EnumerateArray().Select(x => x.GetString()!).ToArray());
        DiscoveryResult discovery = Discover(config.MachineId, roots,
            p.GetProperty("min_age_days").GetInt32(), p.GetProperty("max_bytes").GetInt64(), ct);
        List<Candidate> candidates = discovery.Selected;
        if (mode == "preview")
        {
            var items = candidates.Select(x => PreviewItem(x)).ToList();
            string digest = Digest(config.MachineId, job.Id, Parameters(p, "preview"), items.Select(x => x["item_id"]!.ToString()!).ToArray());
            var counts = p.GetProperty("categories").EnumerateArray().Select(x => x.GetString()!).Distinct(StringComparer.Ordinal)
                .ToDictionary(category => category, category => candidates.Count(x => x.Category == category), StringComparer.Ordinal);
            var totals = p.GetProperty("categories").EnumerateArray().Select(x => x.GetString()!).Distinct(StringComparer.Ordinal)
                .ToDictionary(category => category, category => candidates.Where(x => x.Category == category).Sum(x => x.Size), StringComparer.Ordinal);
            return new Dictionary<string, object?> { ["schema_version"] = 1, ["action_id"] = "disk_cleanup",
                ["action_version"] = 1, ["mode"] = "preview", ["machine_id"] = config.MachineId,
                ["volume"] = volume, ["preview_sha256"] = digest, ["preview_job_id"] = "", ["items"] = items,
                ["criteria"] = Parameters(p, "preview"), ["estimated_bytes_by_category"] = totals,
                ["eligible_count_by_category"] = counts,
                ["skipped_by_category_reason"] = discovery.SkippedByCategoryAndReason,
                ["scan_limited"] = discovery.ScanLimited,
                ["free_space_before_bytes"] = freeSpaceBefore };
        }
        string previewDigest;
        string referenceJob;
        var preSkipped = new List<Dictionary<string, object?>>();
        if (mode == "execute")
        {
            previewDigest = p.GetProperty("preview_sha256").GetString()!;
            referenceJob = p.GetProperty("preview_job_id").GetString()!;
            JsonElement[] manifest = p.GetProperty("items").EnumerateArray().ToArray();
            var candidatesById = candidates.ToDictionary(item => item.Id, StringComparer.Ordinal);
            var exact = new List<Candidate>();
            var changed = new List<Dictionary<string, object?>>();
            foreach (JsonElement row in manifest)
            {
                string id = row.GetProperty("item_id").GetString()!;
                if (candidatesById.TryGetValue(id, out Candidate? candidate)) exact.Add(candidate);
                else changed.Add(Skipped(id, row.GetProperty("category").GetString()!,
                    row.GetProperty("size_bytes").GetInt64(),
                    DateTimeOffset.Parse(row.GetProperty("last_write_utc").GetString()!, CultureInfo.InvariantCulture)
                        .UtcDateTime.ToFileTimeUtc(), "changed"));
            }
            candidates = exact;
            preSkipped.AddRange(changed);
        }
        else
        {
            referenceJob = job.Id;
            var previewItems = candidates.Select(x => PreviewItem(x)).ToList();
            previewDigest = Digest(config.MachineId, job.Id, Parameters(p, "policy"), previewItems.Select(x => x["item_id"]!.ToString()!).ToArray());
        }
        long freeBefore = freeSpaceBefore;
        var outcomes = new List<Dictionary<string, object?>>(preSkipped);
        foreach (Candidate candidate in candidates)
        {
            ct.ThrowIfCancellationRequested();
            if (mode == "policy")
            {
                policyCondition = WindowsUpdateAgent.EvaluatePolicyConditions(payload.GetProperty("policy_context"));
                if (!string.Equals(policyCondition.GetValueOrDefault("state")?.ToString(), "met", StringComparison.Ordinal))
                {
                    outcomes.Add(Skipped(candidate.Id, candidate.Category, candidate.Size,
                        candidate.LastWriteFileTime, "condition_not_met"));
                    foreach (Candidate pending in candidates.SkipWhile(item => item.Id != candidate.Id).Skip(1))
                        outcomes.Add(Skipped(pending.Id, pending.Category, pending.Size,
                            pending.LastWriteFileTime, "condition_not_met"));
                    break;
                }
            }
            var outcome = TryDelete(candidate, volume, config.MachineId, (DateTimeOffset.UtcNow - TimeSpan.FromDays(p.GetProperty("min_age_days").GetInt32())).UtcDateTime);
            outcomes.Add(outcome);
        }
        long freeAfter = ReadFreeBytes(volume);
        long removed = outcomes.Where(x => Equals(x["status"], "removed")).Sum(x => Convert.ToInt64(x["size_bytes"], CultureInfo.InvariantCulture));
        string status = outcomes.Any(x => Equals(x["status"], "skipped")) ?
            (removed > 0 ? "partial" : outcomes.Count == 0 ? "completed" : "failed") : "completed";
        return BuildResult(config, job, mode, p, outcomes, freeBefore, policyCondition, status,
            referenceJob, previewDigest, freeAfter, removed, discovery.SkippedByCategoryAndReason,
            discovery.ScanLimited);
    }

    private static Dictionary<string, object?> BuildResult(AgentConfig config, AgentJobRequest job, string mode,
        JsonElement p, IReadOnlyList<Dictionary<string, object?>> items, long freeBefore,
        Dictionary<string, object?>? policyCondition, string status, string previewJobId = "", string previewDigest = "",
        long? freeAfter = null, long bytesRemoved = 0,
        IReadOnlyDictionary<string, int>? discoverySkips = null, bool scanLimited = false)
    {
        string volume = p.GetProperty("volume").GetString()!.ToUpperInvariant();
        var selectedCategories = p.GetProperty("categories").EnumerateArray().Select(x => x.GetString()!).Distinct(StringComparer.Ordinal).ToArray();
        var counts = selectedCategories.ToDictionary(x => x, x => items.Count(item => Equals(item["category"], x)), StringComparer.Ordinal);
        var bytes = selectedCategories.ToDictionary(x => x, x => items.Where(item => Equals(item["category"], x)
            && Equals(item["status"], "removed")).Sum(item => Convert.ToInt64(item["size_bytes"], CultureInfo.InvariantCulture)), StringComparer.Ordinal);
        var skips = items.Where(item => Equals(item["status"], "skipped"))
            .GroupBy(item => item["reason"]?.ToString() ?? "unknown").ToDictionary(group => group.Key, group => group.Count());
        return new Dictionary<string, object?> { ["schema_version"] = 1, ["action_id"] = "disk_cleanup",
            ["action_version"] = 1, ["mode"] = mode, ["machine_id"] = config.MachineId,
            ["volume"] = volume, ["preview_sha256"] = previewDigest, ["items"] = items,
            ["status"] = status, ["confirm_cleanup"] = mode == "execute", ["counts_by_category"] = counts,
            ["eligible_count_by_category"] = counts,
            ["removed_bytes_by_category"] = bytes, ["skipped_by_reason"] = skips,
            ["discovery_skipped_by_category_reason"] = discoverySkips ?? new Dictionary<string, int>(),
            ["scan_limited"] = scanLimited,
            ["free_space_before_bytes"] = freeBefore, ["free_space_after_bytes"] = freeAfter ?? freeBefore,
            ["bytes_removed"] = bytesRemoved,
            ["free_space_delta_bytes"] = freeAfter.HasValue ? freeAfter.Value - freeBefore : null,
            ["policy_condition"] = policyCondition,
            ["preview_job_id"] = mode == "execute" ? previewJobId : mode == "policy" ? job.Id : "" };
    }

    private static Dictionary<string, object?> Parameters(JsonElement p, string mode) => new()
    {
        ["mode"] = mode,
        ["categories"] = p.GetProperty("categories").EnumerateArray().Select(x => x.GetString()!).Order(StringComparer.Ordinal).ToArray(),
        ["min_age_days"] = p.GetProperty("min_age_days").GetInt32(),
        ["max_bytes"] = p.GetProperty("max_bytes").GetInt64(),
        ["volume"] = p.GetProperty("volume").GetString()!.ToUpperInvariant()
    };

    internal static string Digest(string machineId, string jobId, Dictionary<string, object?> parameters, string[] ids)
    {
        var canonical = new SortedDictionary<string, object?>(StringComparer.Ordinal)
        {
            ["item_ids"] = ids.Order(StringComparer.Ordinal).ToArray(),
            ["job_id"] = jobId,
            ["machine_id"] = machineId,
            ["parameters"] = new SortedDictionary<string, object?>(parameters, StringComparer.Ordinal)
        };
        return Convert.ToHexString(SHA256.HashData(Encoding.ASCII.GetBytes(JsonSerializer.Serialize(canonical)))).ToLowerInvariant();
    }

    internal static bool PreviewDigestMatches(string machineId, JsonElement parameters)
    {
        string recomputed = Digest(machineId, parameters.GetProperty("preview_job_id").GetString()!,
            Parameters(parameters, "preview"),
            parameters.GetProperty("items").EnumerateArray()
                .Select(item => item.GetProperty("item_id").GetString()!).ToArray());
        string claimed = parameters.GetProperty("preview_sha256").GetString()!;
        return CryptographicOperations.FixedTimeEquals(Encoding.ASCII.GetBytes(recomputed), Encoding.ASCII.GetBytes(claimed));
    }

    private static Dictionary<string, object?> PreviewItem(Candidate item) => new()
    {
        ["item_id"] = item.Id, ["category"] = item.Category, ["size_bytes"] = item.Size,
        ["last_write_utc"] = new DateTime(item.LastWriteFileTime, DateTimeKind.Utc).ToString("O", CultureInfo.InvariantCulture)
    };

    private static Dictionary<string, object?> Skipped(string id, string category, long size, long write, string reason) => new()
    {
        ["item_id"] = id, ["category"] = category, ["size_bytes"] = size,
        ["last_write_utc"] = write > 0 ? new DateTime(write, DateTimeKind.Utc).ToString("O", CultureInfo.InvariantCulture) : "",
        ["status"] = "skipped", ["reason"] = reason
    };

    private static List<Root> BuildRoots(string volume, string[] categories)
    {
        string windows = Environment.GetFolderPath(Environment.SpecialFolder.Windows);
        if (string.IsNullOrWhiteSpace(windows)) throw new InvalidOperationException("disk_cleanup_windows_root_unavailable");
        var candidates = new List<(string Category, string Path)>();
        if (categories.Contains("windows_temp", StringComparer.Ordinal)) candidates.Add(("windows_temp", Path.Combine(windows, "Temp")));
        if (categories.Contains("user_temp", StringComparer.Ordinal))
        {
            try
            {
                using RegistryKey? profiles = Registry.LocalMachine.OpenSubKey(@"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList", false);
                if (profiles is not null)
                    foreach (string sid in profiles.GetSubKeyNames())
                    {
                        using RegistryKey? profile = profiles.OpenSubKey(sid, false);
                        string? raw = profile?.GetValue("ProfileImagePath") as string;
                        if (string.IsNullOrWhiteSpace(raw)) continue;
                        string path = Environment.ExpandEnvironmentVariables(raw);
                        string name = Path.GetFileName(path.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar));
                        if (name.Equals("Default", StringComparison.OrdinalIgnoreCase)
                            || name.Equals("Public", StringComparison.OrdinalIgnoreCase)
                            || name.Equals("All Users", StringComparison.OrdinalIgnoreCase)) continue;
                        string usersRoot = Path.Combine(Path.GetPathRoot(path)!, "Users");
                        if (!IsWithin(path, usersRoot)) continue;
                        candidates.Add(("user_temp", Path.Combine(path, "AppData", "Local", "Temp")));
                    }
            }
            catch { }
        }
        if (categories.Contains("wer_reports", StringComparer.Ordinal))
        {
            string programData = Environment.GetFolderPath(Environment.SpecialFolder.CommonApplicationData);
            candidates.Add(("wer_reports", Path.Combine(programData, "Microsoft", "Windows", "WER", "ReportArchive")));
            candidates.Add(("wer_reports", Path.Combine(programData, "Microsoft", "Windows", "WER", "ReportQueue")));
        }
        if (categories.Contains("crash_dumps", StringComparer.Ordinal))
        {
            candidates.Add(("crash_dumps", Path.Combine(windows, "Minidump")));
            candidates.Add(("crash_dumps", Path.Combine(windows, "MEMORY.DMP")));
        }
        var result = new List<Root>();
        foreach ((string category, string path) in candidates.Distinct())
        {
            if (!string.Equals(Path.GetPathRoot(path), volume + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase)
                && !string.Equals(Path.GetPathRoot(path), volume + Path.AltDirectorySeparatorChar, StringComparison.OrdinalIgnoreCase)) continue;
            if (!Directory.Exists(path) && !File.Exists(path)) continue;
            if (!TryCanonicalRoot(path, out string canonical)) continue;
            if (category == "user_temp")
            {
                string usersRoot = Path.Combine(Path.GetPathRoot(path)!, "Users");
                if (!TryCanonicalRoot(usersRoot, out string canonicalUsers) || !IsWithin(canonical, canonicalUsers)) continue;
            }
            result.Add(new Root(category, Path.GetFullPath(path), canonical, volume));
        }
        return result;
    }

    private static DiscoveryResult Discover(string machineId, IReadOnlyList<Root> roots, int ageDays, long maxBytes, CancellationToken ct)
    {
        DateTime threshold = DateTime.UtcNow.AddDays(-ageDays);
        var rows = new List<Candidate>();
        var skipped = new Dictionary<string, int>(StringComparer.Ordinal);
        var budget = new ScanBudget();
        foreach (Root root in roots)
        {
            ct.ThrowIfCancellationRequested();
            if (File.Exists(root.Path)) AddCandidate(root.Path, root, machineId, threshold, rows, skipped);
            else if (Directory.Exists(root.Path)) Walk(root.Path, root, machineId, threshold, rows, skipped, budget, ct, 0);
            if (rows.Count >= MaxItems * 2 || budget.Limited)
            {
                budget.Limited = true;
                AddSkip(skipped, root.Category, "scan_limit_reached");
                break;
            }
        }
        var selected = new List<Candidate>();
        long total = 0;
        foreach (Candidate candidate in rows.OrderBy(x => x.LastWriteFileTime).ThenBy(x => x.Id, StringComparer.Ordinal))
        {
            if (selected.Count >= MaxItems || candidate.Size > maxBytes - total)
            {
                AddSkip(skipped, candidate.Category, "limit_reached");
                continue;
            }
            selected.Add(candidate);
            total += candidate.Size;
        }
        return new DiscoveryResult(selected, skipped, budget.Limited);
    }

    private static void Walk(string directory, Root root, string machineId, DateTime threshold,
        List<Candidate> rows, Dictionary<string, int> skipped, ScanBudget budget, CancellationToken ct, int depth)
    {
        if (depth > 24)
        { AddSkip(skipped, root.Category, "limit_reached"); budget.Limited = true; return; }
        if (rows.Count >= MaxItems * 2) { budget.Limited = true; return; }
        if (!TryCanonicalRoot(directory, out string canonical) || !IsWithin(canonical, root.Canonical))
        { AddSkip(skipped, root.Category, "reparse_point"); return; }
        try
        {
            foreach (string entry in Directory.EnumerateFileSystemEntries(directory))
            {
                ct.ThrowIfCancellationRequested();
                budget.Visited++;
                if (budget.Visited > 10000)
                {
                    budget.Limited = true;
                    AddSkip(skipped, root.Category, "scan_limit_reached");
                    return;
                }
                if (Directory.Exists(entry))
                {
                    if (IsReparsePoint(entry)) { AddSkip(skipped, root.Category, "reparse_point"); continue; }
                    Walk(entry, root, machineId, threshold, rows, skipped, budget, ct, depth + 1);
                }
                else AddCandidate(entry, root, machineId, threshold, rows, skipped);
                if (rows.Count >= MaxItems * 2 || budget.Limited) return;
            }
        }
        catch (OperationCanceledException) { throw; }
        catch (UnauthorizedAccessException) { AddSkip(skipped, root.Category, "access_denied"); }
        catch { AddSkip(skipped, root.Category, "not_found"); }
    }

    internal static void AddCandidate(string path, Root root, string machineId, DateTime threshold,
        List<Candidate> rows, Dictionary<string, int>? skipped = null)
    {
        try
        {
            using SafeFileHandle handle = Open(path, ReadAttributes, ShareRead | ShareWrite);
            if (handle.IsInvalid || !GetInfo(handle, out ByHandleFileInformation info))
            { AddSkip(skipped, root.Category, "not_found"); return; }
            if ((info.FileAttributes & (uint)FileAttributes.ReparsePoint) != 0)
            { AddSkip(skipped, root.Category, "reparse_point"); return; }
            if ((info.FileAttributes & (uint)FileAttributes.Directory) != 0) return;
            if (!TryGetFinalPath(handle, out string finalPath) || !IsWithin(finalPath, root.Canonical))
            { AddSkip(skipped, root.Category, "outside_scope"); return; }
            long size = ((long)info.FileSizeHigh << 32) | info.FileSizeLow;
            long write = ToFileTime(info.LastWriteTime);
            if (size < 0 || write <= 0) { AddSkip(skipped, root.Category, "changed"); return; }
            if (new DateTime(write, DateTimeKind.Utc) > threshold)
            { AddSkip(skipped, root.Category, "not_old_enough"); return; }
            string id = ItemId(machineId, root.Category, info, size, write);
            if (rows.All(item => item.Id != id)) rows.Add(new Candidate(id, root.Category, path, root.Canonical, size, write));
        }
        catch (UnauthorizedAccessException) { AddSkip(skipped, root.Category, "access_denied"); }
        catch { AddSkip(skipped, root.Category, "changed"); }
    }

    private static void AddSkip(Dictionary<string, int>? skipped, string category, string reason)
    {
        if (skipped is null) return;
        string key = category + ":" + reason;
        skipped[key] = skipped.GetValueOrDefault(key) + 1;
    }

    internal static Dictionary<string, object?> TryDelete(Candidate candidate, string volume, string machineId, DateTime threshold)
    {
        try
        {
            using SafeFileHandle handle = Open(candidate.Path, DeleteAccess | ReadAttributes, ShareRead | ShareWrite);
            if (handle.IsInvalid) return Skipped(candidate.Id, candidate.Category, candidate.Size, candidate.LastWriteFileTime,
                Marshal.GetLastWin32Error() is 5 or 32 ? "in_use" : "not_found");
            if (!GetInfo(handle, out ByHandleFileInformation info))
                return Skipped(candidate.Id, candidate.Category, candidate.Size, candidate.LastWriteFileTime, "not_found");
            if ((info.FileAttributes & (uint)FileAttributes.ReparsePoint) != 0)
                return Skipped(candidate.Id, candidate.Category, candidate.Size, candidate.LastWriteFileTime, "reparse_point");
            if ((info.FileAttributes & (uint)FileAttributes.Directory) != 0
                || !TryGetFinalPath(handle, out string finalPath) || !IsWithin(finalPath, candidate.Root))
                return Skipped(candidate.Id, candidate.Category, candidate.Size, candidate.LastWriteFileTime, "outside_scope");
            long size = ((long)info.FileSizeHigh << 32) | info.FileSizeLow;
            long write = ToFileTime(info.LastWriteTime);
            if (ItemId(machineId, candidate.Category, info, size, write) != candidate.Id)
                return Skipped(candidate.Id, candidate.Category, candidate.Size, candidate.LastWriteFileTime, "changed");
            if (new DateTime(write, DateTimeKind.Utc) > threshold)
                return Skipped(candidate.Id, candidate.Category, size, write, "not_old_enough");
            Disposition disposition = new() { DeleteFile = 1 };
            if (!SetFileInformationByHandle(handle, FileDispositionInfo, ref disposition, (uint)Marshal.SizeOf<Disposition>()))
                return Skipped(candidate.Id, candidate.Category, size, write,
                    Marshal.GetLastWin32Error() == 5 ? "access_denied" : "in_use");
            _ = volume;
            return new Dictionary<string, object?> { ["item_id"] = candidate.Id, ["category"] = candidate.Category,
                ["size_bytes"] = size, ["last_write_utc"] = new DateTime(write, DateTimeKind.Utc).ToString("O", CultureInfo.InvariantCulture),
                ["status"] = "removed", ["reason"] = "" };
        }
        catch (UnauthorizedAccessException)
        { return Skipped(candidate.Id, candidate.Category, candidate.Size, candidate.LastWriteFileTime, "access_denied"); }
        catch
        { return Skipped(candidate.Id, candidate.Category, candidate.Size, candidate.LastWriteFileTime, "changed"); }
    }

    private static string ItemId(string machineId, string category, ByHandleFileInformation info, long size, long write)
    {
        string material = string.Join('|', machineId, category, info.VolumeSerialNumber.ToString("X8", CultureInfo.InvariantCulture),
            info.FileIndexHigh.ToString("X8", CultureInfo.InvariantCulture), info.FileIndexLow.ToString("X8", CultureInfo.InvariantCulture),
            size.ToString(CultureInfo.InvariantCulture), write.ToString(CultureInfo.InvariantCulture));
        return Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(material))).ToLowerInvariant();
    }

    internal static bool TryCanonicalRoot(string path, out string canonical)
    {
        canonical = "";
        try
        {
            using SafeFileHandle handle = Open(path, ReadAttributes, ShareRead | ShareWrite, BackupSemantics);
            if (handle.IsInvalid || !GetInfo(handle, out ByHandleFileInformation info)
                || (info.FileAttributes & (uint)FileAttributes.ReparsePoint) != 0
                || !TryGetFinalPath(handle, out canonical)) return false;
            return true;
        }
        catch { return false; }
    }

    internal static bool IsReparsePoint(string path)
    {
        try
        {
            using SafeFileHandle handle = Open(path, ReadAttributes, ShareRead | ShareWrite, BackupSemantics);
            return handle.IsInvalid || !GetInfo(handle, out ByHandleFileInformation info)
                || (info.FileAttributes & (uint)FileAttributes.ReparsePoint) != 0;
        }
        catch { return true; }
    }

    internal static bool IsWithin(string path, string root)
    {
        string normalizedPath = path.TrimEnd('\\') + "\\";
        string normalizedRoot = root.TrimEnd('\\') + "\\";
        return normalizedPath.StartsWith(normalizedRoot, StringComparison.OrdinalIgnoreCase);
    }

    private static bool TryGetFinalPath(SafeFileHandle handle, out string path)
    {
        var buffer = new StringBuilder(32768);
        uint length = GetFinalPathNameByHandle(handle, buffer, (uint)buffer.Capacity, 0);
        path = length > 0 && length < buffer.Capacity ? buffer.ToString() : "";
        return path.Length > 0;
    }

    private static long ReadFreeBytes(string volume)
    {
        try
        {
            var drive = new DriveInfo(volume + Path.DirectorySeparatorChar);
            if (!drive.IsReady || drive.DriveType != DriveType.Fixed)
                throw new InvalidOperationException("disk_cleanup_volume_unavailable");
            return drive.AvailableFreeSpace;
        }
        catch (InvalidOperationException) { throw; }
        catch { throw new InvalidOperationException("disk_cleanup_volume_unavailable"); }
    }

    private static long ToFileTime(System.Runtime.InteropServices.ComTypes.FILETIME time) =>
        ((long)(uint)time.dwHighDateTime << 32) | (uint)time.dwLowDateTime;

    private static SafeFileHandle Open(string path, uint access, uint share, uint extraFlags = 0) =>
        CreateFile(path, access, share, IntPtr.Zero, OpenExisting, OpenReparsePoint | extraFlags, IntPtr.Zero);

    [StructLayout(LayoutKind.Sequential)] private struct ByHandleFileInformation
    {
        public uint FileAttributes;
        public System.Runtime.InteropServices.ComTypes.FILETIME CreationTime, LastAccessTime, LastWriteTime;
        public uint VolumeSerialNumber, FileSizeHigh, FileSizeLow, NumberOfLinks, FileIndexHigh, FileIndexLow;
    }
    [StructLayout(LayoutKind.Sequential)] private struct Disposition { public byte DeleteFile; }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern SafeFileHandle CreateFile(string name, uint access, uint share, IntPtr security,
        uint creation, uint flags, IntPtr template);
    [DllImport("kernel32.dll", SetLastError = true)] private static extern bool GetFileInformationByHandle(
        SafeFileHandle handle, out ByHandleFileInformation info);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)] private static extern uint GetFinalPathNameByHandle(
        SafeFileHandle handle, StringBuilder path, uint length, uint flags);
    [DllImport("kernel32.dll", SetLastError = true)] private static extern bool SetFileInformationByHandle(
        SafeFileHandle handle, uint infoClass, ref Disposition info, uint size);
    private static bool GetInfo(SafeFileHandle handle, out ByHandleFileInformation info) => GetFileInformationByHandle(handle, out info);
}
