using System.Security.Cryptography;
using System.Text.Json;
using NightOwl.Agent.Windows.Jobs;
using NightOwl.Agent.Windows.Models;

internal static class SoftwareExeV2Tests
{
    private static void Check(bool condition, string message)
    {
        if (!condition) throw new InvalidOperationException(message);
    }

    internal static async Task RunAsync()
    {
        AgentConfig defaults = new() { JobsPath = Path.Combine(Path.GetTempPath(), "nightowl-default-policy-" + Guid.NewGuid().ToString("N")) };
        Check(defaults.SoftwareMsiOperationsEnabled && defaults.SoftwareExeOperationsEnabled &&
            SoftwareInstallation.ExeCapabilities(defaults).Count() == 0,
            "Default executor readiness must not announce capabilities without publisher trust.");
        Check(!SoftwareInstallation.ProfileSchemaCapabilities(defaults).Any(),
            "Schema-3 capability was announced without a trusted software operation policy.");
        AgentConfig capabilityConfig = new()
        {
            SoftwareMsiOperationsEnabled = false,
            SoftwareExeOperationsEnabled = true,
            SoftwareMsiTrustedPublisherSha256 = new() { new string('A', 64) },
        };
        capabilityConfig.AllowedJobTypes.Add("install_software");
        Check(SoftwareInstallation.ExeCapabilities(capabilityConfig).SequenceEqual(SoftwareInstallation.ExeOperationCapabilities)
            && !SoftwareInstallation.Capabilities(capabilityConfig).Any(),
            "EXE capability gate is not independent from MSI or did not require its local policy.");
        Check(SoftwareInstallation.ProfileSchemaCapabilities(capabilityConfig)
                .SequenceEqual(new[] { "software_operation_profile:3" }),
            "Schema-3 capability was not advertised for an authorized EXE operation policy.");
        AgentConfig missingPublisherPin = new() { SoftwareExeOperationsEnabled = true };
        missingPublisherPin.AllowedJobTypes.Add("install_software");
        Check(!SoftwareInstallation.ExeCapabilities(missingPublisherPin).Any(),
            "EXE capability was announced without a local publisher trust pin.");

        await ExecutesEachTypedOperationAndRebootIsPending();
        await RejectsUntrustedPublisherAndArtifactHashMismatch();
        await PublisherRevocationAfterDetectionBlocksExeLaunch();
        await ExistingExpectedVersionIsNotReexecuted();
        await AuditedReconciliationReleasesExeJournalWithoutChangingIt();
        await AuditedReconciliationNeverReplaysTheOriginalJob();
        await UnreconciledExeJournalStillBlocksAndFailsClosed();
        ReconciliationReceiptMustMatchEveryJournalBinding();
        await NumericVersionsCompareWithoutChangingReportedValues();
        await VersionlessInstallUsesPresenceEvidenceAndVersionlessUpdateFailsClosed();
        await Schema3AllChecksMapToOrderedEvidenceRecords();
        Schema3RegistryUninstallRequiresDeterminableIdentity();
        await UncertainResultBlocksASecondRequest();
        await ExplicitUninstallerIsCopiedAndPublisherChecked();
        FileDetectionDistinguishesAbsentFromInaccessible();
        PullTimeoutDeserializesForEveryApprovedDuration();
        await UninstallAlreadyAbsentIsIdempotent();
        ArgumentQuotingAndCanonicalUnicodeDigest();
    }

    private static async Task RejectsUntrustedPublisherAndArtifactHashMismatch()
    {
        foreach (bool corruptHash in new[] { false, true })
        {
            string root = NewRoot();
            try
            {
                byte[] artifact = "synthetic EXE bytes; never executed"u8.ToArray();
                AgentConfig config = ReadyConfig(root);
                AgentJobRequest job = Job("install", Guid.NewGuid(), artifact, "4.2.0", out JsonElement profile);
                ExeTransport transport = new(job, config, artifact, profile, corruptHash);
                int runs = 0;
                SoftwareInstallation executor = new(authentic: (_, _) => corruptHash,
                    detectExe: _ => new(false, "", "absent", RegistryIdentity),
                    runExe: (_, _, _) => { runs++; return Task.FromResult(0); });
                JobExecutionResult result = await executor.ExecuteV2Async(config, job, transport,
                    DateTimeOffset.UtcNow, CancellationToken.None, CancellationToken.None);
                string expected = corruptHash ? "SOFTWARE_ARTIFACT_HASH_INVALID" : "SOFTWARE_SIGNATURE_UNTRUSTED";
                Check(result.Status == "failed" && ErrorCode(result) == expected && runs == 0,
                    $"EXE {expected} did not fail closed before execution.");
            }
            finally { Directory.Delete(root, recursive: true); }
        }
    }

    private static async Task PublisherRevocationAfterDetectionBlocksExeLaunch()
    {
        string root = NewRoot();
        try
        {
            byte[] artifact = "synthetic EXE bytes"u8.ToArray();
            AgentConfig config = ReadyConfig(root);
            AgentJobRequest job = Job("install", Guid.NewGuid(), artifact, "4.2.0", out JsonElement profile);
            ExeTransport transport = new(job, config, artifact, profile);
            int runs = 0;
            int authenticodeChecks = 0;
            SoftwareInstallation executor = new(authentic: (_, _) =>
                {
                    authenticodeChecks++;
                    if (authenticodeChecks == 1) config.SoftwareMsiTrustedPublisherSha256.Clear();
                    return true;
                },
                detectExe: _ =>
                {
                    return new(false, "", "absent", RegistryIdentity);
                },
                runExe: (_, _, _) => { runs++; return Task.FromResult(0); });
            JobExecutionResult result = await executor.ExecuteV2Async(config, job, transport,
                DateTimeOffset.UtcNow, CancellationToken.None, CancellationToken.None);
            Check(result.Status == "failed" && ErrorCode(result) == "SOFTWARE_PUBLISHER_AUTHORIZATION_REVOKED"
                && transport.Downloads == 1 && runs == 0,
                "An EXE trust revocation after precondition detection was not blocked: status=" + result.Status
                + ", code=" + ErrorCode(result) + ", downloads=" + transport.Downloads + ", runs=" + runs + ".");
        }
        finally { Directory.Delete(root, recursive: true); }
    }

