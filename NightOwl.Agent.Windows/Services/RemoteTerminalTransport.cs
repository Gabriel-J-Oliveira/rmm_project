using NightOwl.Agent.Shared;
using System.Buffers.Binary;
using System.Net.WebSockets;
using System.Text;
using System.Text.Json;
using NightOwl.Agent.Windows.Models;
using Microsoft.Win32.SafeHandles;

namespace NightOwl.Agent.Windows.Services;

/// <summary>Outbound session transport; real execution requires separate local identity/consent policy.</summary>
public sealed class RemoteTerminalTransport(AgentApiClient api, JsonlLogger logger)
{
    public Action<ConPtyObservation>? ObserveSession { get; set; }
    public Action<string>? ObserveFailure { get; set; }
    public const int MaxDataBytes = 16 * 1024;
    public const int MaxFrameBytes = MaxDataBytes + 9;
    private const int MaxControlBytes = 1024;
    private const int MaxWindowsAuthBytes = 6400;

    public async Task RunAsync(AgentConfig config, CancellationToken ct)
    {
        if (!config.RemoteTerminalTransportEnabled || !config.HasValidToken) return;
        int failures = 0;
        Guid? consentSession = null;
        TerminalTokenFacts? consentIdentity = null;
        while (!ct.IsCancellationRequested)
        {
            try
            {
                using var budget = CancellationTokenSource.CreateLinkedTokenSource(ct);
                budget.CancelAfter(TimeSpan.FromSeconds(5));
                JsonElement response = await api.TerminalPollAsync(config, budget.Token);
                if (response.TryGetProperty("consent_request", out var proposal))
                {
                    consentSession = Guid.Parse(proposal.GetProperty("session_id").GetString()!);
                    await LogConsentAsync("terminal.consent.proposal_received", consentSession, config, "received", null, ct);
                    consentIdentity = await new TerminalConsentCoordinator(api, logger).RequestAsync(config, proposal, ct);
                    if (consentIdentity is null) consentSession = null;
                    else
                    {
                        TerminalConsentCoordinator.Clear(consentSession);
                        using var opening = CancellationTokenSource.CreateLinkedTokenSource(ct);
                        opening.CancelAfter(TimeSpan.FromSeconds(5));
                        response = await api.TerminalPollAsync(config, opening.Token);
                        await LogConsentAsync("terminal.consent.session_authorized", consentSession, config, "authorized", null, ct);
                    }
                }
                if (response.GetProperty("session").ValueKind != JsonValueKind.Null)
                {
                    try { await ConnectAsync(config, response.GetProperty("session"), ct, consentIdentity); }
                    finally { TerminalConsentCoordinator.Clear(consentSession); consentSession = null; consentIdentity = null; }
                }
                failures = 0;
            }
            catch (OperationCanceledException) when (ct.IsCancellationRequested) { break; }
            catch (Exception failure)
            {
                string category = failure is AgentApiException apiError ? "http_" + apiError.StatusCodeValue :
                    failure is InvalidOperationException or InvalidDataException && System.Text.RegularExpressions.Regex.IsMatch(failure.Message, "^terminal_[a-z_]{1,80}$") ?
                    failure.Message : failure.GetType().Name;
                if (consentSession is Guid failedSession)
                    await LogConsentAsync("terminal.consent.transport_failure", failedSession, config,
                        "failed", category, ct);
                try { ObserveFailure?.Invoke(category); } catch (Exception) { }
                TerminalConsentCoordinator.Clear(consentSession); consentSession = null; consentIdentity = null;
                failures = Math.Min(4, failures + 1);
                // Never log URLs, credentials, native output, or exception bodies.
                try { await logger.LogAsync("terminal.transport.unavailable", "Synthetic transport unavailable.",
                    new { category = "connection_or_authorization" }, ct, "warning"); }
                catch (Exception) { }
            }
            try { await Task.Delay(TimeSpan.FromSeconds(Math.Min(30, 5 * Math.Pow(2, failures))) +
                TimeSpan.FromMilliseconds(Random.Shared.Next(250)), ct); }
            catch (OperationCanceledException) when (ct.IsCancellationRequested) { break; }
        }
        TerminalConsentCoordinator.Clear(consentSession);
    }

