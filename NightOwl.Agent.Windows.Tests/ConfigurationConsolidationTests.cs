using System.Reflection;
using System.Text.Json;
using NightOwl.Agent.Windows.Jobs;
using NightOwl.Agent.Windows.Models;
using NightOwl.Agent.Windows.Services;

internal static class ConfigurationConsolidationTests
{
    internal static void Run()
    {
        void Check(bool ok,string message) { if(!ok)throw new InvalidOperationException(message); }
        MethodInfo normalize=typeof(ConfigService).GetMethod("Normalize",BindingFlags.Static|BindingFlags.NonPublic)!;
        foreach(int version in new[]{6,999})
        {
            AgentConfig config=new(){ConfigMigrationVersion=version,AllowedJobTypes=new(){" ping ","PING","",null!,"collect_logs"},
                TelemetrySampleSeconds=1,TelemetryFlushSeconds=int.MaxValue,TelemetryMode="legacy",TelemetryEnabled=false,
                ServerBaseUrl="https://isolated.invalid/",Intervals=new(){HeartbeatSeconds=333,CollectSeconds=4444,JobsSeconds=78}};
            normalize.Invoke(null,new object[]{config});
            ConfigService.ApplyConfigMigrations(config);
            string[] expectedJobTypes = version == 6
                ? new[]{"ping", "collect_logs", "operational_action", "collect_services"}
                : new[]{"ping", "collect_logs"};
            Check(config.AllowedJobTypes.SequenceEqual(expectedJobTypes),"Config migration order, deduplication or RC49 defaults changed.");
            Check(config.TelemetrySampleSeconds==60&&config.TelemetryFlushSeconds==86400,"Legacy normalization bounds changed.");
            Check(!config.TelemetryEnabled&&config.TelemetryMode=="legacy"&&config.Intervals.JobsSeconds==78,"Explicit legacy settings changed.");
            string json=JsonSerializer.Serialize(config);
            Check(JsonSerializer.Serialize(JsonSerializer.Deserialize<AgentConfig>(json))==json,"Public config serialization changed.");
        }
        AgentConfig legacy = new() { ConfigMigrationVersion = 7, MachineId = "keep-machine", AgentToken = "keep-token",
            OperationalActionsEnabled = false, AdministrativeActionsEnabled = false, RemoteTerminalTransportEnabled = false,
            TerminalAdministrativeAuthenticationEnabled = false, TerminalConPtyEnabled = false,
            TerminalAuthorizedUserSid = "S-1-5-21-1-2-3-1001", TerminalWindowsSessionId = 3, AllowedServiceOperations = new() };
        ConfigService.ApplyConfigMigrations(legacy);
        Check(legacy.ConfigMigrationVersion == 9 && legacy.OperationalActionsEnabled && legacy.AdministrativeActionsEnabled,
            "RC49 operational defaults were not applied to an existing configuration.");
        Check(legacy.AllowedJobTypes.Contains("operational_action") && legacy.AllowedOperationalActions.Contains("gpupdate") &&
            legacy.AllowedJobTypes.Contains("collect_services") && legacy.AllowComputerPolicyRefresh &&
            legacy.AllowedServiceOperations.Count == 0, "Obsolete per-service allowlists were not cleared.");
        Check(legacy.AllowedOperationalActions.Contains("windows_update_install") &&
            legacy.AllowedOperationalActions.Contains("disk_cleanup") &&
            legacy.AllowedOperationalActions.Contains("windows_restart") &&
            legacy.AllowedOperationalActions.Contains("printer_profile_operation") &&
            legacy.WindowsUpdateInstallEnabled && legacy.ApprovedScriptsEnabled &&
            legacy.AllowedScriptVersions.Count == 9,
            "RC49 manual catalog capabilities were not enabled by the consolidated local defaults.");
        Check(legacy.RemoteTerminalTransportEnabled && legacy.TerminalAdministrativeAuthenticationEnabled && legacy.TerminalConPtyEnabled &&
            legacy.TerminalAuthorizedUserSid == "" && legacy.TerminalWindowsSessionId is null,
            "Assisted terminal defaults must not retain endpoint-specific consent identity.");
        Check(legacy.MachineId == "keep-machine" && legacy.AgentToken == "keep-token", "Migration changed agent identity or credentials.");
        foreach((int sample,int flush) in new[]{(60,60),(3600,86400)})
            Check(TelemetrySettings.Parse(new(){{"telemetryEnabled",true},{"telemetrySampleSeconds",sample},{"telemetryFlushSeconds",flush}})==new TelemetrySettings(true,sample,flush),"Boundary rejected.");
        foreach((int sample,int flush) in new[]{(59,60),(3601,60),(60,59),(60,86401)})
        {
            bool rejected=false;
            try { TelemetrySettings.Parse(new(){{"telemetryEnabled",true},{"telemetrySampleSeconds",sample},{"telemetryFlushSeconds",flush}}); }
            catch(InvalidOperationException){rejected=true;}
            Check(rejected,"Invalid live telemetry parameters accepted.");
        }
        AgentConfig missing=ConfigService.DeserializeExistingConfig("{}");
        Check(!missing.TelemetryEnabled&&missing.TelemetryMode=="legacy"&&missing.TelemetryFlushSeconds==3600,"Missing legacy flags became consent.");
        Check(new AgentConfig().AllowedJobTypes.Contains("sync_software_publisher_policy",StringComparer.OrdinalIgnoreCase),
            "Clean installs should retain the current publisher policy sync default.");

        AgentConfig restricted=new(){ConfigMigrationVersion=6,AllowedJobTypes=new(){"ping"}};
        ConfigMigrationResult upgraded=ConfigService.ApplyConfigMigrations(restricted);
        Check(upgraded.ToVersion==9&&restricted.AllowedJobTypes.SequenceEqual(new[]{"ping", "operational_action", "collect_services"}),
            "RC49 operational defaults were not added to a legacy job allowlist.");
        Check(!upgraded.AddedAllowedJobTypes.Contains("sync_software_publisher_policy",StringComparer.OrdinalIgnoreCase),
            "Publisher sync must not be recorded as implicitly authorized during upgrade.");
        ConfigMigrationResult repeated=ConfigService.ApplyConfigMigrations(restricted);
        Check(!repeated.Applied&&restricted.AllowedJobTypes.SequenceEqual(new[]{"ping", "operational_action", "collect_services"}),
            "Reapplying the RC49 migration changed the consolidated job allowlist.");

        AgentConfig empty=new(){ConfigMigrationVersion=6,AllowedJobTypes=new()};
        ConfigService.ApplyConfigMigrations(empty);
        Check(empty.ConfigMigrationVersion==9&&empty.AllowedJobTypes.Contains("operational_action") &&
            empty.AllowedJobTypes.Contains("collect_services"),
            "RC49 operational defaults were not applied to an empty legacy allowlist.");

        AgentConfig authorizedV7=new(){ConfigMigrationVersion=7,AllowedJobTypes=new(){"ping","sync_software_publisher_policy"}};
        ConfigService.ApplyConfigMigrations(authorizedV7);
        Check(authorizedV7.AllowedJobTypes.SequenceEqual(new[]{"ping","sync_software_publisher_policy", "operational_action", "collect_services"}),
            "Version 7 publisher sync authorization or RC49 operational defaults were not preserved.");
        AgentConfig previouslyMigratedV8 = new() { ConfigMigrationVersion = 8, AllowedJobTypes = new() { "ping", "operational_action", "collect_services" } };
        ConfigService.ApplyConfigMigrations(previouslyMigratedV8);
        Check(previouslyMigratedV8.ConfigMigrationVersion == 9 && previouslyMigratedV8.TerminalConPtyEnabled &&
            previouslyMigratedV8.WindowsUpdateInstallEnabled && previouslyMigratedV8.ApprovedScriptsEnabled &&
            previouslyMigratedV8.AllowedScriptVersions.Count == 9,
            "Version 8 installations did not receive the corrected consolidated operational defaults.");
        HashSet<string> operationalCapabilities = OperationalActions.Capabilities(previouslyMigratedV8).ToHashSet(StringComparer.Ordinal);
        Check(operationalCapabilities.Contains("windows_update_install:1")
            && operationalCapabilities.Contains("disk_cleanup:1")
            && operationalCapabilities.Contains("windows_restart:1")
            && operationalCapabilities.Contains("operational_action:flush_dns:1")
            && operationalCapabilities.Contains("operational_action:query_service:1"),
            "The migrated configuration did not expose the implemented, versioned operation capabilities.");

        AgentConfig historical=new(){ConfigMigrationVersion=4,AllowedJobTypes=new(){"ping"}};
        ConfigService.ApplyConfigMigrations(historical);
        Check(historical.AllowedJobTypes.Contains("configure_telemetry",StringComparer.OrdinalIgnoreCase)
            && !historical.AllowedJobTypes.Contains("sync_software_publisher_policy",StringComparer.OrdinalIgnoreCase),
            "Historical pre-v7 migration behavior changed or implicitly authorized publisher sync.");
        Console.WriteLine("PASS configuration consolidation: RC49 defaults, identity preservation, consent gate, allowlist, serialization and bounds.");
    }
}