    private static async Task ExecutesEachTypedOperationAndRebootIsPending()
    {
        foreach (string operation in new[] { "install", "update", "uninstall" })
        {
            string root = NewRoot();
            try
            {
                byte[] artifact = "synthetic EXE bytes; never executed"u8.ToArray();
                AgentConfig config = ReadyConfig(root);
                Guid package = Guid.NewGuid();
                AgentJobRequest job = Job(operation, package, artifact,
                    expectedVersion: operation == "uninstall" ? "" : "4.2.0", out JsonElement profile);
                ExeTransport transport = new(job, config, artifact, profile);
                int processRuns = 0;
                string version = operation == "install" ? "" : "3.1.0";
                string configuredUninstaller = Path.Combine(root, "vendor-uninstaller.exe");
                await File.WriteAllTextAsync(configuredUninstaller, "synthetic signed fixture");
                ExeDetectionEvidence Detect(JsonElement _) => string.IsNullOrEmpty(version)
                    ? new(false, "", "absent", RegistryIdentity)
                    : new(true, version, "present", RegistryIdentity);
                SoftwareInstallation executor = new(authentic: (_, _) => true, detectExe: Detect,
                    resolveConfiguredExecutable: _ => configuredUninstaller,
                    runExe: (_, arguments, _) =>
                    {
                        processRuns++;
                        string[] expectedArguments = operation switch
                        {
                            "install" => new[] { "/vendor switch", "argument with spaces" },
                            "update" => new[] { "/upgrade" },
                            _ => new[] { "/remove", "product" },
                        };
                        Check(arguments.SequenceEqual(expectedArguments),
                            "EXE arguments were not preserved as structured arguments.");
                        if (operation != "uninstall") version = "4.2.0";
                        else version = "";
                        return Task.FromResult(operation == "install" ? 3010 : 0);
                    });
                JobExecutionResult result = await executor.ExecuteV2Async(config, job, transport,
                    DateTimeOffset.UtcNow, CancellationToken.None, CancellationToken.None);
                using JsonDocument output = JsonDocument.Parse(JsonSerializer.Serialize(result.Result));
                Check(result.Status == "completed" && processRuns == 1,
                    $"EXE {operation} was not verified after one controlled execution: status={result.Status}, error={ErrorCode(result)}, result={output.RootElement}, profile={profile.GetRawText()}");
                Check(output.RootElement.GetProperty("verified").GetBoolean(), "EXE completion omitted verified evidence.");
                Check(output.RootElement.GetProperty("reboot_pending").GetBoolean() == (operation == "install"),
                    "Configured reboot-pending exit code was not reported without restarting.");
                Check(transport.Downloads == (operation == "uninstall" ? 0 : 1),
                    "Only install/update should download the approved package.");
                Check(!Directory.Exists(Path.Combine(root, "software-operation-staging", job.Id)),
                    "Verified EXE operation did not clean its private staging directory.");
            }
            finally { Directory.Delete(root, recursive: true); }
        }
    }

    private static async Task ExistingExpectedVersionIsNotReexecuted()
    {
        string root = NewRoot();
        try
        {
            byte[] artifact = "synthetic EXE bytes"u8.ToArray();
            AgentConfig config = ReadyConfig(root);
            AgentJobRequest job = Job("update", Guid.NewGuid(), artifact, expectedVersion: "4.2.0", out JsonElement profile);
            ExeTransport transport = new(job, config, artifact, profile);
            int runs = 0;
            SoftwareInstallation executor = new(authentic: (_, _) => true,
                detectExe: _ => new(true, "4.2.0", "present", RegistryIdentity),
                runExe: (_, _, _) => { runs++; return Task.FromResult(0); });
            JobExecutionResult result = await executor.ExecuteV2Async(config, job, transport,
                DateTimeOffset.UtcNow, CancellationToken.None, CancellationToken.None);
            Check(result.Status == "completed" && runs == 0 && transport.Downloads == 0,
                "An update already at the expected version was executed again.");
        }
        finally { Directory.Delete(root, recursive: true); }
    }

    private static async Task AuditedReconciliationReleasesExeJournalWithoutChangingIt()
    {
        string root = NewRoot();
        try
        {
            byte[] artifact = "synthetic EXE bytes"u8.ToArray();
            AgentConfig config = ReadyConfig(root);
            Guid package = Guid.NewGuid();
            AgentJobRequest job = Job("install", package, artifact, "4.2.0", out JsonElement profile);
            string oldOperationId = Guid.NewGuid().ToString("D");
            string oldJobId = Guid.NewGuid().ToString("D");
            string staging = Path.Combine(root, "software-operation-staging");
            string oldDirectory = Path.Combine(staging, oldJobId);
            Directory.CreateDirectory(oldDirectory);
            string journalPath = Path.Combine(oldDirectory, "operation.json");
            string originalJournal = JsonSerializer.Serialize(new
            {
                schema_version = 2, job_id = oldJobId, operation_id = oldOperationId,
                request_id = Guid.NewGuid().ToString("D"), package_uuid = package.ToString("D"),
                    operation = "install", artifact_sha256 = new string('a', 64), artifact_revision = 1,
                profile_revision = 1, profile_sha256 = new string('b', 64), state = "process_started",
                updated_at = DateTimeOffset.UtcNow,
            });
            await File.WriteAllTextAsync(journalPath, originalJournal);
            ExeTransport transport = new(job, config, artifact, profile)
            {
                Reconciliation = JsonSerializer.SerializeToElement(new
                {
                    operation_id = oldOperationId, job_id = oldJobId, package_id = package.ToString("D"), operation = "install",
                    machine_id = config.MachineId,
                    reconciliation = new
                    {
                        id = Guid.NewGuid().ToString("D"), outcome = "target_state_reached",
                        evidence_sha256 = new string('c', 64),
                    },
                }),
            };
            int processRuns = 0;
            string installedVersion = "";
            SoftwareInstallation executor = new(authentic: (_, _) => true,
                detectExe: _ => string.IsNullOrEmpty(installedVersion)
                    ? new(false, "", "absent", RegistryIdentity)
                    : new(true, installedVersion, "present", RegistryIdentity),
                runExe: (_, _, _) => { processRuns++; installedVersion = "4.2.0"; return Task.FromResult(0); });

            JobExecutionResult result = await executor.ExecuteV2Async(config, job, transport,
                DateTimeOffset.UtcNow, CancellationToken.None, CancellationToken.None);

            Check(result.Status == "completed" && processRuns == 1 && transport.ReconciliationRequests == 1,
                "An audited target-state decision did not release exactly the matching EXE journal.");
            Check(await File.ReadAllTextAsync(journalPath) == originalJournal,
                "Reconciliation changed or removed the original EXE operation journal.");

            AgentJobRequest subsequentJob = Job("install", package, artifact, "4.2.0", out JsonElement subsequentProfile);
            transport = new ExeTransport(subsequentJob, config, artifact, subsequentProfile)
            {
                Reconciliation = JsonSerializer.SerializeToElement(new
                {
                    operation_id = oldOperationId, job_id = oldJobId, package_id = package.ToString("D"), operation = "install",
                    machine_id = config.MachineId,
                    reconciliation = new
                    {
                        id = Guid.NewGuid().ToString("D"), outcome = "target_state_not_reached",
                        evidence_sha256 = new string('e', 64),
                    },
                }),
            };
            JobExecutionResult afterNegativeDecision = await executor.ExecuteV2Async(config, subsequentJob, transport,
                DateTimeOffset.UtcNow, CancellationToken.None, CancellationToken.None);
            Check(ErrorCode(afterNegativeDecision) == "SOFTWARE_ALREADY_INSTALLED" && processRuns == 1
                && transport.ReconciliationRequests == 1,
                "A conclusive negative decision must release the stale uncertainty gate while the ordinary installed-state guard prevents duplicate installation.");
            Check(await File.ReadAllTextAsync(journalPath) == originalJournal,
                "A later authorized operation changed or removed the original EXE journal.");
        }
        finally { Directory.Delete(root, recursive: true); }
    }