    public static Uri ValidateConnection(AgentConfig config, JsonElement session)
    {
        if (!config.RemoteTerminalTransportEnabled) throw new InvalidOperationException("terminal_disabled");
        string? mode = session.GetProperty("mode").GetString();
        bool real = mode is "conpty" or "admin_auth";
        if (mode is not ("synthetic" or "conpty" or "admin_auth") || session.GetProperty("execution").GetBoolean() != real ||
            session.GetProperty("protocol").GetInt32() != 1 || mode == "conpty" && (!config.TerminalConPtyEnabled ||
            session.GetProperty("machine_id").GetString() != config.MachineId || string.IsNullOrEmpty(session.GetProperty("operator_id").GetString())))
            throw new InvalidDataException("terminal_mode_invalid");
        if (mode == "admin_auth" && (!config.TerminalAdministrativeAuthenticationEnabled || session.GetProperty("machine_id").GetString() != config.MachineId || string.IsNullOrEmpty(session.GetProperty("operator_id").GetString())))
            throw new InvalidDataException("terminal_mode_invalid");
        Guid id = Guid.Parse(session.GetProperty("session_id").GetString()!);
        string expected = $"/ws/terminal/{id:D}/agent/";
        if (session.GetProperty("websocket_path").GetString() != expected ||
            session.GetProperty("credential").GetString() is not { Length: >= 32 and <= 128 })
            throw new InvalidDataException("terminal_contract_invalid");
        Uri server = new(config.ServerBaseUrl);
        bool testLoopback = server.IsLoopback && Environment.GetEnvironmentVariable("NIGHTOWL_TEST_SERVER") == server.GetLeftPart(UriPartial.Authority);
        if (server.UserInfo != "" || server.Query != "" || server.Fragment != "" ||
            server.Scheme != "https" && !(server.Scheme == "http" && testLoopback))
            throw new InvalidOperationException("terminal_tls_required");
        return new UriBuilder(server) { Scheme = server.Scheme == "https" ? "wss" : "ws", Path = expected, Query = "", Fragment = "" }.Uri;
    }

    public async Task ConnectSyntheticAsync(AgentConfig config, JsonElement session, CancellationToken ct)
    {
        if (session.GetProperty("mode").GetString() != "synthetic") throw new InvalidDataException("terminal_mode_invalid");
        await ConnectAsync(config, session, ct);
    }

