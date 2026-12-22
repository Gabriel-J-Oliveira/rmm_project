using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;
using NightOwl.Agent.Shared;
using NightOwl.Agent.Windows.Models;

namespace NightOwl.Agent.Windows.Jobs;

/// <summary>Verifier and durable store for the separate publisher-policy trust domain.</summary>
internal static class SoftwarePublisherPolicyStore
{
    private const string Purpose = "nightowl.software-publisher-trust-policy";
    private static readonly byte[] Domain = Encoding.ASCII.GetBytes("NightOwl Software Publisher Trust Policy v1\0");
    private static readonly object Gate = new();
    private static readonly JsonSerializerOptions JsonOptions = new(JsonSerializerDefaults.Web)
    { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping };

    internal sealed record PolicyStatus(string State, string? EndpointUuid, long? Sequence, string? Sha256, DateTimeOffset? ExpiresAt,
        IReadOnlyList<PublisherEntry> Publishers);
    internal sealed record PublisherEntry(string CertificateSha256, IReadOnlyList<string> Operations);
    private sealed record StoredPolicy(bool Managed, string EndpointUuid, string MachineId, long Sequence, string Sha256,
        DateTimeOffset ExpiresAt, PublisherEntry[] Publishers, string SignedEnvelope);
    private sealed record PolicyWatermark(string EndpointUuid, string MachineId, long HighestSequence);

    internal static bool HasTrustedSigningKey => LoadTrustedKeys().Count > 0;
    internal static IEnumerable<string> SyncCapability(AgentConfig config) =>
        HasTrustedSigningKey && config.AllowedJobTypes.Contains("sync_software_publisher_policy", StringComparer.OrdinalIgnoreCase)
            ? new[] { "software_publisher_policy_sync:1" } : Array.Empty<string>();

    internal static object HeartbeatState(AgentConfig config)
    {
        PolicyStatus status = ReadStatus(config.JobsPath, config.MachineId);
        return new { state = status.State, endpoint_uuid = status.EndpointUuid, sequence = status.Sequence, policy_sha256 = status.Sha256,
            expires_at = status.ExpiresAt?.ToUniversalTime().ToString("O") };
    }

    internal static PolicyStatus ReadStatus(string stateDirectory, string machineId) =>
        ReadStatus(stateDirectory, machineId, LoadTrustedKeys());

    internal static PolicyStatus ReadStatus(string stateDirectory, string machineId, IReadOnlyDictionary<string, string> trustedKeys)
    {
        string path = PolicyPath(stateDirectory);
        string marker = ManagedPath(stateDirectory);
        string watermarkPath = WatermarkPath(stateDirectory);
        try
        {
            bool hasPolicy = ExistsStrict(path);
            bool hasMarker = ExistsStrict(marker);
            bool hasWatermark = ExistsStrict(watermarkPath);
            if (!hasPolicy)
                return hasMarker || hasWatermark
                    ? new("invalid", null, null, null, null, Array.Empty<PublisherEntry>())
                    : new("not_managed", null, null, null, null, Array.Empty<PublisherEntry>());
            StoredPolicy? stored = JsonSerializer.Deserialize<StoredPolicy>(File.ReadAllText(path), JsonOptions);
            PolicyWatermark? watermark = hasWatermark
                ? JsonSerializer.Deserialize<PolicyWatermark>(File.ReadAllText(watermarkPath), JsonOptions) : null;
            if (stored is null || !stored.Managed || !Guid.TryParse(stored.EndpointUuid, out _)
                || !string.Equals(stored.MachineId, machineId, StringComparison.OrdinalIgnoreCase)
                || stored.Sequence < 1 || !Regex.IsMatch(stored.Sha256 ?? "", "^[0-9a-f]{64}$")
                || stored.Publishers is null || string.IsNullOrWhiteSpace(stored.SignedEnvelope)
                || !hasMarker || watermark is null || watermark.HighestSequence != stored.Sequence
                || !string.Equals(watermark.EndpointUuid, stored.EndpointUuid, StringComparison.OrdinalIgnoreCase)
                || !string.Equals(watermark.MachineId, stored.MachineId, StringComparison.OrdinalIgnoreCase)
                || !VerifyStoredEnvelope(stored, trustedKeys))
                return new("invalid", null, null, null, null, Array.Empty<PublisherEntry>());
            return stored.ExpiresAt <= DateTimeOffset.UtcNow
                ? new("expired", stored.EndpointUuid, stored.Sequence, stored.Sha256, stored.ExpiresAt, Array.Empty<PublisherEntry>())
                : new("current", stored.EndpointUuid, stored.Sequence, stored.Sha256, stored.ExpiresAt, stored.Publishers);
        }
        catch (FileNotFoundException)
        {
            return ExistsStrict(marker) ? new("invalid", null, null, null, null, Array.Empty<PublisherEntry>())
                : new("not_managed", null, null, null, null, Array.Empty<PublisherEntry>());
        }
        catch (Exception)
        {
            // An unreadable/corrupt state is never interpreted as legacy mode.
            return new("invalid", null, null, null, null, Array.Empty<PublisherEntry>());
        }
    }

