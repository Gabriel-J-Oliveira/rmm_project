using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using NightOwl.Agent.Windows.Models;

namespace NightOwl.Agent.Windows.Jobs;

public sealed record ApprovedScriptExecution(object Output, string Stdout, string Stderr);
internal sealed class ScriptExecutionFailure(string code, int exitCode) : Exception(code)
{
    internal int ExitCode { get; } = exitCode;
}

/// <summary>Only reviewed resources compiled into the signed agent can execute.</summary>
public static class ApprovedScripts
{
    public const string Id = "environment_diagnostic";
    public const int Version = 1;
    public const string Sha256 = "8791bd2ddb422912abfa6c8909062b7c386fc5645bd7fc801992c4f816293521";
    public const string Runtime = "windows_powershell_5_1";
    public const int MaxOutputBytes = 4096;

    private sealed record Definition(string Id, int Version, string Sha256, string Resource,
        string[] Parameters, int MaxOutputBytes, int TimeoutSeconds, bool Mutating = false);

    private static readonly Definition[] Definitions =
    [
        new(Id, Version, Sha256, "environment_diagnostic_v1.ps1", [], 4096, 120),
        new("connectivity_dns", 1, "1b7a6d2653d88ea2df2d76c0e1f4e87bd0e5c30c7ed48d84570a8bfe2b10d757",
            "connectivity_dns_v1.ps1", ["hostname"], 8192, 60),
        new("domain_secure_channel", 1, "d2e5b9e96e15a17a5046694afe5381ac0b60da7b61df32549ebc33b36024d75f",
            "domain_secure_channel_v1.ps1", [], 4096, 60),
        new("printer_spooler", 1, "15a7f939bbe761ce21108cb986966767c67c4080fa6460657f30580b15dd270d",
            "printer_spooler_v1.ps1", [], 4096, 60),
        new("storage_diagnostic", 1, "b10f0a5569e88e91b9f19c74ff8c7196443d529678f0043c0c73ca48c09a2e6c",
            "storage_diagnostic_v1.ps1", [], 16384, 60),
    ];

    public static string Capability => CapabilityFor(Definitions[0]);
    private static string CapabilityFor(Definition item) => $"approved_script:{item.Id}:{item.Version}:{item.Sha256}";
    private static bool Enabled(AgentConfig config, Definition item) => config.ApprovedScriptsEnabled &&
        config.AllowedScriptVersions?.Contains($"{item.Id}:{item.Version}", StringComparer.Ordinal) == true;
    public static bool Enabled(AgentConfig config) => Enabled(config, Definitions[0]);
    public static IEnumerable<string> Capabilities(AgentConfig config) => Definitions
        .Where(item => Enabled(config, item)).Select(CapabilityFor);

    internal static bool IsMutating(JsonElement reference)
    {
        if (reference.ValueKind != JsonValueKind.Object || !reference.TryGetProperty("script_id", out JsonElement id) ||
            !reference.TryGetProperty("script_version", out JsonElement version) || !version.TryGetInt32(out int v)) return true;
        Definition? definition = Definitions.SingleOrDefault(x => x.Id == id.GetString() && x.Version == v);
        return definition is null || definition.Mutating;
    }

    private static Definition Find(string id, int version) => Definitions.SingleOrDefault(x => x.Id == id && x.Version == version)
        ?? throw new InvalidOperationException("invalid_script_reference");

    internal static int TimeoutSeconds(AgentJobRequest job)
    {
        JsonElement reference = JsonSerializer.SerializeToElement(job.Payload["parameters"]);
        return Find(reference.GetProperty("script_id").GetString()!,
            reference.GetProperty("script_version").GetInt32()).TimeoutSeconds;
    }

