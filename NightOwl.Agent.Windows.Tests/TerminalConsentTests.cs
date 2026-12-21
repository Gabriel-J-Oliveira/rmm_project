using System.Text.Json;
using NightOwl.Agent.Shared;
using NightOwl.Agent.Windows.Services;
using System.Security.AccessControl;
using System.Security.Principal;

internal static class TerminalConsentTests
{
    internal static void SecureFixture(string root)
    {
        string full = Path.GetFullPath(root), temp = Path.GetFullPath(Path.GetTempPath()).TrimEnd(Path.DirectorySeparatorChar);
        if (!string.Equals(Path.GetDirectoryName(full), temp, StringComparison.OrdinalIgnoreCase) ||
            !(Path.GetFileName(full).StartsWith("nightowl-consent-") || Path.GetFileName(full).StartsWith("nightowl-browser-agent-")))
            throw new InvalidOperationException("Non-test ACL target rejected");
        Directory.CreateDirectory(root);
        var acl = new DirectorySecurity(); acl.SetAccessRuleProtection(true, false);
        foreach (string sid in new[] { TerminalUserIdentity.CurrentFacts().Sid, NightOwlPaths.SystemSid, NightOwlPaths.AdministratorsSid })
            acl.AddAccessRule(new FileSystemAccessRule(new SecurityIdentifier(sid), FileSystemRights.FullControl,
                InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit, PropagationFlags.None, AccessControlType.Allow));
        new DirectoryInfo(root).SetAccessControl(acl);
    }
    private static void Check(bool value) { if (!value) throw new Exception("Consent assertion failed"); }
    internal static void Run()
    {
        string root = Path.Combine(Path.GetTempPath(), "nightowl-consent-" + Guid.NewGuid().ToString("N"));
        var paths = new NightOwlPaths(root);
        var facts = TerminalUserIdentity.CurrentFacts();
        var policy = new TerminalIdentityPolicy { MachineId = Guid.NewGuid().ToString(), RemoteTerminalTransportEnabled = true,
            TerminalConPtyEnabled = true, TerminalAuthorizedUserSid = facts.Sid, TerminalWindowsSessionId = facts.SessionId };
        var auth = new TerminalAuthorization(Guid.NewGuid(), policy.MachineId, "isolated-operator", DateTimeOffset.UtcNow.AddMinutes(2));
        var proposal = new TerminalConsentRequest(policy, auth, "Synthetic operator", "Synthetic endpoint", "https://isolated.invalid", DateTimeOffset.UtcNow.AddSeconds(60));
        try
        {
            SecureFixture(root);
            proposal.Write(paths);
            Check(TerminalConsentRequest.ReadTrusted(paths).Authorization == auth);
            Check(!TerminalUserIdentity.SameLogon(facts, null));
            Check(!TerminalUserIdentity.SameLogon(facts, facts with { LogonId = facts.LogonId + 1 }));
            Check(!TerminalUserIdentity.SameLogon(facts, facts with { SessionId = facts.SessionId + 1 }));
            foreach (var mismatch in new[]
            {
                facts with { Sid = facts.Sid + "-1002" },
                facts with { SessionId = facts.SessionId + 1 }
            })
            {
                try { TerminalUserIdentity.ValidateFacts(mismatch, policy); throw new Exception("Foreign Tray identity accepted"); }
                catch (InvalidOperationException ex) when (ex.Message == "terminal_identity_not_authorized") { }
            }
            string requestPath = TerminalConsentRequest.PathFor(paths);
            var persistedProposal = JsonSerializer.Deserialize<TerminalConsentRequest>(File.ReadAllBytes(requestPath))!;
            foreach (var mismatchedPolicy in new[]
            {
                persistedProposal.Policy with { TerminalAuthorizedUserSid = persistedProposal.Policy.TerminalAuthorizedUserSid + "-1002" },
                persistedProposal.Policy with { TerminalWindowsSessionId = facts.SessionId + 1 }
            })
            {
                File.WriteAllBytes(requestPath, JsonSerializer.SerializeToUtf8Bytes(persistedProposal with { Policy = mismatchedPolicy }));
                try { TerminalConsentRequest.ReadTrusted(paths); throw new Exception("Foreign Tray request accepted"); }
                catch (InvalidOperationException ex) when (ex.Message == "terminal_identity_not_authorized") { }
            }
            proposal.Write(paths);
            Check(!policy.TerminalServiceConsentHomologated);
            var directory = new DirectoryInfo(paths.LogsDir);
            var trustedAcl = directory.GetAccessControl();
            var unsafeAcl = new DirectorySecurity(); unsafeAcl.SetSecurityDescriptorBinaryForm(trustedAcl.GetSecurityDescriptorBinaryForm(), AccessControlSections.Access);
            unsafeAcl.AddAccessRule(new FileSystemAccessRule(new SecurityIdentifier(WellKnownSidType.WorldSid, null), FileSystemRights.Write, AccessControlType.Allow));
            directory.SetAccessControl(unsafeAcl);
            try { TerminalConsentRequest.ReadTrusted(paths); throw new Exception("Writable request origin accepted"); } catch (InvalidOperationException) { }
            finally
            {
                var restored = new DirectorySecurity();
                restored.SetSecurityDescriptorBinaryForm(trustedAcl.GetSecurityDescriptorBinaryForm(), AccessControlSections.Access);
                directory.SetAccessControl(restored);
            }
            Check(TerminalUserIdentity.ReadDecision(policy, auth).Decision == "pending");
            var wrongSid = TerminalConsentDiagnostics.CompareIdentity(policy.TerminalAuthorizedUserSid,
                policy.TerminalWindowsSessionId, policy.TerminalAuthorizedUserSid + "-1002", facts.SessionId);
            Check(!wrongSid.SidMatches && wrongSid.SessionMatches);
            var wrongSession = TerminalConsentDiagnostics.CompareIdentity(policy.TerminalAuthorizedUserSid,
                policy.TerminalWindowsSessionId, facts.Sid, facts.SessionId + 1);
            Check(wrongSession.SidMatches && !wrongSession.SessionMatches);
            Guid diagnosticSession = Guid.NewGuid();
            string safeDiagnostic = JsonSerializer.Serialize(TerminalConsentDiagnostics.SafeContext(diagnosticSession,
                policy.TerminalWindowsSessionId, facts.SessionId, false, false, "rejected", "terminal_identity_not_authorized"));
            Check(safeDiagnostic.Contains(diagnosticSession.ToString("D"), StringComparison.Ordinal));
            Check(safeDiagnostic.Contains("\"sid_matches\":false", StringComparison.Ordinal));
            Check(!safeDiagnostic.Contains(facts.Sid, StringComparison.OrdinalIgnoreCase) &&
                !safeDiagnostic.Contains("token", StringComparison.OrdinalIgnoreCase) &&
                !safeDiagnostic.Contains("password", StringComparison.OrdinalIgnoreCase) &&
                !safeDiagnostic.Contains("terminal_output", StringComparison.OrdinalIgnoreCase));
            string unsafeDiagnostic = JsonSerializer.Serialize(TerminalConsentDiagnostics.SafeContext(diagnosticSession,
                policy.TerminalWindowsSessionId, facts.SessionId, false, false, "raw terminal text", "Bearer secret-value"));
            Check(!unsafeDiagnostic.Contains("raw terminal text", StringComparison.Ordinal) &&
                !unsafeDiagnostic.Contains("secret-value", StringComparison.Ordinal));
            TerminalUserIdentity.DenyCurrentUser(policy, auth);
            Check(TerminalUserIdentity.ReadDecision(policy, auth).Decision == "denied");
            TerminalUserIdentity.RevokeCurrentUser(policy, auth.SessionId);
            TerminalUserIdentity.ApproveCurrentUser(policy, auth, true);
            Check(TerminalUserIdentity.ReadDecision(policy, auth).Decision == "approved");
            using (var identity = TerminalUserIdentity.Acquire(policy, auth))
            {
                Check(identity.ConsentStillValid());
                TerminalUserIdentity.RevokeCurrentUser(policy, auth.SessionId);
                Check(!identity.ConsentStillValid());
            }
            var dynamicPolicy = policy with { TerminalAuthorizedUserSid = "", TerminalWindowsSessionId = null };
            var dynamicAuth = auth with { SessionId = Guid.NewGuid() };
            TerminalUserIdentity.ValidateFacts(facts, dynamicPolicy);
            string dynamicRequestPath = TerminalConsentRequest.PathFor(paths);
            (proposal with { Policy = dynamicPolicy, Authorization = dynamicAuth }).Write(paths);
            TerminalUserIdentity.ApproveCurrentUser(dynamicPolicy, dynamicAuth, true);
            TerminalConsentCoordinator.Clear(dynamicAuth.SessionId, paths);
            var dynamicDecision = TerminalUserIdentity.ReadDecision(dynamicPolicy, dynamicAuth);
            Check(dynamicDecision.Decision == "approved" && dynamicDecision.Identity == facts);
            using (var identity = TerminalUserIdentity.Acquire(dynamicPolicy, dynamicAuth, dynamicDecision.Identity))
                Check(identity.ConsentStillValid());
            try
            {
                TerminalUserIdentity.Acquire(dynamicPolicy, dynamicAuth, facts with { LogonId = facts.LogonId + 1 }).Dispose();
                throw new Exception("A replaced Windows logon was accepted for dynamic consent.");
            }
            catch (InvalidOperationException) { }
            TerminalUserIdentity.RevokeCurrentUser(dynamicPolicy, dynamicAuth.SessionId);
            File.Delete(dynamicRequestPath);
            proposal.Write(paths);
            string path = TerminalConsentRequest.PathFor(paths);
            var decoded = JsonSerializer.Deserialize<TerminalConsentRequest>(File.ReadAllBytes(path))!;
            File.WriteAllBytes(path, JsonSerializer.SerializeToUtf8Bytes(decoded with { OperatorName = "Forged operator" }));
            try { TerminalConsentRequest.ReadTrusted(paths); throw new Exception("Tampered request accepted"); } catch (InvalidOperationException) { }
            (proposal with { Deadline = DateTimeOffset.UtcNow.AddSeconds(-1) }).Write(paths);
            Check(!TerminalConsentRequest.ReadTrusted(paths).IsPending);
            (proposal with { ServerOrigin = "file://localhost/not-a-backend" }).Write(paths);
            try { TerminalConsentRequest.ReadTrusted(paths); throw new Exception("Non-HTTP origin accepted"); } catch (InvalidOperationException) { }
            Console.WriteLine("PASS consent: same-user DPAPI/ACL origin, pending/deny/approve, bound receipt, revoke, tamper, expiry, SID/session diagnostics and sanitized metadata; no UI click automated.");
        }
        finally
        {
            TerminalUserIdentity.RevokeCurrentUser(policy, auth.SessionId);
            string resolved = Path.GetFullPath(root), temp = Path.GetFullPath(Path.GetTempPath());
            if (!resolved.StartsWith(temp, StringComparison.OrdinalIgnoreCase) || !Path.GetFileName(resolved).StartsWith("nightowl-consent-")) throw new Exception("Unsafe cleanup target");
            if (Directory.Exists(resolved)) Directory.Delete(resolved, true);
        }
    }
}