    internal static IReadOnlyList<string> EffectivePins(AgentConfig config, string packageType, string operation)
        => EffectivePins(config, packageType, operation, LoadTrustedKeys());

    internal static IReadOnlyList<string> EffectivePins(AgentConfig config, string packageType, string operation,
        IReadOnlyDictionary<string, string> trustedKeys)
    {
        PolicyStatus status = ReadStatus(config.JobsPath, config.MachineId, trustedKeys);
        if (status.State == "not_managed") return config.SoftwareMsiTrustedPublisherSha256 ?? new List<string>();
        if (status.State != "current") return Array.Empty<string>();
        string operationKey = packageType + ":" + operation;
        return status.Publishers.Where(item => item.Operations.Contains(operationKey, StringComparer.Ordinal))
            .Select(item => item.CertificateSha256).ToArray();
    }
    internal static bool IsUsableFor(AgentConfig config, string packageType, string operation) =>
        EffectivePins(config, packageType, operation).Any(pin => Regex.IsMatch(pin, "^[0-9a-fA-F]{64}$"));

    internal static bool Apply(AgentConfig config, AgentJobRequest job)
        => ApplyWithTrustedKeys(config, job, LoadTrustedKeys());

    internal static bool ApplyWithTrustedKeys(AgentConfig config, AgentJobRequest job,
        IReadOnlyDictionary<string, string> trustedKeys)
    {
        lock (Gate)
        {
            if (trustedKeys.Count == 0) throw new InvalidDataException("PUBLISHER_POLICY_TRUST_ROOT_UNAVAILABLE");
            if (job.Payload is null || job.Payload.Count != 5) throw new InvalidDataException("PUBLISHER_POLICY_ENVELOPE_INVALID");
            JsonElement root = JsonSerializer.SerializeToElement(job.Payload, JsonOptions);
            if (root.GetProperty("schema_version").GetInt32() != 1) throw new InvalidDataException("PUBLISHER_POLICY_SCHEMA_UNSUPPORTED");
            string revisionId = root.GetProperty("revision_id").GetString() ?? "";
            long sequence = root.GetProperty("sequence").GetInt64();
            string expectedHash = root.GetProperty("policy_sha256").GetString() ?? "";
            JsonElement envelope = root.GetProperty("envelope");
            if (job.Type != "sync_software_publisher_policy" || !Guid.TryParseExact(revisionId, "D", out _) || sequence < 1
                || !HasExactProperties(envelope, "key_id", "algorithm", "payload", "policy_sha256", "signature")
                || envelope.GetProperty("algorithm").GetString() != "rsa-pss-sha256"
                || envelope.GetProperty("policy_sha256").GetString() != expectedHash)
                throw new InvalidDataException("PUBLISHER_POLICY_ENVELOPE_INVALID");
            string keyId = envelope.GetProperty("key_id").GetString() ?? "";
            if (!Regex.IsMatch(keyId, "^[A-Za-z0-9._-]{1,100}$"))
                throw new InvalidDataException("PUBLISHER_POLICY_SIGNER_UNTRUSTED");
            if (!trustedKeys.TryGetValue(keyId, out string? publicKeyPem))
                throw new InvalidDataException("PUBLISHER_POLICY_SIGNER_UNTRUSTED");
            JsonElement payload = envelope.GetProperty("payload");
            if (!HasExactProperties(payload, "schema_version", "purpose", "sequence", "target", "issued_at", "expires_at", "publishers"))
                throw new InvalidDataException("PUBLISHER_POLICY_SCHEMA_UNSUPPORTED");
            byte[] canonical = Canonicalize(payload);
            string digest = Convert.ToHexString(SHA256.HashData(canonical)).ToLowerInvariant();
            if (!CryptographicOperations.FixedTimeEquals(Encoding.ASCII.GetBytes(digest), Encoding.ASCII.GetBytes(expectedHash)))
                throw new InvalidDataException("PUBLISHER_POLICY_HASH_INVALID");
            byte[] signature;
            try { signature = Convert.FromBase64String(envelope.GetProperty("signature").GetString() ?? ""); }
            catch (FormatException) { throw new InvalidDataException("PUBLISHER_POLICY_SIGNATURE_INVALID"); }
            using RSA rsa = RSA.Create();
            rsa.ImportFromPem(publicKeyPem);
            if (!rsa.VerifyData(Domain.Concat(canonical).ToArray(), signature, HashAlgorithmName.SHA256, RSASignaturePadding.Pss))
                throw new InvalidDataException("PUBLISHER_POLICY_SIGNATURE_INVALID");

            string endpointUuid = payload.GetProperty("target").GetProperty("endpoint_uuid").GetString() ?? "";
            JsonElement target = payload.GetProperty("target");
            if (!HasExactProperties(target, "endpoint_uuid", "machine_id")
                || !Guid.TryParseExact(endpointUuid, "D", out Guid targetGuid)
                || job.CorrelationId != $"publisher-policy:{targetGuid:D}:{sequence}"
                || payload.GetProperty("purpose").GetString() != Purpose || payload.GetProperty("schema_version").GetInt32() != 1
                || payload.GetProperty("sequence").GetInt64() != sequence
                || !string.Equals(payload.GetProperty("target").GetProperty("machine_id").GetString(), config.MachineId, StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("PUBLISHER_POLICY_IDENTITY_INVALID");
            DateTimeOffset issued = payload.GetProperty("issued_at").GetDateTimeOffset();
            DateTimeOffset expires = payload.GetProperty("expires_at").GetDateTimeOffset();
            if (issued > DateTimeOffset.UtcNow.AddMinutes(5) || expires <= DateTimeOffset.UtcNow
                || expires <= issued || expires - issued > TimeSpan.FromHours(24))
                throw new InvalidDataException("PUBLISHER_POLICY_EXPIRED_OR_INVALID");
            PublisherEntry[] entries = payload.GetProperty("publishers").EnumerateArray().Select(item =>
            {
                if (!HasExactProperties(item, "certificate_sha256", "operations"))
                    throw new InvalidDataException("PUBLISHER_POLICY_ENTRY_INVALID");
                string fingerprint = item.GetProperty("certificate_sha256").GetString() ?? "";
                string[] operations = item.GetProperty("operations").EnumerateArray().Select(op => op.GetString() ?? "").ToArray();
                if (!Regex.IsMatch(fingerprint, "^[0-9a-f]{64}$") || operations.Length == 0
                    || operations.Distinct(StringComparer.Ordinal).Count() != operations.Length
                    || operations.Any(op => !new[] { "msi:install", "msi:update", "msi:uninstall", "exe:install", "exe:update", "exe:uninstall" }.Contains(op, StringComparer.Ordinal)))
                    throw new InvalidDataException("PUBLISHER_POLICY_ENTRY_INVALID");
                return new PublisherEntry(fingerprint, operations);
            }).ToArray();
            if (entries.Select(item => item.CertificateSha256).Distinct(StringComparer.Ordinal).Count() != entries.Length || entries.Length > 256)
                throw new InvalidDataException("PUBLISHER_POLICY_ENTRY_INVALID");

            string dir = Path.GetFullPath(config.JobsPath);
            Directory.CreateDirectory(dir);
            string path = PolicyPath(dir);
            string marker = ManagedPath(dir);
            string watermarkPath = WatermarkPath(dir);
            bool policyExists = ExistsStrict(path);
            StoredPolicy? current = null;
            if (policyExists)
            {
                try { current = JsonSerializer.Deserialize<StoredPolicy>(File.ReadAllText(path), JsonOptions); }
                catch (JsonException) { /* A valid watermark can authorize repair by a newer signed revision. */ }
            }
            PolicyWatermark? watermark = ExistsStrict(watermarkPath)
                ? JsonSerializer.Deserialize<PolicyWatermark>(File.ReadAllText(watermarkPath), JsonOptions) : null;
            bool watermarkValid = watermark is not null && watermark.HighestSequence > 0
                && Guid.TryParse(watermark.EndpointUuid, out _)
                && string.Equals(watermark.MachineId, config.MachineId, StringComparison.OrdinalIgnoreCase)
                && string.Equals(watermark.EndpointUuid, endpointUuid, StringComparison.OrdinalIgnoreCase);
            if (current is not null && !VerifyStoredEnvelope(current, trustedKeys)) current = null;
            if ((watermark is not null && !watermarkValid)
                || (current is null && (policyExists || ExistsStrict(marker)) && !watermarkValid)
                || (current is not null && (sequence <= current.Sequence
                    || !string.Equals(current.MachineId, config.MachineId, StringComparison.OrdinalIgnoreCase)
                    || !string.Equals(current.EndpointUuid, endpointUuid, StringComparison.OrdinalIgnoreCase)))
                || (watermark is not null && sequence <= watermark.HighestSequence)
                || (watermark is null && (current is not null || policyExists || ExistsStrict(marker))))
                throw new InvalidDataException("PUBLISHER_POLICY_REPLAY_OR_DOWNGRADE");
            NightOwlFileStore.WriteAllTextDurable(watermarkPath,
                JsonSerializer.Serialize(new PolicyWatermark(endpointUuid, config.MachineId, sequence), JsonOptions));
            NightOwlFileStore.WriteAllTextDurable(marker, "managed\n");
            StoredPolicy next = new(true, endpointUuid, config.MachineId, sequence, digest, expires, entries,
                envelope.GetRawText());
            NightOwlFileStore.WriteAllTextDurable(path, JsonSerializer.Serialize(next, JsonOptions));
            return true;
        }
    }

    private static byte[] Canonicalize(JsonElement value)
    {
        using MemoryStream stream = new();
        using (Utf8JsonWriter writer = new(stream, new JsonWriterOptions { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping }))
            WriteCanonical(writer, value);
        return stream.ToArray();
    }

    private static bool HasExactProperties(JsonElement element, params string[] names) =>
        element.ValueKind == JsonValueKind.Object
        && element.EnumerateObject().Select(property => property.Name).OrderBy(name => name, StringComparer.Ordinal)
            .SequenceEqual(names.OrderBy(name => name, StringComparer.Ordinal), StringComparer.Ordinal);

    private static void WriteCanonical(Utf8JsonWriter writer, JsonElement value)
    {
        switch (value.ValueKind)
        {
            case JsonValueKind.Object:
                writer.WriteStartObject();
                foreach (JsonProperty property in value.EnumerateObject().OrderBy(item => item.Name, StringComparer.Ordinal))
                { writer.WritePropertyName(property.Name); WriteCanonical(writer, property.Value); }
                writer.WriteEndObject(); break;
            case JsonValueKind.Array: writer.WriteStartArray(); foreach (JsonElement item in value.EnumerateArray()) WriteCanonical(writer, item); writer.WriteEndArray(); break;
            case JsonValueKind.String: writer.WriteStringValue(value.GetString()); break;
            case JsonValueKind.Number: writer.WriteRawValue(value.GetRawText(), skipInputValidation: false); break;
            case JsonValueKind.True: writer.WriteBooleanValue(true); break;
            case JsonValueKind.False: writer.WriteBooleanValue(false); break;
            case JsonValueKind.Null: writer.WriteNullValue(); break;
            default: throw new InvalidDataException("PUBLISHER_POLICY_JSON_INVALID");
        }
    }

    private static Dictionary<string, string> LoadTrustedKeys()
    {
        Assembly assembly = typeof(SoftwarePublisherPolicyStore).Assembly;
        using Stream? stream = assembly.GetManifestResourceStream("NightOwl.SoftwarePublisherPolicy.TrustRoots.json");
        if (stream is null) return new(StringComparer.Ordinal);
        try
        {
            using JsonDocument document = JsonDocument.Parse(stream, new JsonDocumentOptions { MaxDepth = 8 });
            JsonElement keys = document.RootElement.GetProperty("keys");
            Dictionary<string, string> trusted = new(StringComparer.Ordinal);
            foreach (JsonProperty item in keys.EnumerateObject())
            {
                string publicKey = item.Value.GetString() ?? "";
                if (Regex.IsMatch(item.Name, "^[A-Za-z0-9._-]{1,100}$") && IsTrustedPublicKey(publicKey))
                    trusted.Add(item.Name, publicKey);
            }
            return trusted;
        }
        catch { return new(StringComparer.Ordinal); }
    }
    private static bool IsTrustedPublicKey(string publicKey)
    {
        if (!publicKey.StartsWith("-----BEGIN PUBLIC KEY-----", StringComparison.Ordinal)
            || publicKey.Contains("PRIVATE KEY", StringComparison.Ordinal)) return false;
        try
        {
            using RSA key = RSA.Create();
            key.ImportFromPem(publicKey);
            return key.KeySize >= 2048;
        }
        catch { return false; }
    }
    private static string PolicyPath(string dir) => Path.Combine(dir, "software-publisher-policy.json");
    private static string ManagedPath(string dir) => Path.Combine(dir, "software-publisher-policy-managed");
    private static string WatermarkPath(string dir) => Path.Combine(dir, "software-publisher-policy-watermark.json");

    private static bool VerifyStoredEnvelope(StoredPolicy stored, IReadOnlyDictionary<string, string> trustedKeys)
    {
        try
        {
            using JsonDocument document = JsonDocument.Parse(stored.SignedEnvelope, new JsonDocumentOptions { MaxDepth = 16 });
            JsonElement envelope = document.RootElement;
            JsonElement payload = envelope.GetProperty("payload");
            string keyId = envelope.GetProperty("key_id").GetString() ?? "";
            if (envelope.GetProperty("algorithm").GetString() != "rsa-pss-sha256"
                || !trustedKeys.TryGetValue(keyId, out string? publicKey)) return false;
            byte[] canonical = Canonicalize(payload);
            string hash = Convert.ToHexString(SHA256.HashData(canonical)).ToLowerInvariant();
            if (!string.Equals(hash, stored.Sha256, StringComparison.Ordinal)
                || !string.Equals(envelope.GetProperty("policy_sha256").GetString(), hash, StringComparison.Ordinal)) return false;
            byte[] signature = Convert.FromBase64String(envelope.GetProperty("signature").GetString() ?? "");
            using RSA rsa = RSA.Create();
            rsa.ImportFromPem(publicKey);
            if (!rsa.VerifyData(Domain.Concat(canonical).ToArray(), signature, HashAlgorithmName.SHA256, RSASignaturePadding.Pss)) return false;
            JsonElement target = payload.GetProperty("target");
            if (payload.GetProperty("purpose").GetString() != Purpose
                || !string.Equals(target.GetProperty("endpoint_uuid").GetString(), stored.EndpointUuid, StringComparison.OrdinalIgnoreCase)
                || !string.Equals(target.GetProperty("machine_id").GetString(), stored.MachineId, StringComparison.OrdinalIgnoreCase)
                || payload.GetProperty("sequence").GetInt64() != stored.Sequence
                || payload.GetProperty("expires_at").GetDateTimeOffset() != stored.ExpiresAt) return false;
            PublisherEntry[] signedEntries = payload.GetProperty("publishers").EnumerateArray().Select(item =>
                new PublisherEntry(item.GetProperty("certificate_sha256").GetString() ?? "",
                    item.GetProperty("operations").EnumerateArray().Select(value => value.GetString() ?? "").ToArray())).ToArray();
            return JsonSerializer.Serialize(signedEntries, JsonOptions) == JsonSerializer.Serialize(stored.Publishers, JsonOptions);
        }
        catch { return false; }
    }
    private static bool ExistsStrict(string path)
    {
        try { _ = File.GetAttributes(path); return true; }
        catch (FileNotFoundException) { return false; }
        catch (DirectoryNotFoundException) { return false; }
    }
}