    private static async Task UnreconciledExeJournalStillBlocksAndFailsClosed()
    {
        string root = NewRoot();
        try
        {
            byte[] artifact = "synthetic EXE bytes"u8.ToArray();
            AgentConfig config = ReadyConfig(root);
            Guid package = Guid.NewGuid();
            AgentJobRequest job = Job("install", package, artifact, "4.2.0", out JsonElement profile);
            string oldOperationId = Guid.NewGuid().ToString("D"), oldJobId = Guid.NewGuid().ToString("D");
            string oldDirectory = Path.Combine(root, "software-operation-staging", oldJobId);
            Directory.CreateDirectory(oldDirectory);
            string journalPath = Path.Combine(oldDirectory, "operation.json");
            string original = JsonSerializer.Serialize(new
            {
                schema_version = 2, job_id = oldJobId, operation_id = oldOperationId,
                request_id = Guid.NewGuid().ToString("D"), package_uuid = package.ToString("D"),
                operation = "install", artifact_sha256 = new string('a', 64), artifact_revision = 1,
                profile_revision = 1, profile_sha256 = new string('b', 64), state = "process_started",
                updated_at = DateTimeOffset.UtcNow,
            });
            await File.WriteAllTextAsync(journalPath, original);
            ExeTransport transport = new(job, config, artifact, profile);
            int processRuns = 0;
            SoftwareInstallation executor = new(authentic: (_, _) => true,
                detectExe: _ => new(false, "", "absent", RegistryIdentity),
                runExe: (_, _, _) => { processRuns++; return Task.FromResult(0); });
            JobExecutionResult result = await executor.ExecuteV2Async(config, job, transport,
                DateTimeOffset.UtcNow, CancellationToken.None, CancellationToken.None);
            Check(result.Status == "failed" && ErrorCode(result) == "SOFTWARE_OPERATION_RECOVERY_REQUIRES_REVIEW"
                && processRuns == 0 && transport.ReconciliationRequests == 1,
                "An unresolved EXE process_started journal did not retain its fail-closed block.");
            Check(await File.ReadAllTextAsync(journalPath) == original,
                "A blocked EXE operation changed or removed the original journal.");
        }
        finally { Directory.Delete(root, recursive: true); }
    }

    private static async Task AuditedReconciliationNeverReplaysTheOriginalJob()
    {
        string root = NewRoot();
        try
        {
            byte[] artifact = "synthetic EXE bytes"u8.ToArray();
            AgentConfig config = ReadyConfig(root);
            Guid package = Guid.NewGuid();
            AgentJobRequest job = Job("install", package, artifact, "4.2.0", out JsonElement profile);
            string staging = Path.Combine(root, "software-operation-staging");
            string directory = Path.Combine(staging, job.Id);
            Directory.CreateDirectory(directory);
            string journalPath = Path.Combine(directory, "operation.json");
            string operationId = (string)job.Payload["operation_id"]!;
            string original = JsonSerializer.Serialize(new
            {
                schema_version = 2, job_id = job.Id, operation_id = operationId,
                request_id = job.Payload["request_id"], package_uuid = package.ToString("D"), operation = "install",
                artifact_sha256 = job.Payload["artifact_sha256"], artifact_revision = job.Payload["artifact_revision"],
                profile_revision = job.Payload["profile_revision"], profile_sha256 = job.Payload["profile_sha256"],
                state = "process_started", updated_at = DateTimeOffset.UtcNow,
            });
            await File.WriteAllTextAsync(journalPath, original);
            ExeTransport transport = new(job, config, artifact, profile)
            {
                Reconciliation = JsonSerializer.SerializeToElement(new
                {
                    operation_id = operationId, job_id = job.Id, package_id = package.ToString("D"),
                    operation = "install", machine_id = config.MachineId,
                    reconciliation = new { id = Guid.NewGuid().ToString("D"), outcome = "target_state_reached", evidence_sha256 = new string('f', 64) },
                }),
            };
            int runs = 0;
            SoftwareInstallation executor = new(authentic: (_, _) => true,
                detectExe: _ => new(false, "", "absent", RegistryIdentity),
                runExe: (_, _, _) => { runs++; return Task.FromResult(0); });
            JobExecutionResult result = await executor.ExecuteV2Async(config, job, transport,
                DateTimeOffset.UtcNow, CancellationToken.None, CancellationToken.None);
            Check(result.Status == "failed" && ErrorCode(result) == "SOFTWARE_OPERATION_RECOVERY_REQUIRES_REVIEW"
                && transport.ReconciliationRequests == 1 && runs == 0,
                "A reconciled original job was replayed instead of remaining protected by its existing directory.");
            Check(await File.ReadAllTextAsync(journalPath) == original,
                "Reconciliation changed or removed the original job journal.");
        }
        finally { Directory.Delete(root, recursive: true); }
    }