    public static void Validate(AgentConfig config, JsonElement value)
    {
        if (value.ValueKind != JsonValueKind.Object || value.EnumerateObject().Count() != 4 ||
            !value.TryGetProperty("script_id", out var id) || id.ValueKind != JsonValueKind.String ||
            !value.TryGetProperty("script_version", out var version) || version.ValueKind != JsonValueKind.Number || !version.TryGetInt32(out int v) ||
            !value.TryGetProperty("sha256", out var hash) || hash.ValueKind != JsonValueKind.String ||
            !value.TryGetProperty("parameters", out var parameters) || parameters.ValueKind != JsonValueKind.Object)
            throw new InvalidOperationException("invalid_script_reference");
        var definition = Find(id.GetString()!, v);
        if (!Enabled(config, definition)) throw new InvalidOperationException("approved_scripts_disabled");
        if (hash.GetString() != definition.Sha256) throw new InvalidOperationException("script_integrity_mismatch");
        string[] supplied = parameters.EnumerateObject().Select(x => x.Name).Order(StringComparer.Ordinal).ToArray();
        if (!supplied.SequenceEqual(definition.Parameters.Order(StringComparer.Ordinal)))
            throw new InvalidOperationException("invalid_script_parameters");
        if (definition.Id == "connectivity_dns")
        {
            JsonElement hostname = parameters.GetProperty("hostname");
            if (hostname.ValueKind != JsonValueKind.String || hostname.GetString()!.Length > 253 ||
                !Regex.IsMatch(hostname.GetString()!, @"\A(?=.{1,253}\z)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(?:\.(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?))*\z", RegexOptions.CultureInvariant))
                throw new InvalidOperationException("invalid_script_parameters");
        }
        _ = Content(definition);
    }

    internal static string Content() => Content(Definitions[0]);
    private static string Content(Definition definition)
    {
        string name = "NightOwl.ApprovedScripts." + definition.Resource;
        using Stream stream = typeof(ApprovedScripts).Assembly.GetManifestResourceStream(name)
            ?? throw new InvalidOperationException("script_content_unavailable");
        using MemoryStream bytes = new();
        stream.CopyTo(bytes);
        byte[] content = bytes.ToArray();
        if (Convert.ToHexString(SHA256.HashData(content)).ToLowerInvariant() != definition.Sha256)
            throw new InvalidOperationException("script_integrity_mismatch");
        return Encoding.UTF8.GetString(content);
    }