    public async Task ConnectAsync(AgentConfig config, JsonElement session, CancellationToken ct,
        TerminalTokenFacts? approvedIdentity = null)
    {
        Uri uri = ValidateConnection(config, session);
        Guid correlationId = Guid.Parse(session.GetProperty("session_id").GetString()!);
        DateTimeOffset expires = session.GetProperty("expires_at").GetDateTimeOffset();
        TimeSpan remaining = expires - DateTimeOffset.UtcNow;
        if (remaining <= TimeSpan.Zero || remaining > TimeSpan.FromMinutes(5)) throw new InvalidDataException("terminal_expiry_invalid");
        using var lifetime = CancellationTokenSource.CreateLinkedTokenSource(ct);
        lifetime.CancelAfter(remaining);
        using ClientWebSocket socket = new();
        using SemaphoreSlim sendGate = new(1, 1);
        ConPtyTerminal? terminal = null;
        Task output = Task.CompletedTask;
        bool administrativeAuthentication = session.GetProperty("mode").GetString() == "admin_auth";
        bool real = administrativeAuthentication || session.GetProperty("mode").GetString() == "conpty";
        bool authenticationAttempted = false;
        bool awaitingWindowsAuthentication = false;
        socket.Options.AddSubProtocol("nightowl-terminal.v1");
        socket.Options.KeepAliveInterval = TimeSpan.FromSeconds(10);
        socket.Options.SetBuffer(MaxFrameBytes, MaxFrameBytes);
        using (var opening = CancellationTokenSource.CreateLinkedTokenSource(lifetime.Token))
        {
            opening.CancelAfter(TimeSpan.FromSeconds(5));
            await socket.ConnectAsync(uri, opening.Token);
        }
        await LogConsentAsync("terminal.websocket.connected", correlationId, config, "connected", null, lifetime.Token);
        await SendControl(socket, new { type = "authenticate", credential = session.GetProperty("credential").GetString() }, lifetime.Token, sendGate);
        byte[] buffer = new byte[MaxFrameBytes];
        ulong receivedSequence = 0, sentSequence = 0;
        bool ready = false;
        try
        {
        while (socket.State == WebSocketState.Open && !lifetime.IsCancellationRequested)
        {
            int size = 0;
            WebSocketReceiveResult part;
            using (var idle = CancellationTokenSource.CreateLinkedTokenSource(lifetime.Token))
            {
                idle.CancelAfter(TimeSpan.FromSeconds(25));
                do
                {
                    if (size == buffer.Length) throw new InvalidDataException("terminal_frame_limit");
                    part = await socket.ReceiveAsync(new ArraySegment<byte>(buffer, size, buffer.Length - size), idle.Token);
                    if (part.MessageType == WebSocketMessageType.Close)
                    {
                        using var closing = new CancellationTokenSource(TimeSpan.FromSeconds(2));
                        await socket.CloseOutputAsync(WebSocketCloseStatus.NormalClosure, "transport_closed", closing.Token);
                        return;
                    }
                    size += part.Count;
                } while (!part.EndOfMessage);
            }
            if (part.MessageType == WebSocketMessageType.Binary)
            {
                if (!ready || !ValidInputFrame(buffer.AsSpan(0, size), receivedSequence + 1))
                    throw new InvalidDataException("terminal_binary_invalid");
                receivedSequence++;
                if (real)
                {
                    await terminal!.WriteAsync(buffer.AsMemory(9, size - 9), lifetime.Token);
                    continue;
                }
                // D.1 compatibility: echo never interprets input.
                buffer[0] = 1;
                BinaryPrimitives.WriteUInt64BigEndian(buffer.AsSpan(1, 8), ++sentSequence);
                await Send(socket, buffer.AsMemory(0, size), WebSocketMessageType.Binary, lifetime.Token, sendGate);
                continue;
            }
            if (size > (awaitingWindowsAuthentication ? MaxWindowsAuthBytes : MaxControlBytes))
                throw new InvalidDataException("terminal_control_limit");
            using JsonDocument document = JsonDocument.Parse(buffer.AsMemory(0, size));
            JsonElement message = document.RootElement;
            string? kind = message.GetProperty("type").GetString();
            if (size > MaxControlBytes && kind != "windows_auth") throw new InvalidDataException("terminal_control_limit");
            switch (kind)
            {
                case "connected":
                    await LogConsentAsync("terminal.websocket.authenticated", correlationId, config, "connected", null, lifetime.Token);
                    break;
                case "transport_ready":
                    await LogConsentAsync("terminal.websocket.transport_ready", correlationId, config, "ready", null, lifetime.Token);
                    if (administrativeAuthentication && !authenticationAttempted && !awaitingWindowsAuthentication &&
                        message.GetProperty("mode").GetString() == "admin_auth" && message.GetProperty("execution").GetBoolean())
                    {
                        awaitingWindowsAuthentication = true;
                        break;
                    }
                    if (!real || terminal is not null || message.GetProperty("mode").GetString() != "conpty" || !message.GetProperty("execution").GetBoolean())
                        throw new InvalidDataException("terminal_mode_invalid");
                    try
                    {
                        var authorization = new TerminalAuthorization(Guid.Parse(session.GetProperty("session_id").GetString()!), config.MachineId,
                            session.GetProperty("operator_id").GetString()!, expires);
                        if (approvedIdentity is null) throw new InvalidOperationException("terminal_local_consent_required");
                        terminal = await ConPtyTerminal.StartAsync(config, authorization, approvedIdentity, 80, 24, lifetime.Token);
                    }
                    catch (Exception ex)
                    {
                        bool identityFailure = ex is InvalidOperationException &&
                            (ex.Message.Contains("identity", StringComparison.Ordinal) || ex.Message.Contains("consent", StringComparison.Ordinal) ||
                             ex.Message.Contains("profile", StringComparison.Ordinal) || ex.Message == "terminal_session_not_authorized");
                        await SendControl(socket, new { type = "error", code = identityFailure ? "identity_or_consent_required" : "conpty_start_failed" }, lifetime.Token, sendGate);
                        return;
                    }
                    await SendControl(socket, new { type = "process_ready", mode = "conpty", execution = true, non_system = true,
                        identity = new { sid = terminal.Identity.Sid, windows_session_id = terminal.Identity.SessionId,
                            integrity = terminal.Identity.Integrity, elevated = terminal.Identity.Elevated,
                            account_name = terminal.AccountName } }, lifetime.Token, sendGate);
                    (bool sidMatches, bool sessionMatches) = TerminalConsentDiagnostics.CompareIdentity(
                        config.TerminalAuthorizedUserSid, config.TerminalWindowsSessionId,
                        terminal.Identity.Sid, terminal.Identity.SessionId);
                    await LogConsentAsync("terminal.process_ready", correlationId, config, "ready",
                        sidMatches && sessionMatches ? null : "windows_identity_mismatch", lifetime.Token,
                        sessionMatches, sidMatches);
                    break;
                case "windows_auth":
                    if (!awaitingWindowsAuthentication || authenticationAttempted) throw new InvalidDataException("terminal_auth_invalid");
                    awaitingWindowsAuthentication = false;
                    authenticationAttempted = true;
                    string account = message.GetProperty("account").GetString() ?? "";
                    string domain = message.GetProperty("domain").GetString() ?? "";
                    char[] password = ReadPassword(buffer.AsSpan(0, size));
                    Array.Clear(buffer);
                    SafeAccessTokenHandle token;
                    try
                    {
                        token = TerminalAdministrativeAuthentication.Authenticate(account, domain, password);
                    }
                    catch (InvalidOperationException ex) when (TerminalAdministrativeAuthentication.RejectionReason(ex.Message) is not null)
                    {
                        string reason = TerminalAdministrativeAuthentication.RejectionReason(ex.Message)!;
                        await SendControl(socket, new { type = "windows_auth_result", result = "rejected", reason }, lifetime.Token, sendGate);
                        break;
                    }
                    finally { System.Security.Cryptography.CryptographicOperations.ZeroMemory(System.Runtime.InteropServices.MemoryMarshal.AsBytes(password.AsSpan())); Array.Clear(buffer); }
                    var adminAuthorization = new TerminalAuthorization(correlationId, config.MachineId,
                        session.GetProperty("operator_id").GetString()!, expires);
                    try
                    {
                        await SendControl(socket, new { type = "windows_auth_result", result = "accepted" }, lifetime.Token, sendGate);
                    }
                    catch
                    {
                        token.Dispose();
                        throw;
                    }
                    try { terminal = await ConPtyTerminal.StartAdministrativeAsync(token, adminAuthorization, 80, 24, lifetime.Token); }
                    catch (Exception ex)
                    {
                        string failureCode = ex is InvalidOperationException && ex.Message.StartsWith("terminal_", StringComparison.Ordinal)
                            ? ex.Message : ex.GetType().Name;
                        await LogConsentAsync("terminal.admin.process_start_failed", correlationId, config, "failed", failureCode, lifetime.Token);
                        await SendControl(socket, new { type = "error", code = "admin_terminal_start_failed" }, lifetime.Token, sendGate);
                        return;
                    }
                    await SendControl(socket, new { type = "process_ready", mode = "admin_auth", execution = true, non_system = true,
                        identity = new { sid = terminal.Identity.Sid, windows_session_id = terminal.Identity.SessionId,
                            integrity = terminal.Identity.Integrity, elevated = terminal.Identity.Elevated,
                            account_name = terminal.AccountName } }, lifetime.Token, sendGate);
                    await LogConsentAsync("terminal.admin.process_ready", correlationId, config, "ready", null, lifetime.Token);
                    break;
                case "ready":
                    if (ready || message.GetProperty("mode").GetString() != (administrativeAuthentication ? "admin_auth" : real ? "conpty" : "synthetic") ||
                        message.GetProperty("execution").GetBoolean() != real || real && terminal is null)
                        throw new InvalidDataException("terminal_mode_invalid");
                    ready = true;
                    if (real)
                    {
                        output = Task.Run(async () =>
                        {
                            byte[] frame = new byte[MaxFrameBytes];
                            try
                            {
                                await foreach (byte[] bytes in terminal!.Output.ReadAllAsync(lifetime.Token))
                                {
                                    frame[0] = 1;
                                    BinaryPrimitives.WriteUInt64BigEndian(frame.AsSpan(1, 8), ++sentSequence);
                                    bytes.CopyTo(frame, 9);
                                    int size = bytes.Length;
                                    // Coalesce already available VT fragments, preserving order and
                                    // fixed memory/latency. Never wait for command completion.
                                    while (terminal.Output.TryPeek(out var next) && next.Length <= MaxDataBytes - size && terminal.Output.TryRead(out next))
                                    { next.CopyTo(frame, size + 9); size += next.Length; }
                                    await Send(socket, frame.AsMemory(0, size + 9), WebSocketMessageType.Binary, lifetime.Token, sendGate);
                                    await Task.Delay(12, lifetime.Token); // <100 frames/s; fixed bounded queues preserve pressure.
                                }
                                await SendControl(socket, new { type = "error", code = terminal.Observe().OutputBytes > ConPtyTerminal.MaxOutputBytes ?
                                    "terminal_output_limit" : "terminal_process_exited" }, lifetime.Token, sendGate);
                            }
                            catch (OperationCanceledException) when (lifetime.IsCancellationRequested) { }
                            finally { lifetime.Cancel(); }
                        });
                    }
                    break;
                case "ping":
                    string nonce = message.GetProperty("nonce").GetString()!;
                    if (nonce.Length != 16 || nonce.Any(c => !Uri.IsHexDigit(c))) throw new InvalidDataException("terminal_ping_invalid");
                    await SendControl(socket, new { type = "pong", nonce }, lifetime.Token, sendGate);
                    break;
                case "resize":
                    int cols = message.GetProperty("cols").GetInt32(), rows = message.GetProperty("rows").GetInt32();
                    if (!ready || cols is < 1 or > 500 || rows is < 1 or > 500) throw new InvalidDataException("terminal_resize_invalid");
                    if (real) terminal!.Resize(cols, rows);
                    await SendControl(socket, new { type = "resized", cols, rows }, lifetime.Token, sendGate);
                    break;
                case "closed": case "error": return;
                default: throw new InvalidDataException("terminal_control_invalid");
            }
        }
        }
        catch (OperationCanceledException) when (lifetime.IsCancellationRequested) { }
        finally
        {
            System.Security.Cryptography.CryptographicOperations.ZeroMemory(buffer);
            lifetime.Cancel();
            if (terminal is not null)
            {
                await terminal.DisposeAsync();
                try { ObserveSession?.Invoke(terminal.Observe()); } catch (Exception) { }
            }
            try { await output; } catch (Exception) { }
        }
    }

