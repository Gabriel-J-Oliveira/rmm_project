$ErrorActionPreference = 'Stop'
$installer = Join-Path $PSScriptRoot '../NightOwl.Agent.Windows/scripts/Install-NightOwlAgentDotNet.ps1'
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile((Resolve-Path $installer), [ref]$null, [ref]$errors)
if ($errors.Count) { throw 'Installer parse failed' }
foreach ($name in @('Get-TelemetryConfig','Merge-AgentRuntimeConfig')) {
    $fn = $ast.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $name}, $true)
    if (-not $fn) { throw "Required installer helper missing: $name" }
    . ([scriptblock]::Create($fn.Extent.Text))
}
$healthcheckTaskFn = $ast.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Install-OrUpdateHealthcheckTask'}, $true)
if (-not $healthcheckTaskFn) { throw 'Periodic healthcheck task installer missing' }
$script:registeredTaskXml = ''
function Get-ScheduledTask { [CmdletBinding()] param([string]$TaskName) return $null }
function Register-ScheduledTask { param([string]$TaskName, [string]$Xml, [switch]$Force) $script:registeredTaskXml = $Xml }
function Write-InstallLog { param($Event, $Message, $Data, $Level) }
function Add-ReportAction { param($Event, $Data) }
. ([scriptblock]::Create($healthcheckTaskFn.Extent.Text))
$taskRoot = Join-Path $env:TEMP ('nightowl-healthcheck-task-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $taskRoot | Out-Null
try {
    $updaterFixture = Join-Path $taskRoot 'NightOwl.Agent.Updater.exe'
    Set-Content -LiteralPath $updaterFixture -Value 'fixture' -NoNewline
    Install-OrUpdateHealthcheckTask -UpdaterExePath $updaterFixture
    [xml]$registeredTask = $script:registeredTaskXml
    if (-not $registeredTask.Task.Triggers.BootTrigger -or
        $registeredTask.Task.Triggers.TimeTrigger.Repetition.Interval -ne 'PT5M' -or
        $registeredTask.Task.Principals.Principal.UserId -ne 'S-1-5-18' -or
        $registeredTask.Task.Actions.Exec.Arguments -ne 'healthcheck --json-output --quiet' -or
        $registeredTask.Task.Settings.MultipleInstancesPolicy -ne 'IgnoreNew') {
        throw 'Periodic healthcheck task must be idempotent, SYSTEM-scoped, boot-triggered and repeated every five minutes.'
    }
} finally {
    Remove-Item -LiteralPath $taskRoot -Recurse -Force
}
$uninstaller = Join-Path $PSScriptRoot '../NightOwl.Agent.Windows/scripts/Uninstall-NightOwlAgentDotNet.ps1'
$uninstallErrors = $null
$uninstallAst = [Management.Automation.Language.Parser]::ParseFile((Resolve-Path $uninstaller), [ref]$null, [ref]$uninstallErrors)
if ($uninstallErrors.Count) { throw 'Uninstaller parse failed' }
$removeTrayFn = $uninstallAst.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Remove-Tray'}, $true)
if (-not $removeTrayFn -or $removeTrayFn.Extent.Text -notmatch 'NightOwl Agent Healthcheck' -or
    $removeTrayFn.Extent.Text -notmatch 'Unregister-ScheduledTask') {
    throw 'Uninstall must remove the owned periodic healthcheck task without broad task cleanup.'
}
function New-GeneratedConfig {
    [ordered]@{agentToken='new-fixture-token'; machineId='fixture-machine'; agentVersion='fixture-version';
        installPath='C:\Fixture\AgentDotNet'; serverBaseUrl='https://isolated.invalid';
        heartbeatUrl='https://isolated.invalid/api/agent/heartbeat/'; collectUrl='https://isolated.invalid/api/agent/collect/';
        jobsPullUrl='https://isolated.invalid/api/agent/jobs/pull/'; jobsResultUrl='https://isolated.invalid/api/agent/jobs/result/';
        intervals=[ordered]@{heartbeatSeconds=300;collectSeconds=3600;jobsSeconds=10}; allowedJobTypes=@('ping','repair_agent','operational_action','collect_services');
        configMigrationVersion=9;operationalActionsEnabled=$true;allowedOperationalActions=@('flush_dns','query_service','run_approved_script','start_service','stop_service','restart_service','gpupdate','windows_update_install','disk_cleanup','windows_restart','printer_profile_operation');
        windowsUpdateInstallEnabled=$true;approvedScriptsEnabled=$true;allowedScriptVersions=@('environment_diagnostic:1','connectivity_dns:1','connectivity_dns:2','domain_secure_channel:1','domain_secure_channel:2','printer_spooler:1','printer_spooler:2','storage_diagnostic:1','storage_diagnostic:2');
        administrativeActionsEnabled=$true;allowedServiceOperations=@{};allowComputerPolicyRefresh=$true;
        remoteTerminalTransportEnabled=$true;terminalAdministrativeAuthenticationEnabled=$true;terminalConPtyEnabled=$true;
        terminalServiceConsentHomologated=$true;terminalAuthorizedUserSid='';terminalWindowsSessionId=$null}
}
$fresh = Merge-AgentRuntimeConfig (New-GeneratedConfig) $null
if (-not $fresh.telemetryEnabled -or $fresh.telemetryMode -ne 'legacy' -or $fresh.telemetryFlushSeconds -ne 900) { throw 'Installer effective defaults changed' }
$upgradedFresh = Merge-AgentRuntimeConfig (New-GeneratedConfig) ($fresh | ConvertTo-Json -Depth 8 | ConvertFrom-Json)
if (($fresh | ConvertTo-Json -Depth 8 -Compress) -ne ($upgradedFresh | ConvertTo-Json -Depth 8 -Compress)) { throw 'Clean and unchanged updated installation diverged' }
if (-not $fresh.terminalConPtyEnabled -or -not $fresh.windowsUpdateInstallEnabled -or -not $fresh.approvedScriptsEnabled -or $fresh.allowedScriptVersions.Count -ne 9) { throw 'Fresh installation omitted RC49 manual operation defaults' }
$existing = [pscustomobject]@{
    agentToken='old-fixture-token';machineId='old-id';agentVersion='old-version';installPath='C:\OldInstall'
    serverBaseUrl='https://prior.invalid/prefix';heartbeatUrl='https://prior.invalid/custom/heartbeat'
    telemetryEnabled=$true;telemetryMode='continuous';telemetryWindowMaxBytes=2097152;telemetryWindowMaxAgeHours=48
    telemetrySampleSeconds=600;telemetryFlushSeconds=1800;telemetryBufferMaxSamples=100
    jobSignalSeconds=7;softwareInstallEnabled=$false;softwareCatalogSha256=('a'*64)
    configMigrationVersion=6;allowedJobTypes=@('ping');futureSetting='preserve-me'
    intervals=[pscustomobject]@{heartbeatSeconds=125;collectSeconds=7200;jobsSeconds=31}
}
$merged = Merge-AgentRuntimeConfig (New-GeneratedConfig) $existing
if (-not $merged.terminalConPtyEnabled -or -not $merged.windowsUpdateInstallEnabled -or -not $merged.approvedScriptsEnabled -or $merged.allowedScriptVersions.Count -ne 9) { throw 'Upgrade did not replace obsolete local operational gates' }
$approved = [ordered]@{ operationalActionsEnabled=$true; administrativeActionsEnabled=$true
    remoteTerminalTransportEnabled=$true; terminalAdministrativeAuthenticationEnabled=$true;terminalConPtyEnabled=$true
    terminalServiceConsentHomologated=$true;terminalAuthorizedUserSid='';terminalWindowsSessionId=$null
    windowsUpdateInstallEnabled=$true;approvedScriptsEnabled=$true
    allowedScriptVersions=@('environment_diagnostic:1','connectivity_dns:1','connectivity_dns:2','domain_secure_channel:1','domain_secure_channel:2','printer_spooler:1','printer_spooler:2','storage_diagnostic:1','storage_diagnostic:2')
    allowedOperationalActions=@('flush_dns','query_service','run_approved_script','start_service','stop_service','restart_service','gpupdate','windows_update_install','disk_cleanup','windows_restart','printer_profile_operation')
    allowedServiceOperations=@{} }
$persisted = $existing
foreach ($key in $approved.Keys) {
    $persisted | Add-Member -NotePropertyName $key -NotePropertyValue $approved[$key]
}
foreach ($version in @('upgrade', 'downgrade', 'reinstall')) {
    $generated = New-GeneratedConfig
    $generated.agentVersion = $version
    $persisted = Merge-AgentRuntimeConfig $generated $persisted | ConvertTo-Json -Depth 8 | ConvertFrom-Json
    if ($persisted.agentVersion -ne $version) { throw 'Lifecycle version did not change' }
    foreach ($key in $approved.Keys) {
        if (($persisted.$key | ConvertTo-Json -Depth 8 -Compress) -cne ($approved[$key] | ConvertTo-Json -Depth 8 -Compress)) {
            throw "Operational continuity failed for ${version}: $key"
        }
    }
    if ('operational_action' -notin $persisted.allowedJobTypes) {
        throw "Lifecycle merge omitted the centrally authorized operational job for ${version}"
    }
}
foreach ($key in @('telemetryMode','telemetryWindowMaxBytes','telemetryWindowMaxAgeHours','jobSignalSeconds','futureSetting','serverBaseUrl','heartbeatUrl','softwareCatalogSha256')) {
    if ($merged[$key] -ne $existing.$key) { throw "Explicit setting lost: $key" }
}
if ($merged.agentToken -ne 'new-fixture-token' -or $merged.machineId -ne 'fixture-machine' -or $merged.installPath -ne 'C:\Fixture\AgentDotNet' -or
    'operational_action' -notin $merged.allowedJobTypes -or $merged.intervals.heartbeatSeconds -ne 125) { throw 'Lifecycle authority/default/interval contract failed' }
$moved = Merge-AgentRuntimeConfig (New-GeneratedConfig) $existing $true
if ($moved.serverBaseUrl -ne 'https://isolated.invalid' -or $moved.heartbeatUrl -ne 'https://isolated.invalid/api/agent/heartbeat/') { throw 'Explicit server override retained stale routes' }
$legacy = Merge-AgentRuntimeConfig (New-GeneratedConfig) ([pscustomobject]@{})
if ($legacy.telemetryEnabled -or $legacy.telemetryMode -ne 'legacy' -or $legacy.telemetryFlushSeconds -ne 3600) { throw 'Legacy config was silently enabled' }
$exe = Join-Path $PSScriptRoot '../NightOwl.Agent.Windows.Tests/bin/Release/net8.0-windows/NightOwl.Agent.Windows.Tests.exe'
if (-not (Test-Path -LiteralPath $exe)) { throw 'Build Windows.Tests first; contract gate cannot be skipped' }
$contract = (($merged | ConvertTo-Json -Depth 8 -Compress) | & $exe --installer-config-contract) | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or $contract.telemetryMode -ne 'continuous' -or $contract.jobSignalSeconds -ne 7 -or
    $contract.telemetryWindowMaxBytes -ne 2097152 -or 'operational_action' -notin $contract.allowedJobTypes -or
    $contract.intervals.heartbeatSeconds -ne 125 -or $contract.softwareInstallEnabled -or -not $contract.futureSettingPreserved) { throw 'Actual .NET configuration loader changed the installer contract' }
$emptyAllowlist = [pscustomobject]@{ configMigrationVersion = 6; allowedJobTypes = @() }
$emptyMerged = Merge-AgentRuntimeConfig (New-GeneratedConfig) $emptyAllowlist
$emptyContract = (($emptyMerged | ConvertTo-Json -Depth 8 -Compress) | & $exe --installer-config-contract) | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or 'operational_action' -notin $emptyContract.allowedJobTypes) { throw 'RC49 operational defaults were not migrated into the existing empty config' }
if ($ast.Extent.Text.IndexOf('$preservedConfig = Read-JsonFile $configPath') -gt $ast.Extent.Text.IndexOf('$sourcePath = Download-AgentPackage')) { throw 'Existing server/config must be resolved before download' }
Write-Output 'PASS installer configuration: clean/update equivalence, preserved explicit policy/identity authority, routes, legacy opt-out and actual .NET loader.'