    public static async Task<ApprovedScriptExecution> ExecuteAsync(AgentConfig config, AgentJobRequest job, CancellationToken ct)
    {
        OperationalActions.Validate(config, job);
        try
        {
            JsonElement reference = JsonSerializer.SerializeToElement(job.Payload["parameters"]);
            Definition definition = Find(reference.GetProperty("script_id").GetString()!, reference.GetProperty("script_version").GetInt32());
            if (job.TimeoutSeconds is < 5 || job.TimeoutSeconds > definition.TimeoutSeconds)
                throw new InvalidOperationException("invalid_script_timeout");
            string encoded = Convert.ToBase64String(Encoding.UTF8.GetBytes(reference.GetProperty("parameters").GetRawText()));
            string prelude = "$scriptParameters = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('" + encoded + "')) | ConvertFrom-Json -ErrorAction Stop\n";
            string runtime = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System),
                "WindowsPowerShell", "v1.0", "powershell.exe");
            using CancellationTokenSource timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
            timeout.CancelAfter(TimeSpan.FromSeconds(Math.Min(definition.TimeoutSeconds, job.TimeoutSeconds)));
            var capture = await OwnedProcess.CaptureAsync(runtime,
                new[] { "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "-" },
                prelude + Content(definition) + "\n", definition.MaxOutputBytes, timeout.Token);
            return Confirm(capture, definition);
        }
        catch (OperationCanceledException) { throw; }
        catch (ScriptExecutionFailure) { throw; }
        catch (Exception) { throw new InvalidOperationException("script_execution_failed"); }
    }

    internal static ApprovedScriptExecution Confirm(OwnedProcess.Capture capture) => Confirm(capture, Definitions[0]);
    private static ApprovedScriptExecution Confirm(OwnedProcess.Capture capture, Definition definition)
    {
        if (capture.OutputLimitReached) throw new ScriptExecutionFailure("SCRIPT_OUTPUT_LIMIT", capture.ExitCode);
        if (capture.ExitCode != 0 || !string.IsNullOrWhiteSpace(capture.Stderr))
            throw new ScriptExecutionFailure("SCRIPT_PROCESS_FAILED", capture.ExitCode);
        try
        {
            using JsonDocument document = JsonDocument.Parse(capture.Stdout);
            JsonElement diagnostic = document.RootElement;
            ValidateDiagnostic(definition.Id, diagnostic);
            object safe = JsonSerializer.Deserialize<object>(diagnostic.GetRawText())!;
            return new(new { schema_version = 1, action_id = "run_approved_script", action_version = 1,
                success = true, script_id = definition.Id, script_version = definition.Version,
                sha256 = definition.Sha256, runtime = Runtime, diagnostic = safe },
                diagnostic.GetRawText(), "");
        }
        catch (ScriptExecutionFailure) { throw; }
        catch (Exception) { throw new ScriptExecutionFailure("SCRIPT_OUTPUT_INVALID", capture.ExitCode); }
    }

    private static void ValidateDiagnostic(string id, JsonElement value)
    {
        if (value.ValueKind != JsonValueKind.Object) throw new ScriptExecutionFailure("SCRIPT_OUTPUT_INVALID", 0);
        string[] fields = value.EnumerateObject().Select(x => x.Name).Order(StringComparer.Ordinal).ToArray();
        string[] expected = id switch
        {
            "environment_diagnostic" => ["powershell_version", "utc"],
            "connectivity_dns" => ["addresses", "hostname", "resolution"],
            "domain_secure_channel" => ["computer_name", "domain", "secure_channel"],
            "printer_spooler" => ["queue_count", "spooler_state", "startup_type"],
            "storage_diagnostic" => ["volumes"],
            _ => []
        };
        if (!fields.SequenceEqual(expected)) throw new ScriptExecutionFailure("SCRIPT_OUTPUT_INVALID", 0);
        if (id == "environment_diagnostic")
        {
            string utc = value.GetProperty("utc").GetString() ?? "";
            string ps = value.GetProperty("powershell_version").GetString() ?? "";
            if (!Regex.IsMatch(utc, @"\A\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{7}Z\z") ||
                !DateTimeOffset.TryParse(utc, System.Globalization.CultureInfo.InvariantCulture, System.Globalization.DateTimeStyles.None, out _) ||
                !Regex.IsMatch(ps, @"\A5\.1(?:\.\d{1,10}){0,2}\z")) throw new ScriptExecutionFailure("SCRIPT_OUTPUT_INVALID", 0);
        }
        else if (id == "connectivity_dns")
        {
            if (value.GetProperty("hostname").ValueKind != JsonValueKind.String ||
                value.GetProperty("resolution").GetString() is not ("resolved" or "not_resolved") ||
                value.GetProperty("addresses").ValueKind != JsonValueKind.Array || value.GetProperty("addresses").GetArrayLength() > 8 ||
                value.GetProperty("addresses").EnumerateArray().Any(x => x.ValueKind != JsonValueKind.String ||
                    !IPAddress.TryParse(x.GetString(), out _))) throw new ScriptExecutionFailure("SCRIPT_OUTPUT_INVALID", 0);
        }
        else if (id == "domain_secure_channel")
        {
            if (value.GetProperty("computer_name").ValueKind != JsonValueKind.String || value.GetProperty("computer_name").GetString()!.Length > 128 ||
                value.GetProperty("domain").ValueKind != JsonValueKind.String || value.GetProperty("domain").GetString()!.Length > 255 ||
                value.GetProperty("secure_channel").GetString() is not ("secure" or "not_secure" or "unknown"))
                throw new ScriptExecutionFailure("SCRIPT_OUTPUT_INVALID", 0);
        }
        else if (id == "printer_spooler")
        {
            JsonElement count = value.GetProperty("queue_count");
            if (value.GetProperty("spooler_state").GetString() is not ("Running" or "Stopped" or "Other" or "Unknown") ||
                value.GetProperty("startup_type").GetString() is not ("Automatic" or "Manual" or "Disabled" or "Other" or "Unknown") ||
                !count.TryGetInt32(out int n) || n is < 0 or > 10000) throw new ScriptExecutionFailure("SCRIPT_OUTPUT_INVALID", 0);
        }
        else if (id == "storage_diagnostic")
        {
            JsonElement volumes = value.GetProperty("volumes");
            if (volumes.ValueKind != JsonValueKind.Array || volumes.GetArrayLength() > 32) throw new ScriptExecutionFailure("SCRIPT_OUTPUT_INVALID", 0);
            foreach (JsonElement volume in volumes.EnumerateArray())
                if (volume.ValueKind != JsonValueKind.Object || volume.EnumerateObject().Count() != 4 ||
                    !Regex.IsMatch(volume.GetProperty("drive").GetString() ?? "", @"\A[A-Z]:\z") ||
                    volume.GetProperty("filesystem").ValueKind != JsonValueKind.String || volume.GetProperty("filesystem").GetString()!.Length > 32 ||
                    !volume.GetProperty("free_bytes").TryGetInt64(out long free) || free < 0 ||
                    !volume.GetProperty("total_bytes").TryGetInt64(out long total) || total < free)
                    throw new ScriptExecutionFailure("SCRIPT_OUTPUT_INVALID", 0);
        }
    }
}