    public static bool ValidInputFrame(ReadOnlySpan<byte> frame, ulong expectedSequence) =>
        frame.Length is > 9 and <= MaxFrameBytes && frame[0] == 0 && BinaryPrimitives.ReadUInt64BigEndian(frame.Slice(1, 8)) == expectedSequence;

    private static char[] ReadPassword(ReadOnlySpan<byte> json)
    {
        var reader = new Utf8JsonReader(json);
        char[] scratch = new char[512];
        try
        {
            while (reader.Read())
                if (reader.TokenType == JsonTokenType.PropertyName && reader.ValueTextEquals("password"u8) && reader.Read() && reader.TokenType == JsonTokenType.String)
                    return scratch.AsSpan(0, reader.CopyString(scratch)).ToArray();
            throw new InvalidDataException("terminal_auth_invalid");
        }
        finally { System.Security.Cryptography.CryptographicOperations.ZeroMemory(System.Runtime.InteropServices.MemoryMarshal.AsBytes(scratch.AsSpan())); }
    }

    private static Task SendControl(ClientWebSocket socket, object value, CancellationToken ct, SemaphoreSlim gate) =>
        Send(socket, Encoding.UTF8.GetBytes(JsonSerializer.Serialize(value)), WebSocketMessageType.Text, ct, gate);

