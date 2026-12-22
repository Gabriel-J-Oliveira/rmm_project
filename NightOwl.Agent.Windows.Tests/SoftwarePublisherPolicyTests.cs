using System.Security.Cryptography;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using NightOwl.Agent.Windows.Jobs;
using NightOwl.Agent.Windows.Models;

internal static class SoftwarePublisherPolicyTests
{
    private const string Domain = "NightOwl Software Publisher Trust Policy v1\0";

    internal static Task RunAsync()
    {
        string root = Path.Combine(Path.GetTempPath(), "nightowl-publisher-policy-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(root);
        try
        {
            using RSA key = RSA.Create(2048);
            PolicyTestKey.Current = key;
            string publicPem = key.ExportSubjectPublicKeyInfoPem();
            const string keyId = "publisher-policy-test-root";
            string machineId = Guid.NewGuid().ToString("D");
            string endpointUuid = Guid.NewGuid().ToString("D");
            AgentConfig config = new() { MachineId = machineId, JobsPath = root,
                SoftwareMsiTrustedPublisherSha256 = new() { new string('f', 64) },
                AllowedJobTypes = new() { "sync_software_publisher_policy" } };
            Check(SoftwarePublisherPolicyStore.HasTrustedSigningKey,
                "The dedicated publisher-policy public root was not embedded in the agent.");
            using (Stream trustRoots = typeof(SoftwarePublisherPolicyStore).Assembly.GetManifestResourceStream(
                "NightOwl.SoftwarePublisherPolicy.TrustRoots.json") ?? throw new InvalidOperationException("Publisher trust roots resource missing."))
            using (JsonDocument trustDocument = JsonDocument.Parse(trustRoots))
            {
                JsonElement embeddedEntry = trustDocument.RootElement.GetProperty("keys").GetProperty("nightowl-publisher-policy-20261222-01");
                string embeddedPem = embeddedEntry.GetString() ?? "";
                Check(embeddedPem.StartsWith("-----BEGIN PUBLIC KEY-----", StringComparison.Ordinal)
                    && !embeddedPem.Contains("PRIVATE KEY", StringComparison.Ordinal),
                    "The release resource must contain only the dedicated public trust anchor.");
                using RSA embedded = RSA.Create();
                embedded.ImportFromPem(embeddedPem);
                string spkiSha256 = Convert.ToHexString(SHA256.HashData(embedded.ExportSubjectPublicKeyInfo())).ToLowerInvariant();
                Check(spkiSha256 == "8b8e01a4c2a899e54f54a76c0bbc08e158f7929dbdd6e2e609e7f305333cbecc",
                    "The embedded policy root does not match the approved key fingerprint.");
            }
            Check(SoftwarePublisherPolicyStore.SyncCapability(config).SequenceEqual(new[] { "software_publisher_policy_sync:1" }),
                "An allowed compatible agent did not advertise synchronization with the embedded policy root.");
            Check(SoftwarePublisherPolicyStore.ReadStatus(root, machineId).State == "not_managed",
                "An untouched agent must remain in legacy mode.");
            Check(SoftwarePublisherPolicyStore.EffectivePins(config, "msi", "install", new Dictionary<string, string>()).SequenceEqual(config.SoftwareMsiTrustedPublisherSha256),
                "Legacy local pins changed before central management.");
            try
            {
                SoftwarePublisherPolicyStore.ApplyWithTrustedKeys(config, Job("1", "", endpointUuid, machineId),
                    new Dictionary<string, string>());
                throw new InvalidOperationException("Policy application accepted an empty trust root set.");
            }
            catch (InvalidDataException error) when (error.Message == "PUBLISHER_POLICY_TRUST_ROOT_UNAVAILABLE") { }

            Dictionary<string, string> roots = new(StringComparer.Ordinal) { [keyId] = publicPem };
            ExpectReject(() => SoftwarePublisherPolicyStore.ApplyWithTrustedKeys(config,
                Job("1", keyId, endpointUuid, machineId, corruptSignature: true), roots),
                "PUBLISHER_POLICY_SIGNATURE_INVALID");
            ExpectReject(() => SoftwarePublisherPolicyStore.ApplyWithTrustedKeys(config,
                Job("1", keyId, endpointUuid, machineId, lifetimeHours: -1), roots),
                "PUBLISHER_POLICY_EXPIRED_OR_INVALID");
            Check(SoftwarePublisherPolicyStore.ReadStatus(root, machineId, roots).State == "not_managed",
                "Invalid or expired policy must not mark an endpoint as centrally managed.");
            AgentJobRequest first = Job("1", keyId, endpointUuid, machineId);
            SoftwarePublisherPolicyStore.ApplyWithTrustedKeys(config, first, roots);
            var state = SoftwarePublisherPolicyStore.ReadStatus(root, machineId, roots);
            Check(state.State == "current" && state.Sequence == 1 && state.EndpointUuid == endpointUuid,
                "Valid identity-bound signed policy was not applied.");
            Check(state.Publishers.Single().Operations.Contains("msi:install", StringComparer.Ordinal)
                && !state.Publishers.Single().Operations.Contains("exe:install", StringComparer.Ordinal),
                "Operation scopes were not preserved exactly.");
            Check(SoftwarePublisherPolicyStore.EffectivePins(config, "msi", "install", roots).SequenceEqual(new[] { new string('a', 64) }),
                "Central policy did not replace legacy local pins.");
            Check(!SoftwarePublisherPolicyStore.EffectivePins(config, "exe", "install", roots).Any(),
                "Publisher policy incorrectly authorized an operation outside its scope.");
            ExpectReject(() => SoftwarePublisherPolicyStore.ApplyWithTrustedKeys(config, first, roots),
                "PUBLISHER_POLICY_REPLAY_OR_DOWNGRADE");
            ExpectReject(() => SoftwarePublisherPolicyStore.ApplyWithTrustedKeys(config, Job("1", keyId, endpointUuid, machineId, "b"), roots),
                "PUBLISHER_POLICY_REPLAY_OR_DOWNGRADE");
            ExpectReject(() => SoftwarePublisherPolicyStore.ApplyWithTrustedKeys(config,
                Job("2", keyId, endpointUuid, Guid.NewGuid().ToString("D")), roots), "PUBLISHER_POLICY_IDENTITY_INVALID");
            SoftwarePublisherPolicyStore.ApplyWithTrustedKeys(config, Job("2", keyId, endpointUuid, machineId), roots);
            Check(SoftwarePublisherPolicyStore.ReadStatus(root, machineId, roots).Sequence == 2,
                "A legitimate renewal with a strictly newer sequence was not accepted.");

            string stateFile = Path.Combine(root, "software-publisher-policy.json");
            string original = File.ReadAllText(stateFile);
            File.WriteAllText(stateFile, original.Replace(new string('a', 64), new string('c', 64), StringComparison.Ordinal));
            Check(SoftwarePublisherPolicyStore.ReadStatus(root, machineId, roots).State == "invalid"
                && SoftwarePublisherPolicyStore.EffectivePins(config, "msi", "install", roots).Count == 0,
                "Corrupt local policy was trusted or fell back to legacy pins.");
            File.WriteAllText(stateFile, "corrupt policy json");
            ExpectReject(() => SoftwarePublisherPolicyStore.ApplyWithTrustedKeys(config,
                Job("2", keyId, endpointUuid, machineId), roots), "PUBLISHER_POLICY_REPLAY_OR_DOWNGRADE");
            Check(SoftwarePublisherPolicyStore.ApplyWithTrustedKeys(config, Job("3", keyId, endpointUuid, machineId), roots),
                "A newer signed policy could not repair the corrupted state while preserving its watermark.");
            Check(SoftwarePublisherPolicyStore.ReadStatus(root, machineId, roots).State == "current"
                && SoftwarePublisherPolicyStore.ReadStatus(root, machineId, roots).Sequence == 3,
                "The repaired publisher policy was not atomically usable after restart/readback.");
        }
        finally { PolicyTestKey.Current = null; try { Directory.Delete(root, true); } catch { } }
        Console.WriteLine("Publisher policy signature, scope, replay, identity, corruption and legacy tests passed.");
        return Task.CompletedTask;
    }

    private static AgentJobRequest Job(string sequenceText, string keyId, string endpointUuid, string machineId,
        string fingerprint = "a", int lifetimeHours = 12, bool corruptSignature = false)
    {
        long sequence = long.Parse(sequenceText);
        DateTimeOffset issued = DateTimeOffset.UtcNow;
        Dictionary<string, object?> payload = new()
        {
            ["schema_version"] = 1, ["purpose"] = "nightowl.software-publisher-trust-policy", ["sequence"] = sequence,
            ["target"] = new { endpoint_uuid = endpointUuid, machine_id = machineId },
            ["issued_at"] = issued.ToString("O"), ["expires_at"] = issued.AddHours(lifetimeHours).ToString("O"),
            ["publishers"] = new[] { new { certificate_sha256 = new string(fingerprint[0], 64), operations = new[] { "msi:install" } } },
        };
        JsonElement payloadElement = JsonSerializer.SerializeToElement(payload, new JsonSerializerOptions(JsonSerializerDefaults.Web)
            { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping });
        byte[] canonical = Canonical(payloadElement);
        string digest = Convert.ToHexString(SHA256.HashData(canonical)).ToLowerInvariant();
        byte[] signed = Encoding.ASCII.GetBytes(Domain).Concat(canonical).ToArray();
        byte[] signature;
        // The test's private key is assigned through the scoped fixture below.
        signature = PolicyTestKey.Current!.SignData(signed, HashAlgorithmName.SHA256, RSASignaturePadding.Pss);
        if (corruptSignature) signature[0] ^= 0x01;
        var envelope = new { key_id = keyId, algorithm = "rsa-pss-sha256", payload = payloadElement,
            policy_sha256 = digest, signature = Convert.ToBase64String(signature) };
        return new AgentJobRequest { Id = Guid.NewGuid().ToString("D"), Type = "sync_software_publisher_policy",
            CorrelationId = $"publisher-policy:{endpointUuid}:{sequence}", Payload = new()
            {
                ["schema_version"] = 1, ["revision_id"] = Guid.NewGuid().ToString("D"), ["sequence"] = sequence,
                ["policy_sha256"] = digest, ["envelope"] = JsonSerializer.SerializeToElement(envelope,
                    new JsonSerializerOptions(JsonSerializerDefaults.Web) { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping }),
            }};
    }

    private static byte[] Canonical(JsonElement value)
    {
        using MemoryStream stream = new();
        using (Utf8JsonWriter writer = new(stream, new JsonWriterOptions { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping }))
            WriteCanonical(writer, value);
        return stream.ToArray();
    }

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
            case JsonValueKind.Number: writer.WriteRawValue(value.GetRawText()); break;
            case JsonValueKind.True: writer.WriteBooleanValue(true); break;
            case JsonValueKind.False: writer.WriteBooleanValue(false); break;
            case JsonValueKind.Null: writer.WriteNullValue(); break;
            default: throw new InvalidDataException("Invalid test JSON.");
        }
    }

    private static void ExpectReject(Action action, string code)
    {
        try { action(); }
        catch (InvalidDataException exception) when (exception.Message == code) { return; }
        throw new InvalidOperationException("Expected policy rejection: " + code);
    }

    private static void Check(bool condition, string message)
    { if (!condition) throw new InvalidOperationException(message); }

    private static class PolicyTestKey { internal static RSA? Current; }
}