    private static void ReconciliationReceiptMustMatchEveryJournalBinding()
    {
        string operation = Guid.NewGuid().ToString("D"), job = Guid.NewGuid().ToString("D"),
            package = Guid.NewGuid().ToString("D"), machine = Guid.NewGuid().ToString("D");
        JsonElement valid = JsonSerializer.SerializeToElement(new
        {
            operation_id = operation, job_id = job, package_id = package, operation = "install", machine_id = machine,
            reconciliation = new { id = Guid.NewGuid().ToString("D"), outcome = "target_state_reached", evidence_sha256 = new string('d', 64) },
        });
        Check(SoftwareInstallation.HasAuditedReconciliation(valid, operation, job, package, "install", machine),
            "A valid exact-binding audited reconciliation was rejected.");
        Check(!SoftwareInstallation.HasAuditedReconciliation(valid, Guid.NewGuid().ToString("D"), job, package, "install", machine)
            && !SoftwareInstallation.HasAuditedReconciliation(valid, operation, Guid.NewGuid().ToString("D"), package, "install", machine)
            && !SoftwareInstallation.HasAuditedReconciliation(valid, operation, job, package, "install", Guid.NewGuid().ToString("D"))
            && !SoftwareInstallation.HasAuditedReconciliation(valid, operation, job, package, "uninstall", machine),
            "A receipt with a mismatching operation, job, or endpoint identity released the journal.");
        JsonElement failed = JsonSerializer.SerializeToElement(new
        {
            operation_id = operation, job_id = job, package_id = package, operation = "install", machine_id = machine,
            reconciliation = new { id = Guid.NewGuid().ToString("D"), outcome = "target_state_not_reached", evidence_sha256 = new string('d', 64) },
        });
        Check(SoftwareInstallation.HasAuditedReconciliation(failed, operation, job, package, "install", machine),
            "A conclusive audited negative decision did not release the journal for an explicitly requested new operation.");
        JsonElement unknown = JsonSerializer.SerializeToElement(new
        {
            operation_id = operation, job_id = job, package_id = package, operation = "install", machine_id = machine,
            reconciliation = new { id = Guid.NewGuid().ToString("D"), outcome = "unknown", evidence_sha256 = new string('d', 64) },
        });
        Check(!SoftwareInstallation.HasAuditedReconciliation(unknown, operation, job, package, "install", machine),
            "An unknown reconciliation outcome released the journal.");
    }

    private static async Task NumericVersionsCompareWithoutChangingReportedValues()
    {
        Check(SoftwareInstallation.VersionsEquivalent("6.7.2", "6.7.2.0"),
            "Trailing numeric zero components should be equivalent.");
        Check(SoftwareInstallation.VersionsEquivalent("06.007.2.0", "6.7.2"),
            "Numeric component formatting should compare numerically.");
        Check(!SoftwareInstallation.VersionsEquivalent("6.7.2", "6.7.3"),
            "Different numeric versions were treated as equivalent.");
        Check(!SoftwareInstallation.VersionsEquivalent("6.7.2-rc1", "6.7.2"),
            "A prerelease was treated as the stable release.");
        Check(!SoftwareInstallation.VersionsEquivalent("6.7.2-rc1", "6.7.2-rc2"),
            "Different prerelease suffixes were treated as equivalent.");
        Check(SoftwareInstallation.VersionsEquivalent("6.7.2.0-rc1", "6.7.2-rc1"),
            "Equivalent numeric cores with the same prerelease suffix should match.");

        string root = NewRoot();
        try
        {
            byte[] artifact = "synthetic version evidence"u8.ToArray();
            AgentConfig config = ReadyConfig(root);
            AgentJobRequest job = Job("update", Guid.NewGuid(), artifact, "6.7.2.0", out JsonElement profile);
            ExeTransport transport = new(job, config, artifact, profile);
            int runs = 0;
            SoftwareInstallation executor = new(authentic: (_, _) => true,
                detectExe: _ => { runs++; return new(true, "6.7.2", "present", RegistryIdentity); },
                runExe: (_, _, _) => { throw new InvalidOperationException("Already-current target should not run."); });
            JobExecutionResult result = await executor.ExecuteV2Async(config, job, transport,
                DateTimeOffset.UtcNow, CancellationToken.None, CancellationToken.None);
            using JsonDocument resultJson = JsonDocument.Parse(JsonSerializer.Serialize(result.Result));
            Check(result.Status == "completed" && runs == 1
                && resultJson.RootElement.GetProperty("evidence").GetProperty("version").GetString() == "6.7.2",
                "Version equivalence changed the raw reported version or failed to recognize the target.");
        }
        finally { Directory.Delete(root, recursive: true); }
    }

    private static async Task VersionlessInstallUsesPresenceEvidenceAndVersionlessUpdateFailsClosed()
    {
        string root = NewRoot();
        try
        {
            byte[] artifact = "synthetic versionless package"u8.ToArray();
            AgentConfig config = ReadyConfig(root);
            AgentJobRequest job = Job("install", Guid.NewGuid(), artifact, expectedVersion: "", out JsonElement profile);
            ExeTransport transport = new(job, config, artifact, profile);
            int runs = 0, detections = 0;
            SoftwareInstallation executor = new(authentic: (_, _) => true,
                detectExe: _ => ++detections == 1
                    ? new(false, "", "absent", RegistryIdentity)
                    : new(true, "", "present", RegistryIdentity),
                runExe: (_, _, _) => { runs++; return Task.FromResult(0); });
            JobExecutionResult result = await executor.ExecuteV2Async(config, job, transport,
                DateTimeOffset.UtcNow, CancellationToken.None, CancellationToken.None);
            using JsonDocument resultJson = JsonDocument.Parse(JsonSerializer.Serialize(result.Result));
            Check(result.Status == "completed" && runs == 1
                && resultJson.RootElement.GetProperty("evidence").GetProperty("installed").GetBoolean()
                && resultJson.RootElement.GetProperty("evidence").GetProperty("version").GetString() == "",
                "A versionless package was not verified by stable identity and positive presence.");

            AgentJobRequest update = Job("update", Guid.NewGuid(), artifact, expectedVersion: "", out JsonElement updateProfile);
            ExeTransport updateTransport = new(update, config, artifact, updateProfile);
            int updateRuns = 0;
            SoftwareInstallation updateExecutor = new(authentic: (_, _) => true,
                detectExe: _ => new(true, "", "present", RegistryIdentity),
                runExe: (_, _, _) => { updateRuns++; return Task.FromResult(0); });
            JobExecutionResult rejected = await updateExecutor.ExecuteV2Async(config, update, updateTransport,
                DateTimeOffset.UtcNow, CancellationToken.None, CancellationToken.None);
            Check(rejected.Status == "failed" && ErrorCode(rejected) == "SOFTWARE_UPDATE_VERSION_UNVERIFIABLE"
                && updateRuns == 0, "A versionless update was allowed without proof of its target state.");
        }
        finally { Directory.Delete(root, recursive: true); }
    }

