using System.Reflection;
using System.Text.Json;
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
            Check(config.AllowedJobTypes.SequenceEqual(new[]{"ping","collect_logs"}),"Allowlist order, deduplication or explicit removals changed.");
            Check(config.TelemetrySampleSeconds==60&&config.TelemetryFlushSeconds==86400,"Legacy normalization bounds changed.");
            Check(!config.TelemetryEnabled&&config.TelemetryMode=="legacy"&&config.Intervals.JobsSeconds==78,"Explicit legacy settings changed.");
            string json=JsonSerializer.Serialize(config);
            Check(JsonSerializer.Serialize(JsonSerializer.Deserialize<AgentConfig>(json))==json,"Public config serialization changed.");
        }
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
        Check(upgraded.ToVersion==7&&restricted.AllowedJobTypes.SequenceEqual(new[]{"ping"}),
            "Version 6 upgrade widened an explicit restrictive job allowlist.");
        Check(!upgraded.AddedAllowedJobTypes.Contains("sync_software_publisher_policy",StringComparer.OrdinalIgnoreCase),
            "Publisher sync must not be recorded as implicitly authorized during upgrade.");
        ConfigMigrationResult repeated=ConfigService.ApplyConfigMigrations(restricted);
        Check(!repeated.Applied&&restricted.AllowedJobTypes.SequenceEqual(new[]{"ping"}),
            "Reapplying the version 7 migration changed an explicit allowlist.");

        AgentConfig empty=new(){ConfigMigrationVersion=6,AllowedJobTypes=new()};
        ConfigService.ApplyConfigMigrations(empty);
        Check(empty.ConfigMigrationVersion==7&&empty.AllowedJobTypes.Count==0,
            "An explicitly empty job allowlist must remain empty through version 7.");

        AgentConfig authorizedV7=new(){ConfigMigrationVersion=7,AllowedJobTypes=new(){"ping","sync_software_publisher_policy"}};
        ConfigService.ApplyConfigMigrations(authorizedV7);
        Check(authorizedV7.AllowedJobTypes.SequenceEqual(new[]{"ping","sync_software_publisher_policy"}),
            "An existing version 7 publisher sync authorization was removed or reordered.");

        AgentConfig historical=new(){ConfigMigrationVersion=4,AllowedJobTypes=new(){"ping"}};
        ConfigService.ApplyConfigMigrations(historical);
        Check(historical.AllowedJobTypes.Contains("configure_telemetry",StringComparer.OrdinalIgnoreCase)
            && !historical.AllowedJobTypes.Contains("sync_software_publisher_policy",StringComparer.OrdinalIgnoreCase),
            "Historical pre-v7 migration behavior changed or implicitly authorized publisher sync.");
        Console.WriteLine("PASS configuration consolidation: allowlist, strict/clamped bounds, serialization, missing legacy flags, preserved cadences.");
    }
}
