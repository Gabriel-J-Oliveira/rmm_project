using System.Runtime.InteropServices;
using NightOwl.Agent.Windows.Jobs;

internal static class WindowsUpdateScanDiagnosticsTests
{
    internal static void Run()
    {
        foreach (string stage in new[] { "session_creation", "searcher_creation", "searcher_configuration", "search",
                     "result_validation", "result_enumeration", "update_mapping" })
        {
            var failure = new WindowsUpdateAgent.WindowsUpdateScanException(stage,
                new COMException("private detail https://internal.invalid/?token=secret", unchecked((int)0x80244022)));
            Dictionary<string, object?> evidence = WindowsUpdateAgent.BuildScanFailureEvidence(failure);
            if (evidence.Count != 3 || !Equals(evidence["stage"], stage) || evidence["result_code"] is not null ||
                !Equals(evidence["hresult"], "0x80244022") || failure.HResult != unchecked((int)0x80244022))
                throw new InvalidOperationException($"Unexpected sanitized scan diagnostics for {stage}.");
            string serialized = System.Text.Json.JsonSerializer.Serialize(evidence);
            if (serialized.Contains("private", StringComparison.OrdinalIgnoreCase) ||
                serialized.Contains("token", StringComparison.OrdinalIgnoreCase) || serialized.Contains("https://", StringComparison.OrdinalIgnoreCase))
                throw new InvalidOperationException("Scan diagnostics leaked exception text.");
        }

        var nonComFailure = new WindowsUpdateAgent.WindowsUpdateScanException("search",
            new InvalidOperationException("sensitive message"));
        Dictionary<string, object?> nonComEvidence = WindowsUpdateAgent.BuildScanFailureEvidence(nonComFailure);
        if (nonComEvidence.Count != 2 || !Equals(nonComEvidence["stage"], "search") || nonComEvidence["result_code"] is not null)
            throw new InvalidOperationException("Non-COM scan failures must expose only the stage.");

        var failedSearch = new WindowsUpdateAgent.WindowsUpdateScanException("result_validation", null, 4, "0x80244022");
        Dictionary<string, object?> failedSearchEvidence = WindowsUpdateAgent.BuildScanFailureEvidence(failedSearch);
        if (!Equals(failedSearchEvidence["result_code"], 4) || !Equals(failedSearchEvidence["hresult"], "0x80244022") ||
            failedSearch.HResult != unchecked((int)0x80244022))
            throw new InvalidOperationException("A failed WUA search must expose its numeric result and HRESULT.");

        if (WindowsUpdateAgent.IsSuccessfulWuaOperation(3, "0x00000000") ||
            WindowsUpdateAgent.IsSuccessfulWuaOperation(2, "0x80244022"))
            throw new InvalidOperationException("A failed or incomplete search must not be treated as an empty successful result.");
    }
}