    private static async Task Schema3AllChecksMapToOrderedEvidenceRecords()
    {
        string root = NewRoot();
        try
        {
            byte[] artifact = "synthetic schema3 package"u8.ToArray();
            AgentConfig config = ReadyConfig(root);
            const string fileIdentity = @"%ProgramFiles%\Vendor\App\app.exe";
            const string serviceIdentity = "VendorService";
            const string uninstallIdentity = @"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\NightOwlTest";
            string uninstallEvidenceIdentity = "HKLM/registry64/" + uninstallIdentity + "/NightOwl Test";
            Guid msiProduct = Guid.NewGuid();
            object detection = new
            {
                mode = "all",
                checks = new object[]
                {
                    new { method = "registry_uninstall", registry_key = uninstallIdentity, display_name = "NightOwl Test", publisher = "ControlSul" },
                    new { method = "file_version", path = fileIdentity, version_field = "file_version" },
                    new { method = "msi_product_code", product_code = msiProduct.ToString("D") },
                    new { method = "windows_service", service_name = serviceIdentity, expected_status = "running" },
                },
            };
            AgentJobRequest job = Job("install", Guid.NewGuid(), artifact, "6.7.2", out JsonElement profile,
                detectionOverride: detection, profileSchema: 3);
            ExeTransport transport = new(job, config, artifact, profile);
            bool installed = false;
            SoftwareInstallation executor = new(authentic: (_, _) => true,
                detectExe: check =>
                {
                    string method = check.GetProperty("method").GetString()!;
                    string identity = method switch
                    {
                        "registry_uninstall" => uninstallEvidenceIdentity,
                        "file_version" => fileIdentity,
                        "windows_service" => serviceIdentity,
                        _ => "",
                    };
                    return method == "windows_service"
                        ? new(installed, "", installed ? "running" : "absent", identity)
                        : new(installed, method == "file_version" ? "6.7.2" : "6.7.2.0",
                            installed ? "present" : "absent", identity);
                },
                detect: _ => installed ? (true, "6.7.2.0") : (false, ""),
                runExe: (_, _, _) => { installed = true; return Task.FromResult(0); });
            JobExecutionResult result = await executor.ExecuteV2Async(config, job, transport,
                DateTimeOffset.UtcNow, CancellationToken.None, CancellationToken.None);
            using JsonDocument data = JsonDocument.Parse(JsonSerializer.Serialize(result.Result));
            JsonElement output = data.RootElement;
            JsonElement evidence = output.GetProperty("evidence");
            string[] expectedMethods = ["registry_uninstall", "file_version", "msi_product_code", "windows_service"];
            string[] expectedIdentities =
            [uninstallEvidenceIdentity, fileIdentity, msiProduct.ToString("D").ToUpperInvariant(), serviceIdentity];
            Check(result.Status == "completed" && output.GetProperty("schema_version").GetInt32() == 2
                && evidence.ValueKind == JsonValueKind.Array && evidence.GetArrayLength() == expectedMethods.Length,
                "Schema-3 result changed the outer operation envelope or did not return one evidence item per check: "
                + JsonSerializer.Serialize(result.Result));
            for (int index = 0; index < expectedMethods.Length; index++)
            {
                JsonElement item = evidence[index];
                string[] keys = item.EnumerateObject().Select(property => property.Name).OrderBy(name => name, StringComparer.Ordinal).ToArray();
                Check(keys.SequenceEqual(new[] { "identity", "installed", "method", "state", "version" }),
                    "Schema-3 evidence record did not have the exact contract fields.");
                Check(item.GetProperty("method").GetString() == expectedMethods[index]
                    && item.GetProperty("identity").GetString() == expectedIdentities[index]
                    && item.GetProperty("state").GetString() == (index == 3 ? "running" : "present")
                    && item.GetProperty("installed").GetBoolean(),
                    "Schema-3 result evidence did not map to its profile check in order.");
            }
            Check(evidence[0].GetProperty("version").GetString() == "6.7.2.0"
                && evidence[1].GetProperty("version").GetString() == "6.7.2"
                && evidence[2].GetProperty("version").GetString() == "6.7.2.0"
                && evidence[3].GetProperty("version").ValueKind == JsonValueKind.Null,
                "Schema-3 result did not preserve original version strings and optional absence.");

            IReadOnlyList<SoftwareCheckEvidence> matching = SoftwareInstallation.EvaluateSchema3Checks(
                profile.GetProperty("detection"), check =>
                {
                    string method = check.GetProperty("method").GetString()!;
                    string identity = method switch
                    {
                        "registry_uninstall" => uninstallEvidenceIdentity,
                        "file_version" => fileIdentity,
                        "windows_service" => serviceIdentity,
                        _ => "",
                    };
                    return method == "windows_service" ? new(true, "", "running", identity)
                        : new(true, method == "file_version" ? "6.7.2" : "6.7.2.0", "present", identity);
                }, _ => (true, "6.7.2.0"));
            Check(SoftwareInstallation.Schema3EvidenceMatchesTarget(matching, "update", "6.7.2",
                    profile.GetProperty("detection")),
                "All-check target validation rejected equivalent version evidence.");
            SoftwareCheckEvidence[] mismatched = matching.Select((item, index) => index == 1
                ? item with { Version = "6.7.3" } : item).ToArray();
            Check(!SoftwareInstallation.Schema3EvidenceMatchesTarget(mismatched, "update", "6.7.2",
                    profile.GetProperty("detection")),
                "A conflicting version in one configured check was ignored.");
            SoftwareCheckEvidence[] unknown = matching.Select((item, index) => index == 2
                ? item with { Installed = null, State = "unknown" } : item).ToArray();
            Check(!SoftwareInstallation.Schema3EvidenceMatchesTarget(unknown, "install", "6.7.2",
                    profile.GetProperty("detection")),
                "An indeterminate check was treated as target proof.");
            SoftwareCheckEvidence[] absent = matching.Select(item => item with
                { Installed = false, State = "absent", Version = null, ServiceState = "absent" }).ToArray();
            Check(SoftwareInstallation.Schema3EvidenceMatchesTarget(absent, "uninstall", "6.7.2",
                    profile.GetProperty("detection")),
                "An all-absent check set did not prove the uninstall target state.");
        }
        finally { Directory.Delete(root, recursive: true); }
    }

