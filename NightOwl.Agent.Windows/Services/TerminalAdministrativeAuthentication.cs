using System.Runtime.InteropServices;
using System.Security.Cryptography;
using Microsoft.Win32.SafeHandles;
using NightOwl.Agent.Shared;

namespace NightOwl.Agent.Windows.Services;

// Authenticates credentials and uses only the full UAC token Windows linked to that logon.
public static class TerminalAdministrativeAuthentication
{
    private const int TokenLinkedToken = 19;
    private const int TokenElevationTypeLimited = 3;
    private const int TokenElevationTypeFull = 2;
    private const int TokenPrimary = 1;

    public static SafeAccessTokenHandle Authenticate(string account, string? domain, char[] password)
    {
        ArgumentNullException.ThrowIfNull(password);
        nint nativePassword = 0;
        try
        {
            if (string.IsNullOrWhiteSpace(account) || account.Length > 256 || domain?.Length > 256 ||
                account.Contains('\0') || domain?.Contains('\0') == true || password.Length is < 1 or > 512 || Array.IndexOf(password, '\0') >= 0)
                throw new InvalidOperationException("terminal_auth_invalid");
            nativePassword = Marshal.AllocHGlobal(checked((password.Length + 1) * sizeof(char)));
            Marshal.Copy(password, 0, nativePassword, password.Length);
            Marshal.WriteInt16(nativePassword, password.Length * sizeof(char), 0);
            if (!LogonUser(account, NormalizeDomain(domain), nativePassword, 2, 0, out var token))
                throw new InvalidOperationException("terminal_auth_failed");
            try
            {
                var facts = TerminalUserIdentity.Inspect(token);
                if (facts.ElevationType == TokenElevationTypeLimited)
                {
                    var linked = GetLinkedToken(token);
                    try
                    {
                        var linkedFacts = TerminalUserIdentity.Inspect(linked);
                        if (!string.Equals(linkedFacts.Sid, facts.Sid, StringComparison.Ordinal) ||
                            linkedFacts.ElevationType != TokenElevationTypeFull || linkedFacts.TokenType != TokenPrimary)
                            throw new InvalidOperationException("terminal_auth_not_administrator");
                        Validate(linkedFacts);
                        token.Dispose();
                        return linked;
                    }
                    catch
                    {
                        linked.Dispose();
                        throw;
                    }
                }

                Validate(facts);
                return token;
            }
            catch { token.Dispose(); throw; }
        }
        finally
        {
            CryptographicOperations.ZeroMemory(MemoryMarshal.AsBytes(password.AsSpan()));
            if (nativePassword != 0)
            {
                for (int i = 0; i <= password.Length; i++) Marshal.WriteInt16(nativePassword, i * sizeof(char), 0);
                Marshal.FreeHGlobal(nativePassword);
            }
        }
    }

    public static string? NormalizeDomain(string? domain) => string.IsNullOrWhiteSpace(domain) ? null : domain;

    public static string? RejectionReason(string errorCode) => errorCode switch
    {
        "terminal_auth_failed" => "credentials_rejected",
        "terminal_auth_not_administrator" => "administrator_required",
        _ => null
    };

    public static void Validate(TerminalTokenFacts facts)
    {
        if (facts.Sid is "S-1-5-18" or "S-1-5-19" or "S-1-5-20" ||
            facts.TokenType != TokenPrimary || facts.ElevationType == TokenElevationTypeLimited ||
            !facts.Administrator || !facts.Elevated || facts.Integrity < 12288)
            throw new InvalidOperationException("terminal_auth_not_administrator");
    }

    private static SafeAccessTokenHandle GetLinkedToken(SafeAccessTokenHandle token)
    {
        int size = IntPtr.Size;
        nint buffer = Marshal.AllocHGlobal(size);
        try
        {
            if (!GetTokenInformation(token, TokenLinkedToken, buffer, size, out _))
                throw new InvalidOperationException("terminal_auth_not_administrator");
            nint linkedToken = Marshal.ReadIntPtr(buffer);
            if (linkedToken == 0) throw new InvalidOperationException("terminal_auth_not_administrator");
            return new SafeAccessTokenHandle(linkedToken);
        }
        finally { Marshal.FreeHGlobal(buffer); }
    }

    [DllImport("advapi32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetTokenInformation(SafeAccessTokenHandle token, int informationClass,
        nint information, int informationLength, out int returnLength);

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true, EntryPoint = "LogonUserW")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool LogonUser(string user, string? domain, nint password, int logonType, int provider, out SafeAccessTokenHandle token);
}
