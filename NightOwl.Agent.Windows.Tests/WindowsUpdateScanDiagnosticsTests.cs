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

        var partialSearch = new WindowsUpdateAgent.WindowsUpdateScanException("result_validation", null, 2,
            warningCount: 3);
        Dictionary<string, object?> partialEvidence = WindowsUpdateAgent.BuildScanFailureEvidence(partialSearch);
        if (!Equals(partialEvidence["result_code"], 2) || !Equals(partialEvidence["warnings_count"], 3) ||
            WindowsUpdateAgent.IsCompleteSuccessfulSearch(2, 3))
            throw new InvalidOperationException("A WUA search with warnings was reported as complete success.");
        if (!WindowsUpdateAgent.IsCompleteSuccessfulSearch(2, 0) ||
            WindowsUpdateAgent.IsCompleteSuccessfulSearch(3, 0) ||
            WindowsUpdateAgent.IsCompleteSuccessfulSearch(4, 0))
            throw new InvalidOperationException("Only an orcSucceeded search without WUA warnings is complete.");

        if (WindowsUpdateAgent.IsSuccessfulWuaOperation(3, "0x00000000") ||
            WindowsUpdateAgent.IsSuccessfulWuaOperation(2, "0x80244022"))
            throw new InvalidOperationException("A failed or incomplete search must not be treated as an empty successful result.");
    }
}