    private static void Schema3RegistryUninstallRequiresDeterminableIdentity()
    {
        const string registryKey = @"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\NightOwlTest";
        using JsonDocument detection = JsonDocument.Parse(JsonSerializer.Serialize(new
        { method = "registry_uninstall", registry_key = registryKey, display_name = "NightOwl Test" }));
        using JsonDocument optionalPublisherProfile = JsonDocument.Parse(JsonSerializer.Serialize(new
        { mode = "all", checks = new[] { new { method = "registry_uninstall", registry_key = registryKey, display_name = "NightOwl Test" } } }));
        SoftwareInstallation.ValidateSchema3Detection(optionalPublisherProfile.RootElement, "install", "");
        string evidenceIdentity = "HKLM/registry64/" + registryKey + "/NightOwl Test";
        ExeDetectionEvidence present = SoftwareInstallation.DetectRegistryUninstall(detection.RootElement,
            key => key == registryKey ? new("NightOwl Test", "ControlSul", "6.7.2.0") : null);
        Check(present.Installed == true && present.Identity == evidenceIdentity && present.Version == "6.7.2.0"
            && present.State == "present", "Registry uninstall evidence did not preserve exact identity and version.");
        ExeDetectionEvidence absent = SoftwareInstallation.DetectRegistryUninstall(detection.RootElement, _ => null);
        Check(absent.Installed == false && absent.State == "absent", "Missing uninstall key was not reported absent.");
        ExeDetectionEvidence mismatch = SoftwareInstallation.DetectRegistryUninstall(detection.RootElement,
            _ => new("Different Product", "ControlSul", "6.7.2.0"));
        Check(mismatch.Installed == false && mismatch.State == "absent", "A different display name was accepted.");
        ExeDetectionEvidence incomplete = SoftwareInstallation.DetectRegistryUninstall(detection.RootElement,
            _ => new("NightOwl Test", "", "6.7.2.0"));
        Check(incomplete.Installed is null && incomplete.State == "unknown",
            "Unverifiable publisher identity was treated as a conclusive registry result.");
        ExeDetectionEvidence inaccessible = SoftwareInstallation.DetectRegistryUninstall(detection.RootElement,
            _ => throw new UnauthorizedAccessException());
        Check(inaccessible.Installed is null && inaccessible.State == "unknown",
            "An inaccessible uninstall key was treated as absent.");
        using JsonDocument publisherDetection = JsonDocument.Parse(JsonSerializer.Serialize(new
        { method = "registry_uninstall", registry_key = registryKey, display_name = "NightOwl Test", publisher = "ControlSul" }));
        ExeDetectionEvidence publisherMismatch = SoftwareInstallation.DetectRegistryUninstall(publisherDetection.RootElement,
            _ => new("NightOwl Test", "Another Publisher", "6.7.2.0"));
        Check(publisherMismatch.Installed == false && publisherMismatch.State == "absent",
            "A configured exact publisher mismatch was accepted.");
    }

    private static async Task UncertainResultBlocksASecondRequest()
    {
        string root = NewRoot();
        try
        {
            byte[] artifact = "synthetic EXE bytes"u8.ToArray();
            AgentConfig config = ReadyConfig(root);
            Guid package = Guid.NewGuid();
            AgentJobRequest firstJob = Job("update", package, artifact, expectedVersion: "4.2.0", out JsonElement firstProfile);
            ExeTransport firstTransport = new(firstJob, config, artifact, firstProfile);
            int runs = 0;
            string currentVersion = "3.1.0";
            SoftwareInstallation executor = new(authentic: (_, _) => true,
                detectExe: _ => new(true, currentVersion, "present", RegistryIdentity),
                runExe: (_, _, _) => { runs++; return Task.FromResult(0); });
            JobExecutionResult uncertain = await executor.ExecuteV2Async(config, firstJob, firstTransport,
                DateTimeOffset.UtcNow, CancellationToken.None, CancellationToken.None);
            Check(uncertain.Status == "failed" && ErrorCode(uncertain) == "SOFTWARE_INSTALLED_STATE_UNCONFIRMED"
                && runs == 1, "An unverified update did not retain its recovery journal.");
            JsonElement result = JsonSerializer.SerializeToElement(uncertain.Result);
            JsonElement evidence = result.GetProperty("evidence");
            Check(uncertain.ExitCode == 0 && result.GetProperty("exit_code").GetInt32() == 0
                && evidence.GetProperty("method").GetString() == "registry_value"
                && evidence.GetProperty("identity").GetString() == RegistryIdentity
                && evidence.GetProperty("state").GetString() == "present"
                && evidence.GetProperty("version").GetString() == "3.1.0"
                && evidence.GetProperty("installed").GetBoolean(),
                "The installer exit code and actual post-install detection evidence must be retained on failure.");

            AgentJobRequest replayJob = Job("update", package, artifact, expectedVersion: "4.2.0", out JsonElement replayProfile);
            ExeTransport replayTransport = new(replayJob, config, artifact, replayProfile);
            JobExecutionResult blocked = await executor.ExecuteV2Async(config, replayJob, replayTransport,
                DateTimeOffset.UtcNow, CancellationToken.None, CancellationToken.None);
            Check(blocked.Status == "failed" && ErrorCode(blocked) == "SOFTWARE_OPERATION_RECOVERY_REQUIRES_REVIEW"
                && runs == 1 && replayTransport.Downloads == 0,
                "A new request repeated an operation with uncertain outcome.");
        }
        finally { Directory.Delete(root, recursive: true); }
    }