    private Task LogConsentAsync(string eventType, Guid? sessionId, AgentConfig config, string outcome,
        string? failureCode, CancellationToken ct, bool? sessionMatches = null, bool? sidMatches = null)
    {
        object context = TerminalConsentDiagnostics.SafeContext(sessionId,
            config.TerminalWindowsSessionId, System.Diagnostics.Process.GetCurrentProcess().SessionId,
            sidMatches, sessionMatches, outcome, failureCode);
        return LogBestEffortAsync(eventType, context, ct, failureCode is null ? "info" : "warning");
    }

    private async Task LogBestEffortAsync(string eventType, object context, CancellationToken ct, string level)
    {
        try { await logger.LogAsync(eventType, "Terminal transport stage recorded.", context, ct, level); }
        catch { /* Diagnostics must not alter transport behavior. */ }
    }

    private static async Task Send(ClientWebSocket socket, ReadOnlyMemory<byte> data, WebSocketMessageType type, CancellationToken ct, SemaphoreSlim gate)
    {
        using var budget = CancellationTokenSource.CreateLinkedTokenSource(ct);
        budget.CancelAfter(TimeSpan.FromSeconds(2));
        await gate.WaitAsync(budget.Token);
        try { await socket.SendAsync(data, type, true, budget.Token); }
        finally { gate.Release(); }
    }
}
