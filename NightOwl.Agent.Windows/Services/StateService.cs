using System.Text.Json;
using System.Security.Cryptography;
using NightOwl.Agent.Shared;
using NightOwl.Agent.Windows.Models;

namespace NightOwl.Agent.Windows.Services;

public sealed class StateService
{
    private TrayRuntimeStatus? _publishedTrayStatus;
    private static readonly JsonSerializerOptions JsonOptions = new(JsonSerializerDefaults.Web)
    {
        WriteIndented = true
    };

    public AgentState Load(AgentConfig config)
    {
        return Load(config.StatePath, config.MachineId);
    }

    internal AgentStateLoadResult LoadForStartup(AgentConfig config)
    {
        if (!File.Exists(config.StatePath))
            return new AgentStateLoadResult(new AgentState { MachineId = config.MachineId }, null);

        byte[] bytes = File.ReadAllBytes(config.StatePath);
        AgentState state;
        try
        {
            state = JsonSerializer.Deserialize<AgentState>(bytes, JsonOptions)
                ?? throw new JsonException("Agent state root is null.");
        }
        catch (JsonException)
        {
            if (string.IsNullOrWhiteSpace(config.MachineId))
                throw new InvalidDataException("STATE_RECOVERY_IDENTITY_UNAVAILABLE");

            string hash = Convert.ToHexString(SHA256.HashData(bytes)).ToLowerInvariant();
            string quarantinePath = QuarantineCorruptState(config.StatePath, hash);
            return new AgentStateLoadResult(
                new AgentState { MachineId = config.MachineId },
                new AgentStateRecovery("invalid_json", Path.GetFileName(quarantinePath), hash, bytes.LongLength));
        }

        if (!string.IsNullOrWhiteSpace(state.MachineId)
            && !string.IsNullOrWhiteSpace(config.MachineId)
            && !state.MachineId.Equals(config.MachineId, StringComparison.OrdinalIgnoreCase))
            throw new InvalidDataException("STATE_RECOVERY_MACHINE_ID_MISMATCH");

        if (string.IsNullOrWhiteSpace(state.MachineId))
            state.MachineId = config.MachineId;
        return new AgentStateLoadResult(state, null);
    }

    private static string QuarantineCorruptState(string statePath, string sha256)
    {
        string directory = Path.GetDirectoryName(statePath) ?? ".";
        string fileName = Path.GetFileName(statePath);
        string stamp = DateTimeOffset.UtcNow.ToString("yyyyMMddTHHmmssfffZ");
        string suffix = sha256[..Math.Min(16, sha256.Length)];
        string destination = Path.Combine(directory, $"{fileName}.corrupt-{stamp}-{suffix}-{Guid.NewGuid():N}.json");
        File.Move(statePath, destination);
        return destination;
    }

    internal static AgentState Load(string statePath, string machineId)
    {
        if (!File.Exists(statePath))
        {
            return new AgentState();
        }

        string json = File.ReadAllText(statePath);
        AgentState state = JsonSerializer.Deserialize<AgentState>(json, JsonOptions) ?? new AgentState();
        if (string.IsNullOrWhiteSpace(state.MachineId))
        {
            state.MachineId = machineId;
        }
        return state;
    }

    public async Task SaveAsync(AgentConfig config, AgentState state, CancellationToken ct)
    {
        await SaveAsync(config.StatePath, state, config.MachineId, ct);
        // Config/State remain admin-only. Tray gets only this allowlisted projection.
        try
        {
            UriBuilder? server = Uri.TryCreate(config.ServerBaseUrl, UriKind.Absolute, out Uri? uri)
                && uri.Scheme is "https" or "http" ? new UriBuilder(uri) { UserName = "", Password = "", Query = "", Fragment = "" } : null;
            TrayRuntimeStatus status = new()
            {
                MachineId = state.MachineId, EndpointId = ReadEndpointId(state.ExtensionData, config.ExtensionData), AgentVersion = config.AgentVersion,
                ServerBaseUrl = server?.Uri.AbsoluteUri.TrimEnd('/') ?? "",
                InstallPath = config.InstallPath, LogPath = config.LogPath, LastHeartbeatAt = state.LastHeartbeatAt
            };
            string path = TrayRuntimeStatus.PathFor(NightOwlPaths.Current);
            if (status == _publishedTrayStatus && File.Exists(path)) return;
            await NightOwlFileStore.WriteAllTextAsync(path, JsonSerializer.Serialize(status, JsonOptions), ct: ct);
            _publishedTrayStatus = status;
        }
        catch (Exception) when (!ct.IsCancellationRequested)
        {
            // A UI projection failure cannot invalidate durable agent state; retry next save.
        }
    }

    private static string ReadEndpointId(params Dictionary<string, JsonElement>[] sources)
    {
        foreach (Dictionary<string, JsonElement> source in sources)
            foreach (string name in new[] { "endpoint_id", "endpointId" })
                if (source.TryGetValue(name, out JsonElement value) && value.ValueKind == JsonValueKind.String
                    && Guid.TryParse(value.GetString(), out Guid id)) return id.ToString("D");
        return "";
    }

    internal static async Task SaveAsync(string statePath, AgentState state, string machineId, CancellationToken ct)
    {
        PrepareForSave(state, machineId);
        Directory.CreateDirectory(Path.GetDirectoryName(statePath) ?? ".");
        string json = JsonSerializer.Serialize(state, JsonOptions);
        await NightOwlFileStore.WriteAllTextAsync(statePath, json, ct: ct);
    }

    internal static void Save(string statePath, AgentState state, string machineId)
    {
        PrepareForSave(state, machineId);
        Directory.CreateDirectory(Path.GetDirectoryName(statePath) ?? ".");
        string json = JsonSerializer.Serialize(state, JsonOptions);
        NightOwlFileStore.WriteAllText(statePath, json);
    }

    private static void PrepareForSave(AgentState state, string machineId)
    {
        if (string.IsNullOrWhiteSpace(state.MachineId))
        {
            state.MachineId = machineId;
        }
    }
}

internal sealed record AgentStateRecovery(string Reason, string QuarantineFileName, string Sha256, long OriginalSizeBytes);
internal sealed record AgentStateLoadResult(AgentState State, AgentStateRecovery? Recovery);