    private static async Task ExplicitUninstallerIsCopiedAndPublisherChecked()
    {
        string root = NewRoot();
        try
        {
            string configured = Path.Combine(root, "vendor-uninstaller.exe");
            await File.WriteAllTextAsync(configured, "synthetic signed fixture");
            byte[] artifact = "synthetic EXE bytes"u8.ToArray();
            AgentConfig config = ReadyConfig(root);
            AgentJobRequest job = Job("uninstall", Guid.NewGuid(), artifact, expectedVersion: "", out JsonElement profile);
            ExeTransport transport = new(job, config, artifact, profile);
            string? executed = null;
            bool verifiedSource = false;
            bool verifiedStagedCopy = false;
            int detects = 0;
            SoftwareInstallation executor = new(authentic: (path, publisherPin) =>
                {
                    Check(publisherPin == new string('A', 64), "Uninstaller verification used a different approved publisher pin.");
                    if (string.Equals(path, configured, StringComparison.OrdinalIgnoreCase))
                        verifiedSource = File.Exists(path);
                    else if (path.EndsWith("approved-uninstaller.exe", StringComparison.OrdinalIgnoreCase))
                        verifiedStagedCopy = File.Exists(path);
                    else return false;
                    return true;
                },
                resolveConfiguredExecutable: _ => configured,
                detectExe: _ => ++detects == 1
                    ? new(true, "3.1.0", "present", RegistryIdentity)
                    : new(false, "", "absent", RegistryIdentity),
                runExe: (path, arguments, _) =>
                {
                    executed = path;
                    Check(arguments.SequenceEqual(new[] { "/remove", "product" }),
                        "Uninstall arguments were not passed as a typed array.");
                    return Task.FromResult(0);
                });
            JobExecutionResult result = await executor.ExecuteV2Async(config, job, transport,
                DateTimeOffset.UtcNow, CancellationToken.None, CancellationToken.None);
            Check(result.Status == "completed" && executed is not null && executed != configured
                && verifiedSource && verifiedStagedCopy && transport.Downloads == 0,
                "The explicitly configured signed uninstaller was not copied to protected staging first.");
        }
        finally { Directory.Delete(root, recursive: true); }
    }

    private static void FileDetectionDistinguishesAbsentFromInaccessible()
    {
        const string detectionJson = "{\"method\":\"file_version\",\"path\":\"%ProgramFiles%\\\\Vendor\\\\App\\\\app.exe\",\"version_field\":\"file_version\"}";
        using JsonDocument detection = JsonDocument.Parse(detectionJson);
        ExeDetectionEvidence inaccessible = SoftwareInstallation.DetectExeInstalled(
            detection.RootElement, _ => throw new UnauthorizedAccessException());
        Check(inaccessible.Installed is null && inaccessible.State == "unknown",
            "File-version detection reported an access-denied file as absent.");
        ExeDetectionEvidence absent = SoftwareInstallation.DetectExeInstalled(
            detection.RootElement, _ => throw new FileNotFoundException());
        Check(absent.Installed == false && absent.State == "absent",
            "File-version detection did not distinguish a genuinely missing file.");
    }

    private static void PullTimeoutDeserializesForEveryApprovedDuration()
    {
        foreach (int timeout in new[] { 60, 300, 900, 1800 })
        {
            string jobId = Guid.NewGuid().ToString("D");
            Dictionary<string, object?> payload = new()
            {
                ["schema_version"] = 2,
                ["operation_id"] = Guid.NewGuid().ToString("D"),
            };
            string json = JsonSerializer.Serialize(new
            {
                id = jobId, job_id = jobId, type = "install_software", job_type = "install_software",
                payload, parameters = payload,
                created_at = DateTimeOffset.UtcNow, not_before = (DateTimeOffset?)null,
                expires_at = DateTimeOffset.UtcNow.AddMinutes(20),
                timeout_seconds = timeout, attempt = 1, max_attempts = 1, priority = 0,
                correlation_id = "synthetic-timeout-contract",
            });
            AgentJobRequest? job = JsonSerializer.Deserialize<AgentJobRequest>(json,
                new JsonSerializerOptions(JsonSerializerDefaults.Web));
            Check(job is not null && job.Id == jobId && job.Type == "install_software"
                && job.TimeoutSeconds == timeout,
                $"Serialized pull envelope timeout {timeout} did not reach AgentJobRequest.");
            Check(!job!.Payload.ContainsKey("timeout_seconds"),
                "The configured timeout was copied into the immutable software v2 payload.");
        }
    }

    private static async Task UninstallAlreadyAbsentIsIdempotent()
    {
        string root = NewRoot();
        try
        {
            AgentConfig config = ReadyConfig(root);
            AgentJobRequest job = Job("uninstall", Guid.NewGuid(), "synthetic"u8.ToArray(), expectedVersion: "", out JsonElement profile);
            int runs = 0;
            SoftwareInstallation executor = new(detectExe: _ => new(false, "", "absent", RegistryIdentity),
                runExe: (_, _, _) => { runs++; return Task.FromResult(0); });
            JobExecutionResult result = await executor.ExecuteV2Async(config, job,
                new ExeTransport(job, config, "synthetic"u8.ToArray(), profile), DateTimeOffset.UtcNow,
                CancellationToken.None, CancellationToken.None);
            Check(result.Status == "completed" && runs == 0, "Already absent EXE was not treated idempotently.");
        }
        finally { Directory.Delete(root, recursive: true); }
    }

    private static void ArgumentQuotingAndCanonicalUnicodeDigest()
    {
        Check(OwnedProcess.JoinWindowsArguments(new[] { "plain", "arg with spaces", "a\\\"b" })
                == "plain \"arg with spaces\" \"a\\\\\\\"b\"",
            "Windows argument quoting changed structured EXE argument boundaries.");
        string json = "{\"schema_version\":2,\"install\":{\"method\":\"exe\",\"arguments\":[\"éditeur\",\"🦉\"],\"timeout_seconds\":120,\"accepted_exit_codes\":[0],\"reboot_exit_codes\":[]},\"update\":null,\"uninstall\":null,\"detection\":{\"method\":\"registry_value\",\"hive\":\"HKLM\",\"view\":\"registry64\",\"key\":\"SOFTWARE\\\\Vendor\\\\Product\",\"value_name\":\"DisplayVersion\"},\"expected_version\":\"1.0\",\"reboot_behavior\":\"report_only\"}";
        using JsonDocument profile = JsonDocument.Parse(json);
        Check(SoftwareInstallation.ProfileDigest(profile.RootElement) == "80848116ff260a28689cc69ac9d85cb5fb40e80ff5dbb4f6b3923feba8a560af",
            "Unicode EXE profile digest differs from Python's ensure_ascii canonical JSON.");
    }

    private const string RegistryIdentity = "HKLM/registry64/SOFTWARE\\Vendor\\Product/DisplayVersion";

    private static string NewRoot()
    {
        string root = Path.Combine(Path.GetTempPath(), "nightowl-exe-v2-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(root);
        return root;
    }

    private static AgentConfig ReadyConfig(string root)
    {
        string jobsPath = Path.Combine(root, "jobs");
        Directory.CreateDirectory(jobsPath);
        AgentConfig config = new()
        {
            MachineId = Guid.NewGuid().ToString("D"), StatePath = Path.Combine(root, "state.json"), JobsPath = jobsPath,
            SoftwareExeOperationsEnabled = true,
            SoftwareMsiTrustedPublisherSha256 = new() { new string('A', 64) },
        };
        config.AllowedJobTypes.Add("install_software");
        return config;
    }

    private static AgentJobRequest Job(string operation, Guid package, byte[] artifact, string expectedVersion,
        out JsonElement profileElement, object? detectionOverride = null, int profileSchema = 2)
    {
        Dictionary<string, object?> profile = new()
        {
            ["schema_version"] = profileSchema,
            ["install"] = operation == "install" ? Operation("exe", new[] { "/vendor switch", "argument with spaces" }, 1800, new[] { 0, 3010 }, new[] { 3010 }) : null,
            ["update"] = operation == "update" ? Operation("vendor_exe", new[] { "/upgrade" }, 120, new[] { 0 }, Array.Empty<int>()) : null,
            ["uninstall"] = operation == "uninstall" ? Operation("vendor_exe", new[] { "/remove", "product" }, 120, new[] { 0 }, Array.Empty<int>(),
                @"%ProgramFiles%\Vendor\App\uninstall.exe") : null,
            ["detection"] = detectionOverride ?? (operation == "uninstall"
                ? new { method = "registry_value", hive = "HKLM", view = "registry64", key = @"SOFTWARE\Vendor\Product", value_name = "DisplayVersion" }
                : new { method = "registry_value", hive = "HKLM", view = "registry64", key = @"SOFTWARE\Vendor\Product", value_name = "DisplayVersion" }),
            ["expected_version"] = expectedVersion,
            ["reboot_behavior"] = "defer_to_policy",
        };
        profileElement = JsonSerializer.SerializeToElement(profile);
        string profileHash = SoftwareInstallation.ProfileDigest(profileElement);
        string artifactHash = Convert.ToHexString(SHA256.HashData(artifact)).ToLowerInvariant();
        Guid operationId = Guid.NewGuid(), requestId = Guid.NewGuid();
        int timeout = operation == "install" ? 1800 : 120;
        return new AgentJobRequest
        {
            Id = Guid.NewGuid().ToString("D"), Type = "install_software", TimeoutSeconds = timeout,
            Payload = new Dictionary<string, object?>
            {
                ["schema_version"] = 2, ["operation_id"] = operationId.ToString("D"),
                ["operation"] = operation, ["request_id"] = requestId.ToString("D"),
                ["package_uuid"] = package.ToString("D"), ["artifact_sha256"] = artifactHash,
                ["artifact_revision"] = 3, ["profile_revision"] = 7, ["profile_sha256"] = profileHash,
            },
        };
    }

    private static object Operation(string method, string[] arguments, int timeout, int[] accepted, int[] reboot, string? executablePath = null)
    {
        Dictionary<string, object?> result = new()
        {
            ["method"] = method, ["arguments"] = arguments, ["timeout_seconds"] = timeout,
            ["accepted_exit_codes"] = accepted, ["reboot_exit_codes"] = reboot,
        };
        if (executablePath is not null) result["executable_path"] = executablePath;
        return result;
    }

    private static string ErrorCode(JobExecutionResult result)
    {
        using JsonDocument output = JsonDocument.Parse(JsonSerializer.Serialize(result.Result));
        JsonElement root = output.RootElement;
        if (root.TryGetProperty("error_code", out JsonElement errorCode)) return errorCode.GetString() ?? "";
        if (root.TryGetProperty("output", out JsonElement nested)
            && nested.TryGetProperty("error_code", out errorCode)) return errorCode.GetString() ?? "";
        return "<none>";
    }

    private sealed class ExeTransport(AgentJobRequest job, AgentConfig config, byte[] artifact,
        JsonElement approvedProfile, bool corruptHash = false) : ISoftwareOperationTransport
    {
        internal int Downloads { get; private set; }
        internal int ReconciliationRequests { get; private set; }
        internal JsonElement? Reconciliation { get; set; }
        public Task<JsonElement> GetProfileAsync(AgentConfig _, string jobId, CancellationToken ct)
        {
            Check(jobId == job.Id, "EXE profile used another job id.");
            string operation = (string)job.Payload["operation"]!;
            string expected = approvedProfile.GetProperty("expected_version").GetString() ?? "";
            return Task.FromResult(JsonSerializer.SerializeToElement(new
            {
                schema_version = 2, operation_id = job.Payload["operation_id"], operation,
                request_id = job.Payload["request_id"], package_uuid = job.Payload["package_uuid"], package_type = "exe",
                artifact_sha256 = job.Payload["artifact_sha256"], artifact_revision = 3, profile_revision = 7,
                profile_sha256 = job.Payload["profile_sha256"], size_bytes = artifact.LongLength, product_code = "",
                expected_version = expected, machine_id = config.MachineId, profile = approvedProfile,
            }));
        }
        public async Task<(long Size, string Sha256)> DownloadArtifactAsync(AgentConfig _, string jobId, string sha256,
            int revision, long expectedSize, long maximumBytes, string destination, CancellationToken ct)
        {
            Check(jobId == job.Id && revision == 3 && expectedSize == artifact.LongLength && expectedSize <= maximumBytes,
                "EXE artifact download lost its job-bound limits.");
            Downloads++;
            await File.WriteAllBytesAsync(destination, artifact, ct);
            string digest = Convert.ToHexString(SHA256.HashData(artifact)).ToLowerInvariant();
            return (artifact.LongLength, corruptHash ? new string('0', 64) : digest);
        }
        public Task<JsonElement> GetReconciliationAsync(AgentConfig _, string operationId, CancellationToken ct)
        {
            ReconciliationRequests++;
            return Task.FromResult(Reconciliation ?? JsonSerializer.SerializeToElement(new
            {
                operation_id = operationId, job_id = Guid.NewGuid().ToString("D"),
                package_id = Guid.NewGuid().ToString("D"), machine_id = config.MachineId,
                reconciliation = (object?)null,
            }));
        }
    }
}
