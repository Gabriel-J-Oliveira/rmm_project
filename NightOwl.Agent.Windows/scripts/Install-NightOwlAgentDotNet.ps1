param(
    [string]$ServerUrl = "https://nightowl.controlsul.com.br",

    [string]$EnrollmentToken = "",
    [string]$ManualValidationToken = "",
    [string]$AgentToken = "",
    [string]$PackageUrl = "",
    [string]$TrustedPublicKeysPath = "",
    [string]$ExpectedVersion = "",
    [string]$ExpectedChannel = "",
    [string]$ExpectedPackageSha256 = "",
    [string]$ExpectedReleaseId = "",
    [string]$ExpectedGitCommit = "",
    [string]$InstallPath = "",
    [string]$ServiceName = "NightOwlAgentDotNet",
    [string]$DisplayName = "NightOwl RMM Agent",
    [switch]$InstallAsService,
    [switch]$Force,
    [bool]$StartService = $true,
    [switch]$RunCheck,
    [bool]$KeepPowerShellAgent = $true,
    [switch]$DisablePowerShellAgent,
    [switch]$AllowInsecureTls,
    [switch]$NoGui,
    [switch]$NoTray,
    [switch]$StartTray,
    [switch]$DebugLog,
    [switch]$Install,
    [switch]$Repair,
    [switch]$Reinstall,
    [switch]$ForceRecovery,
    [switch]$TrustLocalPackage,
    [switch]$AllowReleaseBundledTrustForLab,
    [switch]$NonInteractive,
    [switch]$PrepareWinRM,
    [string[]]$WinRMAllowedSources = @()
)

$ErrorActionPreference = "Stop"
if ($env:NIGHTOWL_INSTALLER_SILENT -eq '1') { $NonInteractive = $true }

if ([string]::IsNullOrWhiteSpace($EnrollmentToken) -and -not [string]::IsNullOrWhiteSpace($env:NIGHTOWL_INSTALLER_ENROLLMENT_TOKEN)) {
    $EnrollmentToken = [string]$env:NIGHTOWL_INSTALLER_ENROLLMENT_TOKEN
}
if ([string]::IsNullOrWhiteSpace($ManualValidationToken) -and -not [string]::IsNullOrWhiteSpace($env:NIGHTOWL_INSTALLER_MANUAL_VALIDATION_TOKEN)) {
    $ManualValidationToken = [string]$env:NIGHTOWL_INSTALLER_MANUAL_VALIDATION_TOKEN
    Remove-Item Env:\NIGHTOWL_INSTALLER_MANUAL_VALIDATION_TOKEN -ErrorAction SilentlyContinue
}

function New-NightOwlPaths([string]$RequestedInstallPath) {
    $root = if ([string]::IsNullOrWhiteSpace($env:NIGHTOWL_HOME)) { "C:\ProgramData\NightOwl" } else { $env:NIGHTOWL_HOME }
    $install = if ([string]::IsNullOrWhiteSpace($RequestedInstallPath)) { Join-Path $root "AgentDotNet" } else { $RequestedInstallPath }
    $configDir = Join-Path $root "Config"
    $stateDir = Join-Path $root "State"
    $logsDir = Join-Path $root "Logs"
    $updatesDir = Join-Path $root "Updates"
    $trustDir = Join-Path $root "Trust"
    return [ordered]@{
        Root = $root
        Install = $install
        ConfigDir = $configDir
        ConfigPath = Join-Path $configDir "agent.config.json"
        LegacyConfigPath = Join-Path $install "agent.config.json"
        IdentityDir = Join-Path $root "Identity"
        IdentityPath = Join-Path (Join-Path $root "Identity") "agent.identity.json"
        StateDir = $stateDir
        StatePath = Join-Path $stateDir "agent.state.json"
        LegacyStatePath = Join-Path $install "agent-dotnet.state.json"
        PendingResultsPath = Join-Path $stateDir "pending-results"
        Trust = $trustDir
        TrustBundlePath = Join-Path $trustDir "release-public-keys.json"
        TrustBackups = Join-Path $trustDir "Backups"
        TrustDownloads = Join-Path $trustDir "Downloads"
        Logs = $logsDir
        AgentLog = Join-Path $logsDir "agent-dotnet.jsonl"
        InstallLog = Join-Path $logsDir "service-install.log"
        Packages = Join-Path $root "Packages"
        Cache = Join-Path $root "Cache"
        Updates = $updatesDir
        UpdatesDownloads = Join-Path $updatesDir "Downloads"
        UpdatesStaging = Join-Path $updatesDir "Staging"
        UpdatesBackup = Join-Path $updatesDir "Backup"
        UpdatesPending = Join-Path $updatesDir "Pending"
        UpdatesRunner = Join-Path $updatesDir "Runner"
        Diagnostics = Join-Path $root "Diagnostics"
    }
}

$script:NightOwlPaths = New-NightOwlPaths -RequestedInstallPath $InstallPath
$InstallPath = [string]$script:NightOwlPaths.Install
$script:UpdateMutex = $null
$script:UpdateMutexAcquired = $false
$script:Report = $null
$script:Operation = "install"
$script:ValidatedReleaseMetadata = $null
$script:DownloadedPackageMode = $false
$script:BinaryBackupPath = ""
$script:BinaryReplacementStarted = $false
$script:BinaryRollbackAttempted = $false
$script:LifecycleErrorCodes = @(
    "INSTALL_ADMIN_REQUIRED",
    "INSTALL_UPDATE_IN_PROGRESS",
    "INSTALL_DOWNLOAD_FAILED",
    "INSTALL_HASH_MISMATCH",
    "INSTALL_PACKAGE_INVALID",
    "INSTALL_SERVICE_CREATE_FAILED",
    "INSTALL_ENROLLMENT_FAILED",
    "INSTALL_HEALTHCHECK_FAILED",
    "INSTALL_BINARY_REPLACE_FAILED",
    "INSTALL_ACL_APPLY_FAILED",
    "REPAIR_UPDATE_IN_PROGRESS",
    "REPAIR_CONFIG_INVALID",
    "REPAIR_IDENTITY_INVALID",
    "REPAIR_IDENTITY_CONFLICT",
    "REPAIR_BINARY_MISSING",
    "REPAIR_BINARY_HASH_MISMATCH",
    "REPAIR_SERVICE_INVALID",
    "REPAIR_ACL_FAILED",
    "REPAIR_HEALTHCHECK_FAILED",
    "REPAIR_FORCE_RECOVERY_REQUIRED",
    "REINSTALL_UPDATE_IN_PROGRESS",
    "REINSTALL_IDENTITY_PRESERVED",
    "REINSTALL_REENROLLMENT_REQUIRED"
)

function Get-OperationName {
    $selected = @()
    if ($Install) { $selected += "install" }
    if ($Repair) { $selected += "repair" }
    if ($Reinstall) { $selected += "reinstall" }
    if ($selected.Count -gt 1) {
        throw "Use apenas um modo por execucao: -Install, -Repair ou -Reinstall."
    }
    if ($selected.Count -eq 0) { return "install" }
    return $selected[0]
}

function Get-OperationErrorCode([string]$Suffix) {
    switch ($script:Operation) {
        "repair" { return "REPAIR_$Suffix" }
        "reinstall" { return "REINSTALL_$Suffix" }
        default { return "INSTALL_$Suffix" }
    }
}

function New-OperationReport([string]$Operation) {
    return [ordered]@{
        operation = $Operation
        started_at = (Get-Date).ToUniversalTime().ToString("o")
        completed_at = $null
        status = "running"
        installed_version = ""
        previous_version = ""
        machine_id = ""
        identity_preserved = $false
        enrollment_performed = $false
        service_status = ""
        actions = New-Object System.Collections.ArrayList
        warnings = New-Object System.Collections.ArrayList
        rollback_performed = $false
        rollback_success = $false
        error_code = ""
        error_message = ""
    }
}

function Add-ReportAction([string]$Action, $Metadata = @{}) {
    if ($null -eq $script:Report) { return }
    [void]$script:Report.actions.Add([ordered]@{
        timestamp = (Get-Date).ToUniversalTime().ToString("o")
        action = $Action
        metadata = $Metadata
    })
}

function Add-ReportWarning([string]$Code, [string]$Message, $Metadata = @{}) {
    if ($null -eq $script:Report) { return }
    [void]$script:Report.warnings.Add([ordered]@{
        timestamp = (Get-Date).ToUniversalTime().ToString("o")
        code = $Code
        message = $Message
        metadata = $Metadata
    })
}

function Protect-SecretValue([string]$Value) {
    if ([string]::IsNullOrWhiteSpace($Value)) { return "" }
    if ($Value.Length -le 8) { return "***" }
    return ("{0}...{1}" -f $Value.Substring(0, 4), $Value.Substring($Value.Length - 4))
}

function Write-OperationReport([string]$Status, [string]$ErrorCode = "", [string]$ErrorMessage = "") {
    if ($null -eq $script:Report) { return }
    try {
        $script:Report.completed_at = (Get-Date).ToUniversalTime().ToString("o")
        $script:Report.status = $Status
        $script:Report.error_code = $ErrorCode
        $script:Report.error_message = $ErrorMessage
        $service = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
        if ($service) {
            $script:Report.service_status = [string]$service.Status
        }
        $diagDir = [string]$script:NightOwlPaths.Diagnostics
        New-Item -ItemType Directory -Force -Path $diagDir | Out-Null
        $stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMddHHmmss")
        $path = Join-Path $diagDir ("{0}-report-{1}.json" -f $script:Operation, $stamp)
        $reportJson = $script:Report | ConvertTo-Json -Depth 8
        foreach ($sensitive in @($EnrollmentToken, $AgentToken, $ManualValidationToken, $env:NIGHTOWL_INSTALLER_ENROLLMENT_TOKEN)) {
            if (-not [string]::IsNullOrWhiteSpace($sensitive)) { $reportJson = $reportJson.Replace($sensitive, '[REDACTED]') }
        }
        $reportJson = $reportJson -replace '(?i)(deploy_|enroll_|rmm_live_)[A-Za-z0-9_-]+', '[REDACTED]'
        $reportJson | Set-Content -Path $path -Encoding UTF8
        Write-InstallLog "operation.report.written" "Relatorio da operacao gravado." @{ operation = $script:Operation; path = $path; status = $Status; error_code = $ErrorCode }
        if ($NonInteractive -and $env:NIGHTOWL_INSTALLER_SILENT -ne '1') {
            $reportJson
        }
    }
    catch {
        Write-InstallLog "operation.report.failed" "Falha ao gravar relatorio." @{ operation = $script:Operation; error = $_.Exception.Message }
    }
}

function Write-Step($Status, $Message) {
    if ($env:NIGHTOWL_INSTALLER_SILENT -eq '1') {
        $safeMessage = if ($Message -match '(?i)https?://|token|secret|password|bearer|deploy_|enroll_|rmm_live_') { '[redacted]' } else { [string]$Message }
        if ($safeMessage.Length -gt 256) { $safeMessage = $safeMessage.Substring(0, 256) }
        Write-InstallLog 'operation.step' 'Etapa do instalador.' @{ status = [string]$Status; detail = $safeMessage }
    } else { Write-Host ("[{0}] {1}" -f $Status, $Message) }
}

# Kept in both standalone lifecycle scripts: bootstrap/uninstall cannot depend on installed DLLs.
function Write-NightOwlBoundedLog([string]$Path, [string]$Json, [long]$MaxBytes = 10485760,
    [int]$Archives = 5, [int]$MaxRecordBytes = 65536) {
    if ($MaxBytes -lt 256 -or $Archives -lt 1 -or $Archives -gt 20 -or
        $MaxRecordBytes -lt 128 -or $MaxRecordBytes -gt $MaxBytes) { throw 'Invalid log limits' }
    $Path = [IO.Path]::GetFullPath($Path)
    $directory = [IO.Path]::GetDirectoryName($Path)
    $current = New-Object IO.DirectoryInfo($directory)
    while ($null -ne $current) {
        if ($current.Exists -and ($current.Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Log reparse path rejected' }
        $current = $current.Parent
    }
    [IO.Directory]::CreateDirectory($directory) | Out-Null
    $owned = @($Path, ($Path + '.lock')) + @(1..$Archives | ForEach-Object { $Path + '.' + $_ })
    foreach ($file in $owned) {
        if ([IO.File]::Exists($file) -and ([IO.File]::GetAttributes($file) -band [IO.FileAttributes]::ReparsePoint)) { throw 'Log reparse file rejected' }
    }
    # Existing lifecycle callers supply structured records. Redact known credential fields
    # and bearer values before writing or calculating the record size.
    $Json = [regex]::Replace($Json, '(?i)("[^"\\]*(?:token|password|secret|authorization|cookie|api_key)[^"\\]*"\s*:\s*)"(?:\\.|[^"\\])*"', '$1"[REDACTED]"')
    $Json = [regex]::Replace($Json, '(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{12,}', '$1[REDACTED]')
    $Json = [regex]::Replace($Json, '(?i)((?:agentToken|agent_token|token|password|secret|api_key|apikey|cookie)=)[^&\s"\\]+', '$1[REDACTED]')
    $Json = [regex]::Replace($Json, '(https?://[^\s?"\\]+)\?[^\s"\\]*', '$1')
    $Json = ($Json | ConvertFrom-Json | ConvertTo-Json -Depth 8 -Compress)
    $encoding = New-Object Text.UTF8Encoding($false)
    if ($encoding.GetByteCount($Json) + 1 -gt $MaxRecordBytes) { $Json = '{"event_type":"log.record_omitted","reason":"record_limit"}' }
    $bytes = $encoding.GetBytes($Json + "`n")
    $lease = $null
    $output = $null
    try {
        for ($attempt = 0; $null -eq $lease; $attempt++) {
            try { $lease = [IO.File]::Open(($Path + '.lock'), [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None) }
            catch [IO.IOException] { if ($attempt -ge 40) { throw }; Start-Sleep -Milliseconds 10 }
        }
        foreach ($i in 1..$Archives) {
            $archive = $Path + '.' + $i
            if ([IO.File]::Exists($archive) -and [IO.File]::GetLastWriteTimeUtc($archive) -lt [datetime]::UtcNow.AddDays(-30)) { [IO.File]::Delete($archive) }
        }
        $length = 0
        $separatePartial = $false
        if ([IO.File]::Exists($Path)) {
            $reader = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, ([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
            try {
                $length = $reader.Length
                if ($length -gt 0) { $reader.Position = $length - 1; $separatePartial = $reader.ReadByte() -ne 10 }
            }
            finally { $reader.Dispose() }
        }
        if ($length -gt ($MaxBytes - $bytes.Length - [int]$separatePartial)) {
            [IO.File]::Delete(($Path + '.' + $Archives))
            for ($i = $Archives - 1; $i -ge 1; $i--) {
                if ([IO.File]::Exists(($Path + '.' + $i))) { [IO.File]::Move(($Path + '.' + $i), ($Path + '.' + ($i + 1))) }
            }
            [IO.File]::Move($Path, ($Path + '.1'))
            $separatePartial = $false
        }
        $share = [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete
        $output = [IO.File]::Open($Path, [IO.FileMode]::Append, [IO.FileAccess]::Write, $share)
        if ($separatePartial) { $output.WriteByte(10) }
        $output.Write($bytes, 0, $bytes.Length)
    }
    finally {
        if ($null -ne $output) { $output.Dispose() }
        if ($null -ne $lease) { $lease.Dispose() }
    }
}

function Write-InstallLog($EventType, $Message, $Metadata = @{}) {
    try {
        $logDir = [string]$script:NightOwlPaths.Logs
        New-Item -ItemType Directory -Force -Path $logDir | Out-Null
        $entry = [ordered]@{
            timestamp = (Get-Date).ToUniversalTime().ToString("o")
            event_type = $EventType
            message = $Message
            metadata = $Metadata
        }
        $json = $entry | ConvertTo-Json -Depth 6 -Compress
        foreach ($sensitive in @($EnrollmentToken, $AgentToken, $ManualValidationToken, $env:NIGHTOWL_INSTALLER_ENROLLMENT_TOKEN)) {
            if (-not [string]::IsNullOrWhiteSpace($sensitive)) { $json = $json.Replace($sensitive, '[REDACTED]') }
        }
        $json = $json -replace '(?i)(deploy_|enroll_|rmm_live_)[A-Za-z0-9_-]+', '[REDACTED]'
        Write-NightOwlBoundedLog -Path ([string]$script:NightOwlPaths.InstallLog) -Json $json
    }
    catch {}
}

function Assert-Elevated {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw "INSTALL_ADMIN_REQUIRED: Execute este instalador em um PowerShell como Administrador."
    }
}

function Acquire-UpdaterLockOrThrow {
    try {
        try {
            $script:UpdateMutex = New-Object System.Threading.Mutex($false, "Global\NightOwl.Agent.Update")
        }
        catch {
            $script:UpdateMutex = New-Object System.Threading.Mutex($false, "NightOwl.Agent.Update")
        }
        $script:UpdateMutexAcquired = $script:UpdateMutex.WaitOne([TimeSpan]::Zero)
        if (-not $script:UpdateMutexAcquired) {
            throw (Get-OperationErrorCode "UPDATE_IN_PROGRESS")
        }
        Add-ReportAction "updater.lock.acquired"
        Write-InstallLog "operation.update_lock.acquired" "Lock global do updater adquirido." @{ operation = $script:Operation }
    }
    catch {
        if ($_.Exception.Message -like "*UPDATE_IN_PROGRESS*") { throw }
        throw ("{0}: nao foi possivel adquirir lock global do updater. {1}" -f (Get-OperationErrorCode "UPDATE_IN_PROGRESS"), $_.Exception.Message)
    }
}

function Release-UpdaterLock {
    if ($script:UpdateMutexAcquired -and $script:UpdateMutex) {
        try { $script:UpdateMutex.ReleaseMutex() | Out-Null } catch {}
        $script:UpdateMutexAcquired = $false
    }
    if ($script:UpdateMutex) {
        try { $script:UpdateMutex.Dispose() } catch {}
        $script:UpdateMutex = $null
    }
}

function Get-UpdateStateInfo {
    $path = Join-Path ([string]$script:NightOwlPaths.StateDir) "update-state.json"
    if (-not (Test-Path $path)) { return $null }
    $state = Read-JsonFile $path
    if ($null -eq $state) {
        Add-ReportWarning "UPDATE_STATE_INVALID" "update-state.json existe, mas nao foi possivel ler JSON." @{ path = $path }
        Write-InstallLog "operation.update_state.invalid" "update-state.json invalido preservado." @{ operation = $script:Operation; path = $path }
        return [pscustomobject]@{ status = "invalid"; current_stage = "invalid"; update_id = ""; job_id = "" }
    }
    return $state
}

function Assert-NoActiveUpdate {
    $runningUpdater = Get-Process -Name "NightOwl.Agent.Updater" -ErrorAction SilentlyContinue | Where-Object { $_.Id -ne $PID }
    if ($runningUpdater) {
        $code = Get-OperationErrorCode "UPDATE_IN_PROGRESS"
        Write-InstallLog "operation.blocked.update_process" "Updater em execucao; operacao bloqueada." @{ operation = $script:Operation; process_count = @($runningUpdater).Count; error_code = $code }
        throw "${code}: NightOwl.Agent.Updater.exe esta em execucao."
    }

    $state = Get-UpdateStateInfo
    if ($null -eq $state) { return }

    $stage = [string]$state.current_stage
    $status = [string]$state.status
    $activeStages = @(
        "downloading", "validating", "staging", "creating_backup", "stopping_service",
        "replacing_files", "starting_service", "waiting_health_check",
        "rollback_required", "rollback_starting", "rollback_restoring_files",
        "rollback_stopping_service", "rollback_starting_service", "rollback_waiting_health_check"
    )
    if (($status -ieq "running") -or ($activeStages -contains $stage)) {
        $code = Get-OperationErrorCode "UPDATE_IN_PROGRESS"
        Write-InstallLog "operation.blocked.update_active" "Update ou rollback ativo; operacao bloqueada." @{ operation = $script:Operation; update_id = $state.update_id; job_id = $state.job_id; stage = $stage; status = $status; error_code = $code }
        throw "${code}: update/rollback ativo ($stage). Nao modificando binarios."
    }

    $rollbackRequired = $false
    try { $rollbackRequired = [bool]$state.rollback_required } catch {}
    if (($stage -ieq "rollback_failed" -or $rollbackRequired) -and $script:Operation -in @("repair", "reinstall") -and -not $ForceRecovery) {
        Write-InstallLog "operation.blocked.force_recovery_required" "Estado de rollback exige ForceRecovery." @{ operation = $script:Operation; update_id = $state.update_id; job_id = $state.job_id; stage = $stage; rollback_required = $rollbackRequired }
        throw "REPAIR_FORCE_RECOVERY_REQUIRED: estado de rollback detectado. Use -ForceRecovery -Force somente em recuperacao manual."
    }

    Add-ReportAction "update-state.preserved" @{ stage = $stage; status = $status; update_id = [string]$state.update_id }
}

function Assert-ForceRecoveryAllowed {
    if (-not $ForceRecovery) { return }
    if (-not $Force -and -not $NonInteractive) {
        $answer = Read-Host "ForceRecovery preserva evidencias do updater e corrige binarios sem alterar update-state. Digite NIGHTOWL para continuar"
        if ($answer -ne "NIGHTOWL") {
            throw "REPAIR_FORCE_RECOVERY_REQUIRED: confirmacao de ForceRecovery cancelada."
        }
    }
    elseif ($NonInteractive -and -not $Force) {
        throw "REPAIR_FORCE_RECOVERY_REQUIRED: use -Force junto com -NonInteractive para ForceRecovery."
    }
    Add-ReportWarning "FORCE_RECOVERY" "ForceRecovery habilitado para recuperacao manual." @{ operation = $script:Operation }
    Write-InstallLog "operation.force_recovery.enabled" "ForceRecovery habilitado." @{ operation = $script:Operation }
}

function Set-NightOwlSecureAcl([string[]]$Paths, [switch]$AllowUsersRead) {
    foreach ($path in $Paths) {
        try {
            if (-not (Test-Path -LiteralPath $path -ErrorAction Stop)) { continue }
            $acl = Get-Acl -LiteralPath $path -ErrorAction Stop
            # Build the complete protected DACL in memory before its single persistent write.
            $acl.SetAccessRuleProtection($true, $false)
            foreach ($rule in @($acl.GetAccessRules($true, $false, [Security.Principal.SecurityIdentifier]))) {
                $acl.RemoveAccessRuleSpecific($rule)
            }
            $inheritance = [Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
            $propagation = [Security.AccessControl.PropagationFlags]::None
            $allow = [Security.AccessControl.AccessControlType]::Allow
            foreach ($sid in @('S-1-5-18', 'S-1-5-32-544')) {
                $identity = New-Object Security.Principal.SecurityIdentifier($sid)
                $rule = New-Object Security.AccessControl.FileSystemAccessRule($identity,
                    [Security.AccessControl.FileSystemRights]::FullControl, $inheritance, $propagation, $allow)
                $acl.AddAccessRule($rule)
            }
            if ($AllowUsersRead) {
                $identity = New-Object Security.Principal.SecurityIdentifier('S-1-5-32-545')
                $rule = New-Object Security.AccessControl.FileSystemAccessRule($identity,
                    [Security.AccessControl.FileSystemRights]::ReadAndExecute, $inheritance, $propagation, $allow)
                $acl.AddAccessRule($rule)
            }
            Set-Acl -LiteralPath $path -AclObject $acl -ErrorAction Stop
        }
        catch {
            throw "INSTALL_ACL_APPLY_FAILED: nao foi possivel aplicar a ACL segura."
        }
        Write-InstallLog "path.acl.applied" "ACL segura aplicada." @{ path = $path }
    }
}

function Normalize-ServerUrl([string]$Url) {
    $value = ($Url.Trim()).TrimEnd("/")
    if ($value.EndsWith("/api/agent/heartbeat")) {
        return $value.Substring(0, $value.Length - "/api/agent/heartbeat".Length).TrimEnd("/")
    }
    return $value
}

function Join-AgentUrl([string]$Base, [string]$Path) {
    return ("{0}/{1}" -f $Base.TrimEnd("/"), $Path.TrimStart("/"))
}

function Get-PackageUrl([string]$Base, [string]$ExplicitPackageUrl) {
    if (-not [string]::IsNullOrWhiteSpace($ExplicitPackageUrl)) {
        return $ExplicitPackageUrl.Trim()
    }
    return Join-AgentUrl $Base "/downloads/nightowl-agent/NightOwl.Agent.Windows.zip"
}

function Get-UrlDirectory([string]$Url) {
    $idx = $Url.LastIndexOf("/")
    if ($idx -lt 0) { return $Url }
    return $Url.Substring(0, $idx)
}

function Enable-InsecureTlsForLab {
    if (-not $AllowInsecureTls) { return }
    Write-Step "WARN" "AllowInsecureTls ativo. Use apenas em laboratorio; producao deve usar certificado publico confiavel."
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    [Net.ServicePointManager]::ServerCertificateValidationCallback = { $true }
}

function Get-FileSha256([string]$Path) {
    return (Get-FileHash -Algorithm SHA256 -Path $Path).Hash.ToLowerInvariant()
}

function Get-ChecksumFromManifest($Manifest, [string]$FileName) {
    if ($null -eq $Manifest) { return "" }
    if ($Manifest.PSObject.Properties.Name -contains $FileName) {
        return [string]$Manifest.$FileName
    }
    if ($Manifest.PSObject.Properties.Name -contains "files") {
        foreach ($item in @($Manifest.files)) {
            if ($item.name -eq $FileName -or $item.file -eq $FileName) {
                return [string]($item.sha256)
            }
        }
    }
    return ""
}

function New-ReleaseMetadataFromPackage($Manifest, $AgentVersionFile, [string]$PackageSha256, [long]$PackageSize) {
    $version = Get-JsonProperty $Manifest @("version")
    if ([string]::IsNullOrWhiteSpace($version)) {
        $version = Get-JsonProperty $AgentVersionFile @("version")
    }
    $channel = Get-JsonProperty $Manifest @("channel", "initial_channel")
    if ([string]::IsNullOrWhiteSpace($channel)) {
        $channel = Get-JsonProperty $AgentVersionFile @("channel")
    }
    $buildId = Get-JsonProperty $Manifest @("build_id", "buildId")
    if ([string]::IsNullOrWhiteSpace($buildId)) {
        $buildId = Get-JsonProperty $AgentVersionFile @("build_id", "buildId")
    }
    $gitCommit = Get-JsonProperty $Manifest @("git_commit", "gitCommit")
    if ([string]::IsNullOrWhiteSpace($gitCommit)) {
        $gitCommit = Get-JsonProperty $AgentVersionFile @("git_commit", "gitCommit")
    }
    $releaseId = Get-JsonProperty $Manifest @("release_id", "releaseId")
    if ([string]::IsNullOrWhiteSpace($releaseId)) {
        $releaseId = Get-JsonProperty $AgentVersionFile @("release_id", "releaseId")
    }
    return [pscustomobject]@{
        version = [string]$version
        channel = [string]$channel
        packageSha256 = [string]$PackageSha256
        packageSize = [long]$PackageSize
        releaseId = [string]$releaseId
        buildId = [string]$buildId
        gitCommit = [string]$gitCommit
        source = "validated-release"
    }
}

function Assert-ExpectedReleaseMetadata($Metadata) {
    if ($null -eq $Metadata) {
        throw "INSTALL_RELEASE_METADATA_MISSING: metadata da release validada ausente."
    }
    if ([string]::IsNullOrWhiteSpace([string]$Metadata.version)) {
        throw "INSTALL_RELEASE_METADATA_INVALID: versao da release ausente."
    }
    if ([string]::IsNullOrWhiteSpace([string]$Metadata.channel)) {
        throw "INSTALL_RELEASE_METADATA_INVALID: canal da release ausente."
    }
    if ([string]::IsNullOrWhiteSpace([string]$Metadata.packageSha256)) {
        throw "INSTALL_RELEASE_METADATA_INVALID: SHA256 do pacote ausente."
    }
    if (-not [string]::IsNullOrWhiteSpace($ExpectedVersion) -and [string]$Metadata.version -ne $ExpectedVersion) {
        throw "INSTALL_RELEASE_METADATA_MISMATCH: version esperada $ExpectedVersion, obtida $($Metadata.version)."
    }
    if (-not [string]::IsNullOrWhiteSpace($ExpectedChannel) -and [string]$Metadata.channel -ne $ExpectedChannel) {
        throw "INSTALL_RELEASE_METADATA_MISMATCH: channel esperado $ExpectedChannel, obtido $($Metadata.channel)."
    }
    if (-not [string]::IsNullOrWhiteSpace($ExpectedPackageSha256) -and ([string]$Metadata.packageSha256).ToLowerInvariant() -ne $ExpectedPackageSha256.ToLowerInvariant()) {
        throw "INSTALL_RELEASE_METADATA_MISMATCH: packageSha256 divergente da release pinada."
    }
    if (-not [string]::IsNullOrWhiteSpace($ExpectedReleaseId) -and -not [string]::IsNullOrWhiteSpace([string]$Metadata.releaseId) -and [string]$Metadata.releaseId -ne $ExpectedReleaseId) {
        throw "INSTALL_RELEASE_METADATA_MISMATCH: release_id divergente da release pinada."
    }
    if (-not [string]::IsNullOrWhiteSpace($ExpectedGitCommit) -and -not [string]::IsNullOrWhiteSpace([string]$Metadata.gitCommit) -and [string]$Metadata.gitCommit -ne $ExpectedGitCommit) {
        throw "INSTALL_RELEASE_METADATA_MISMATCH: git_commit divergente da release pinada."
    }
}

function Resolve-InstallerReleaseMetadata([string]$SourcePath) {
    if ($null -ne $script:ValidatedReleaseMetadata) {
        return $script:ValidatedReleaseMetadata
    }
    $agentVersionFile = Read-JsonFile (Join-Path $SourcePath "agent.version.json")
    $packageSha = Get-JsonProperty $agentVersionFile @("packageSha256", "package_sha256", "sha256")
    if ([string]::IsNullOrWhiteSpace($packageSha) -and -not [string]::IsNullOrWhiteSpace($ExpectedPackageSha256)) {
        $packageSha = $ExpectedPackageSha256
    }
    if ([string]::IsNullOrWhiteSpace($packageSha) -and -not $script:DownloadedPackageMode) {
        $packageSha = "local-package"
    }
    $metadata = New-ReleaseMetadataFromPackage -Manifest $null -AgentVersionFile $agentVersionFile -PackageSha256 $packageSha -PackageSize 0
    $metadata.source = "package-version-file"
    Assert-ExpectedReleaseMetadata $metadata
    return $metadata
}

function Download-AgentPackage([string]$Url, [string]$WorkDir) {
    Enable-InsecureTlsForLab
    $script:DownloadedPackageMode = $true
    if (-not $AllowInsecureTls -and -not $Url.StartsWith("https://", [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "INSTALL_PACKAGE_INSECURE_URL: download de pacote exige HTTPS."
    }
    New-Item -ItemType Directory -Force -Path $WorkDir | Out-Null
    $cacheMutex = $null
    $cacheLocked = $false
    $cacheFile = $null
    $cacheHit = $false
    try {
    if ($ExpectedPackageSha256 -match '^[a-fA-F0-9]{64}$') {
        $cacheMutex = New-Object System.Threading.Mutex($false, 'Global\NightOwlInstallerPackageCache')
        try { $cacheLocked = $cacheMutex.WaitOne(120000) } catch [System.Threading.AbandonedMutexException] { $cacheLocked = $true }
        if (-not $cacheLocked) { throw 'INSTALL_PACKAGE_CACHE_LOCK_TIMEOUT' }
        $cacheFile = Join-Path ([string]$script:NightOwlPaths.Cache) ('installer-' + $ExpectedPackageSha256.ToLowerInvariant() + '.zip')
    }
    $zipPath = Join-Path $WorkDir "NightOwl.Agent.Windows.zip"
    if ($cacheFile -and (Test-Path -LiteralPath $cacheFile -PathType Leaf) -and (Get-FileSha256 $cacheFile) -eq $ExpectedPackageSha256.ToLowerInvariant()) {
        Copy-Item -LiteralPath $cacheFile -Destination $zipPath
        $cacheHit = $true
        Write-Step "OK" "Pacote encontrado no cache; validacao completa sera executada"
    } else {
        Write-Step "OK" ("Baixando pacote: {0}" -f $Url)
        Invoke-WebRequest -Uri $Url -OutFile $zipPath -UseBasicParsing -TimeoutSec 120
    }
    if (-not (Test-Path $zipPath) -or (Get-Item $zipPath).Length -le 0) {
        throw "Download do pacote falhou ou retornou arquivo vazio."
    }

    $baseUrl = Get-UrlDirectory $Url
    $checksumsPath = Join-Path $WorkDir "checksums.json"
    $manifestPath = Join-Path $WorkDir "release-manifest.json"
    $signaturePath = Join-Path $WorkDir "release-manifest.sig"
    $releaseBundledTrustPath = Join-Path $WorkDir "release-public-keys.downloaded.json"
    Invoke-WebRequest -Uri ($baseUrl + "/checksums.json") -OutFile $checksumsPath -UseBasicParsing -TimeoutSec 30
    Invoke-WebRequest -Uri ($baseUrl + "/release-manifest.json") -OutFile $manifestPath -UseBasicParsing -TimeoutSec 30
    Invoke-WebRequest -Uri ($baseUrl + "/release-manifest.sig") -OutFile $signaturePath -UseBasicParsing -TimeoutSec 30
    if ($AllowReleaseBundledTrustForLab) {
        Invoke-WebRequest -Uri ($baseUrl + "/release-public-keys.json") -OutFile $releaseBundledTrustPath -UseBasicParsing -TimeoutSec 30
        Write-Step "WARN" "LAB INSEGURO: usando release-public-keys.json baixado da propria release."
    }

    $checksums = Read-JsonFile $checksumsPath
    $expected = Get-ChecksumFromManifest $checksums "NightOwl.Agent.Windows.zip"
    if ([string]::IsNullOrWhiteSpace($expected)) {
        throw "INSTALL_CHECKSUM_MISSING: checksums.json sem SHA256 do ZIP."
    }
    $actual = Get-FileSha256 $zipPath
    if ($actual -ne $expected.ToLowerInvariant()) {
        throw "INSTALL_CHECKSUM_INVALID: Checksum invalido para NightOwl.Agent.Windows.zip. Esperado $expected, obtido $actual."
    }
    Write-Step "OK" "Checksum do pacote validado"

    $extractPath = Join-Path $WorkDir "extracted"
    if (Test-Path $extractPath) { Remove-Item -Path $extractPath -Recurse -Force }
    Expand-Archive -Path $zipPath -DestinationPath $extractPath -Force
    Assert-RequiredPackageFiles -SourceDir $extractPath -RequireTrust
    $trustedKeysPath = Resolve-TrustedPublicKeysForInstaller -ReleaseBundledTrustPath $releaseBundledTrustPath
    $script:ValidatedReleaseMetadata = Assert-DownloadedPackageTrust -ExtractPath $extractPath -ZipPath $zipPath -ManifestPath $manifestPath -SignaturePath $signaturePath -TrustedKeysPath $trustedKeysPath
    if ($cacheFile -and -not $cacheHit) {
        $cacheCandidate = $cacheFile + '.' + [guid]::NewGuid().ToString('N') + '.partial'
        $cacheBackup = $cacheCandidate + '.backup'
        try {
            Copy-Item -LiteralPath $zipPath -Destination $cacheCandidate
            if ((Get-FileSha256 $cacheCandidate) -ne $ExpectedPackageSha256.ToLowerInvariant()) { throw 'INSTALL_PACKAGE_CACHE_INVALID' }
            if (Test-Path -LiteralPath $cacheFile) { [IO.File]::Replace($cacheCandidate, $cacheFile, $cacheBackup) }
            else { [IO.File]::Move($cacheCandidate, $cacheFile) }
        } finally { foreach ($temporary in @($cacheCandidate, $cacheBackup)) { if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary -Force -ErrorAction SilentlyContinue } } }
    }
    $exe = Get-ChildItem -Path $extractPath -Filter "NightOwl.Agent.Windows.exe" -Recurse | Select-Object -First 1
    if (-not $exe) {
        throw "Pacote extraido sem NightOwl.Agent.Windows.exe."
    }
    return $exe.DirectoryName
    } finally {
        if ($cacheLocked) { $cacheMutex.ReleaseMutex() }
        if ($cacheMutex) { $cacheMutex.Dispose() }
    }
}

function Resolve-TrustedPublicKeysForInstaller([string]$ReleaseBundledTrustPath) {
    if (-not [string]::IsNullOrWhiteSpace($TrustedPublicKeysPath)) {
        if (-not (Test-Path $TrustedPublicKeysPath)) {
            throw "INSTALL_TRUST_BOOTSTRAP_MISSING: TrustedPublicKeysPath nao encontrado."
        }
        Write-Step "OK" "Usando bundle de chaves publicas provisionado explicitamente."
        return $TrustedPublicKeysPath
    }

    $localTrust = [string]$script:NightOwlPaths.TrustBundlePath
    if (Test-Path $localTrust) {
        Write-Step "OK" "Usando bundle de chaves publicas ja instalado localmente."
        return $localTrust
    }

    if ($AllowReleaseBundledTrustForLab) {
        if (-not (Test-Path $ReleaseBundledTrustPath)) {
            throw "INSTALL_TRUST_BOOTSTRAP_MISSING: bundle da release nao foi baixado para modo lab."
        }
        Write-Step "WARN" "LAB INSEGURO: release-public-keys.json da propria release foi aceito por flag explicita."
        return $ReleaseBundledTrustPath
    }

    throw "INSTALL_TRUST_BOOTSTRAP_REQUIRED: instalacao por download exige trust local valido em C:\ProgramData\NightOwl\Trust ou -TrustedPublicKeysPath provisionado por canal confiavel."
}

function Assert-RsaPublicXmlHasNoPrivateParameters([string]$Xml, [string]$KeyId) {
    foreach ($privateElement in @("P", "Q", "DP", "DQ", "InverseQ", "D")) {
        if ($Xml -match ("<{0}>" -f [regex]::Escape($privateElement))) {
            throw "INSTALL_SIGNING_KEY_INVALID: chave publica $KeyId contem parametro privado $privateElement."
        }
    }
}

function New-RsaPssPublicKeyFromXmlText([string]$Xml, [string]$KeyId) {
    Assert-RsaPublicXmlHasNoPrivateParameters -Xml $Xml -KeyId $KeyId
    $legacyProvider = $null
    try {
        $legacyProvider = New-Object System.Security.Cryptography.RSACryptoServiceProvider
        $legacyProvider.PersistKeyInCsp = $false
        $legacyProvider.FromXmlString($Xml)
        $parameters = $legacyProvider.ExportParameters($false)
    }
    finally {
        if ($null -ne $legacyProvider) {
            $legacyProvider.PersistKeyInCsp = $false
            $legacyProvider.Clear()
            $legacyProvider.Dispose()
        }
    }
    $rsa = New-Object System.Security.Cryptography.RSACng
    $rsa.ImportParameters($parameters)
    return $rsa
}

function Get-TrustedReleaseKey([string]$TrustedKeysPath, [string]$KeyId) {
    if (-not (Test-Path $TrustedKeysPath)) {
        throw "INSTALL_TRUSTED_KEYS_MISSING: release-public-keys.json confiavel ausente."
    }
    $trusted = Read-JsonFile $TrustedKeysPath
    foreach ($key in @($trusted.keys)) {
        if ([string]$key.key_id -eq $KeyId) {
            if ([string]$key.algorithm -ne "RSA-PSS-SHA256") { throw "INSTALL_SIGNING_KEY_INVALID: algoritmo invalido para $KeyId." }
            if ([string]$key.status -ne "active") { throw "INSTALL_SIGNING_KEY_REVOKED: chave $KeyId nao esta ativa." }
            return [string]$key.public_key_xml
        }
    }
    throw "INSTALL_SIGNING_KEY_UNKNOWN: chave $KeyId nao encontrada no bundle confiavel."
}

function Assert-DownloadedPackageTrust([string]$ExtractPath, [string]$ZipPath, [string]$ManifestPath, [string]$SignaturePath, [string]$TrustedKeysPath) {
    if (-not (Test-Path $ManifestPath)) { throw "INSTALL_MANIFEST_MISSING: release-manifest.json ausente." }
    if (-not (Test-Path $SignaturePath)) { throw "INSTALL_SIGNATURE_MISSING: release-manifest.sig ausente." }
    $manifest = Read-JsonFile $ManifestPath
    $keyId = [string]$manifest.key_id
    if ([string]::IsNullOrWhiteSpace($keyId)) { throw "INSTALL_SIGNATURE_KEY_MISSING: manifest sem key_id." }
    $package = $manifest.package
    if ($null -eq $package) { throw "INSTALL_MANIFEST_INVALID: manifest sem package." }
    $zipSha = Get-FileSha256 $ZipPath
    $zipSize = (Get-Item $ZipPath).Length
    if (([string]$package.sha256).ToLowerInvariant() -ne $zipSha) { throw "INSTALL_MANIFEST_PACKAGE_HASH_INVALID: SHA do pacote diverge do manifesto." }
    if ([long]$package.size -ne $zipSize) { throw "INSTALL_MANIFEST_PACKAGE_SIZE_INVALID: tamanho do pacote diverge do manifesto." }
    foreach ($entry in @($manifest.required_zip_entries)) {
        if (-not [string]::IsNullOrWhiteSpace([string]$entry) -and -not (Test-Path (Join-Path $ExtractPath ([string]$entry)))) {
            throw "INSTALL_PACKAGE_INVALID: pacote sem arquivo obrigatorio $entry"
        }
    }
    $publicXml = Get-TrustedReleaseKey -TrustedKeysPath $TrustedKeysPath -KeyId $keyId
    $rsa = New-RsaPssPublicKeyFromXmlText -Xml $publicXml -KeyId $keyId
    try {
        $manifestBytes = [System.IO.File]::ReadAllBytes($ManifestPath)
        $signatureBytes = [Convert]::FromBase64String((Get-Content -Raw -Path $SignaturePath).Trim())
        $valid = $rsa.VerifyData(
            $manifestBytes,
            $signatureBytes,
            [System.Security.Cryptography.HashAlgorithmName]::SHA256,
            [System.Security.Cryptography.RSASignaturePadding]::Pss
        )
        if (-not $valid) { throw "INSTALL_SIGNATURE_INVALID: assinatura RSA-PSS invalida." }
    }
    finally {
        $rsa.Dispose()
    }
    $agentVersionFile = Read-JsonFile (Join-Path $ExtractPath "agent.version.json")
    $metadata = New-ReleaseMetadataFromPackage -Manifest $manifest -AgentVersionFile $agentVersionFile -PackageSha256 $zipSha -PackageSize $zipSize
    Assert-ExpectedReleaseMetadata $metadata
    Write-Step "OK" "Manifesto e assinatura do pacote validados"
    return $metadata
}

function Read-JsonFile([string]$Path) {
    if (-not (Test-Path $Path)) { return $null }
    try {
        return Get-Content -Path $Path -Raw | ConvertFrom-Json
    }
    catch {
        return $null
    }
}

function Test-JsonFile([string]$Path) {
    if (-not (Test-Path $Path)) { return $true }
    try {
        Get-Content -Path $Path -Raw | ConvertFrom-Json | Out-Null
        return $true
    }
    catch {
        return $false
    }
}

function Preserve-File([string]$Path, [string]$Reason) {
    if (-not (Test-Path $Path)) { return "" }
    $stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMddHHmmss")
    $destination = "$Path.preserved-$stamp"
    Copy-Item -Path $Path -Destination $destination -Force
    Write-InstallLog "file.preserved" "Arquivo preservado antes de correcao." @{ path = $Path; preserved = $destination; reason = $Reason }
    Add-ReportWarning "FILE_PRESERVED" "Arquivo preservado antes de correcao." @{ path = $Path; preserved = $destination; reason = $Reason }
    return $destination
}

function Repair-JsonFileIfInvalid([string]$Path, [string]$ErrorCode) {
    if ((Test-Path $Path) -and -not (Test-JsonFile $Path)) {
        Preserve-File -Path $Path -Reason $ErrorCode | Out-Null
        Rename-Item -Path $Path -NewName ([System.IO.Path]::GetFileName($Path) + ".invalid") -Force
        Write-InstallLog "json.invalid.preserved" "JSON invalido preservado e removido do caminho ativo." @{ path = $Path; error_code = $ErrorCode }
        Add-ReportWarning $ErrorCode "JSON invalido preservado; sera recriado se houver fonte confiavel." @{ path = $Path }
    }
}

function Get-JsonProperty($Object, [string[]]$Names) {
    if ($null -eq $Object) { return "" }
    foreach ($name in $Names) {
        if ($Object.PSObject.Properties.Name -contains $name) {
            $value = $Object.$name
            if ($null -ne $value -and -not [string]::IsNullOrWhiteSpace([string]$value)) {
                return [string]$value
            }
        }
    }
    return ""
}

function Test-MachineId([string]$Value) {
    if ([string]::IsNullOrWhiteSpace($Value)) { return $false }
    if ($Value -ieq $env:COMPUTERNAME) { return $false }
    if ($Value -ieq "HOSTNAME" -or $Value -ieq "MACHINE_ID") { return $false }
    return $true
}

function Resolve-MachineId([string]$ConfigPath, [string]$StatePath) {
    $existingConfig = Read-JsonFile $ConfigPath
    $configMachineId = Get-JsonProperty $existingConfig @("machineId", "machine_id", "MachineId")
    if (Test-MachineId $configMachineId) {
        return @{ Value = $configMachineId; Source = "config" }
    }

    $candidates = @(
        @{ Path = $StatePath; Source = "dotnet_state" },
        @{ Path = (Join-Path ([string]$script:NightOwlPaths.Root) "Agent\agent.state.json"); Source = "powershell_state" },
        @{ Path = "C:\RMM\agent.state.json"; Source = "legacy_rmm_state" }
    )
    foreach ($candidate in $candidates) {
        $state = Read-JsonFile $candidate.Path
        $stateMachineId = Get-JsonProperty $state @("machine_id", "machineId", "MachineId", "agent_id", "agentId")
        if (Test-MachineId $stateMachineId) {
            return @{ Value = $stateMachineId; Source = $candidate.Source }
        }
    }

    try {
        $machineGuid = (Get-ItemProperty -Path "HKLM:\SOFTWARE\Microsoft\Cryptography" -Name MachineGuid -ErrorAction Stop).MachineGuid
        if (Test-MachineId $machineGuid) {
            return @{ Value = $machineGuid; Source = "machine_guid" }
        }
    }
    catch {}

    return @{ Value = ([guid]::NewGuid().ToString()); Source = "generated" }
}

function Get-ComputerInfoLite {
    $cs = Get-CimInstance Win32_ComputerSystem -ErrorAction SilentlyContinue
    $bios = Get-CimInstance Win32_BIOS -ErrorAction SilentlyContinue
    $os = Get-CimInstance Win32_OperatingSystem -ErrorAction SilentlyContinue
    return @{
        Hostname = $env:COMPUTERNAME.ToUpperInvariant()
        Domain = if ($cs.PartOfDomain) { ([string]$cs.Domain).ToLowerInvariant() } else { "" }
        SerialNumber = if ($bios.SerialNumber) { [string]$bios.SerialNumber } else { "" }
        OsName = if ($os.Caption) { [string]$os.Caption } else { "" }
    }
}

function Get-WebErrorPayload($ErrorRecord) {
    $responseText = ""
    try {
        $response = $ErrorRecord.Exception.Response
        if ($response) {
            $stream = $response.GetResponseStream()
            if ($stream) {
                $reader = New-Object System.IO.StreamReader($stream)
                $responseText = $reader.ReadToEnd()
                $reader.Dispose()
            }
        }
    }
    catch {}
    if ([string]::IsNullOrWhiteSpace($responseText) -and $ErrorRecord.ErrorDetails -and $ErrorRecord.ErrorDetails.Message) {
        $responseText = [string]$ErrorRecord.ErrorDetails.Message
    }
    if ([string]::IsNullOrWhiteSpace($responseText)) {
        return [pscustomobject]@{
            error = "request_failed"
            detail = $ErrorRecord.Exception.Message
            reason = ""
            raw = ""
        }
    }
    try {
        $parsed = $responseText | ConvertFrom-Json
        if ($parsed) {
            if ($parsed.PSObject.Properties.Name -notcontains "raw") {
                $parsed | Add-Member -NotePropertyName "raw" -NotePropertyValue $responseText
            }
            return $parsed
        }
    }
    catch {}
    return [pscustomobject]@{
        error = "request_failed"
        detail = $responseText
        reason = ""
        raw = $responseText
    }
}

function Invoke-EnrollmentRequest($BaseUrl, $EnrollmentTokenValue, $ManualTokenValue, $MachineId, $InstallPath, [string]$AgentVersion, [string]$CurrentAgentToken = "") {
    $info = Get-ComputerInfoLite
    $body = @{
        machine_id = $MachineId
        hostname = $info.Hostname
        domain = $info.Domain
        serial_number = $info.SerialNumber
        fqdn = if ($info.Domain) { "$($info.Hostname).$($info.Domain)" } else { $info.Hostname }
        os_name = $info.OsName
        agent_version = $AgentVersion
        agent_mode = "dotnet-service"
        install_path = $InstallPath
        task_name = "NightOwlAgentDotNet"
    }
    if (-not [string]::IsNullOrWhiteSpace($EnrollmentTokenValue)) {
        $body["enrollment_token"] = $EnrollmentTokenValue
    }
    if (-not [string]::IsNullOrWhiteSpace($ManualTokenValue)) {
        $body["manual_validation_token"] = $ManualTokenValue
    }
    $url = Join-AgentUrl $BaseUrl "/api/agent/enroll/"
    $json = $body | ConvertTo-Json -Depth 5
    $headers = @{}
    if (-not [string]::IsNullOrWhiteSpace($CurrentAgentToken)) {
        $headers["Authorization"] = "Bearer $CurrentAgentToken"
    }
    try {
        return Invoke-RestMethod -Method Post -Uri $url -Headers $headers -Body $json -ContentType "application/json" -TimeoutSec 30
    }
    catch {
        $payload = Get-WebErrorPayload $_
        $message = if ($payload.detail) { [string]$payload.detail } else { $_.Exception.Message }
        $exception = New-Object System.Exception($message, $_.Exception)
        $exception.Data["nightowl_error"] = if ($payload.error) { [string]$payload.error } else { "request_failed" }
        $exception.Data["nightowl_reason"] = if ($payload.reason) { [string]$payload.reason } else { "" }
        $exception.Data["nightowl_detail"] = $message
        $exception.Data["nightowl_raw"] = if ($payload.raw) { [string]$payload.raw } else { "" }
        throw $exception
    }
}

function Show-ManualValidationDialog($ServerBase, $Hostname, $Domain) {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing

    $form = New-Object System.Windows.Forms.Form
    $form.Text = "NightOwl Agent - Validacao manual"
    $form.Width = 560
    $form.Height = 320
    $form.StartPosition = "CenterScreen"
    $form.FormBorderStyle = "FixedDialog"
    $form.MaximizeBox = $false
    $form.MinimizeBox = $false
    $form.BackColor = [System.Drawing.Color]::FromArgb(11, 15, 24)
    $form.ForeColor = [System.Drawing.Color]::White

    $title = New-Object System.Windows.Forms.Label
    $title.Text = "NightOwl Agent - Validacao manual"
    $title.Font = New-Object System.Drawing.Font("Segoe UI", 14, [System.Drawing.FontStyle]::Bold)
    $title.Left = 24
    $title.Top = 20
    $title.Width = 490
    $title.Height = 28
    $form.Controls.Add($title)

    $message = New-Object System.Windows.Forms.Label
    $message.Text = "Esta maquina nao pertence ao dominio autorizado. Informe o token de validacao manual gerado no painel NightOwl."
    $message.Font = New-Object System.Drawing.Font("Segoe UI", 9)
    $message.Left = 24
    $message.Top = 58
    $message.Width = 490
    $message.Height = 42
    $form.Controls.Add($message)

    $meta = New-Object System.Windows.Forms.Label
    $meta.Text = "Hostname: $Hostname`r`nDominio detectado: $Domain`r`nServidor: $ServerBase"
    $meta.Font = New-Object System.Drawing.Font("Consolas", 8)
    $meta.Left = 24
    $meta.Top = 104
    $meta.Width = 490
    $meta.Height = 58
    $meta.ForeColor = [System.Drawing.Color]::FromArgb(178, 190, 214)
    $form.Controls.Add($meta)

    $tokenLabel = New-Object System.Windows.Forms.Label
    $tokenLabel.Text = "Token de validacao manual"
    $tokenLabel.Left = 24
    $tokenLabel.Top = 170
    $tokenLabel.Width = 220
    $tokenLabel.Height = 20
    $form.Controls.Add($tokenLabel)

    $tokenBox = New-Object System.Windows.Forms.TextBox
    $tokenBox.Left = 24
    $tokenBox.Top = 194
    $tokenBox.Width = 490
    $tokenBox.Height = 28
    $tokenBox.Font = New-Object System.Drawing.Font("Consolas", 10)
    $form.Controls.Add($tokenBox)

    $okButton = New-Object System.Windows.Forms.Button
    $okButton.Text = "Validar e instalar"
    $okButton.Left = 340
    $okButton.Top = 238
    $okButton.Width = 174
    $okButton.Height = 34
    $okButton.BackColor = [System.Drawing.Color]::FromArgb(38, 214, 126)
    $okButton.ForeColor = [System.Drawing.Color]::Black
    $okButton.DialogResult = [System.Windows.Forms.DialogResult]::OK
    $form.Controls.Add($okButton)

    $cancelButton = New-Object System.Windows.Forms.Button
    $cancelButton.Text = "Cancelar"
    $cancelButton.Left = 226
    $cancelButton.Top = 238
    $cancelButton.Width = 104
    $cancelButton.Height = 34
    $cancelButton.DialogResult = [System.Windows.Forms.DialogResult]::Cancel
    $form.Controls.Add($cancelButton)

    $form.AcceptButton = $okButton
    $form.CancelButton = $cancelButton
    $result = $form.ShowDialog()
    if ($result -ne [System.Windows.Forms.DialogResult]::OK) {
        return ""
    }
    return $tokenBox.Text.Trim()
}

function Invoke-NightOwlEnrollment($BaseUrl, $EnrollmentTokenValue, $ManualTokenValue, $MachineId, $InstallPath, [string]$AgentVersion, [switch]$NoGuiMode, [string]$CurrentAgentToken = "") {
    $info = Get-ComputerInfoLite
    Write-InstallLog "enrollment.auto.start" "Iniciando enrollment do agente." @{
        hostname = $info.Hostname
        domain = $info.Domain
        has_enrollment_token = -not [string]::IsNullOrWhiteSpace($EnrollmentTokenValue)
        has_manual_validation_token = -not [string]::IsNullOrWhiteSpace($ManualTokenValue)
    }
    try {
        $response = Invoke-EnrollmentRequest -BaseUrl $BaseUrl -EnrollmentTokenValue $EnrollmentTokenValue -ManualTokenValue $ManualTokenValue -MachineId $MachineId -InstallPath $InstallPath -AgentVersion $AgentVersion -CurrentAgentToken $CurrentAgentToken
        Write-InstallLog "enrollment.success" "Enrollment aprovado." @{ hostname = $info.Hostname; domain = $info.Domain }
        return $response
    }
    catch {
        $errorCode = [string]$_.Exception.Data["nightowl_error"]
        $reason = [string]$_.Exception.Data["nightowl_reason"]
        if ($errorCode -ne "manual_validation_required") {
            Write-InstallLog "enrollment.failed" "Enrollment falhou." @{ error = $errorCode; reason = $reason; detail = $_.Exception.Message }
            throw
        }

        Write-InstallLog "enrollment.manual.required" "Backend solicitou validacao manual." @{
            reason = $reason
            hostname = $info.Hostname
            domain = $info.Domain
        }

        $tokenToUse = $ManualTokenValue
        if ([string]::IsNullOrWhiteSpace($tokenToUse)) {
            if ($NonInteractive) {
                throw "INSTALL_MANUAL_VALIDATION_REQUIRED: manual validation requires an explicit token in noninteractive mode."
            }
            if ($NoGuiMode) {
                $tokenToUse = Read-Host "Informe o token de validacao manual NightOwl"
            }
            else {
                $tokenToUse = Show-ManualValidationDialog -ServerBase $BaseUrl -Hostname $info.Hostname -Domain $info.Domain
            }
        }
        if ([string]::IsNullOrWhiteSpace($tokenToUse)) {
            throw "Validacao manual cancelada."
        }
        Write-InstallLog "enrollment.manual.retry" "Tentando enrollment com token manual." @{ hostname = $info.Hostname; domain = $info.Domain }
        try {
            $response = Invoke-EnrollmentRequest -BaseUrl $BaseUrl -EnrollmentTokenValue $EnrollmentTokenValue -ManualTokenValue $tokenToUse -MachineId $MachineId -InstallPath $InstallPath -AgentVersion $AgentVersion -CurrentAgentToken $CurrentAgentToken
            Write-InstallLog "enrollment.success" "Enrollment aprovado com validacao manual." @{ hostname = $info.Hostname; domain = $info.Domain; manual_validation_used = $true }
            return $response
        }
        catch {
            Write-InstallLog "enrollment.failed" "Enrollment manual falhou." @{
                error = [string]$_.Exception.Data["nightowl_error"]
                reason = [string]$_.Exception.Data["nightowl_reason"]
                detail = $_.Exception.Message
            }
            throw
        }
    }
}

function Save-AgentConfig($Path, $Config) {
    $Config | ConvertTo-Json -Depth 8 | Set-Content -Path $Path -Encoding UTF8
}

function Get-TelemetryConfig($ExistingConfig) {
    $enabled = $null -eq $ExistingConfig
    if ($null -ne $ExistingConfig -and $ExistingConfig.PSObject.Properties.Name -contains 'telemetryEnabled') {
        $enabled = $ExistingConfig.telemetryEnabled -is [bool] -and $ExistingConfig.telemetryEnabled
    }
    # Missing mode has always loaded as legacy in installer-generated configs.
    $result = [ordered]@{
        telemetryEnabled = [bool]$enabled
        telemetryMode = 'legacy'
        telemetrySampleSeconds = 300
        telemetryFlushSeconds = $(if ($null -ne $ExistingConfig) { 3600 } else { 900 })
        telemetryBufferMaxSamples = 2304
        telemetryBufferMaxAgeHours = 192
        telemetryWindowMaxBytes = 134217728
        telemetryWindowMaxAgeHours = 192
    }
    foreach ($key in @($result.Keys)) {
        if ($key -ne 'telemetryEnabled' -and $null -ne $ExistingConfig -and $ExistingConfig.PSObject.Properties.Name -contains $key) {
            $result[$key] = $ExistingConfig.$key
        }
    }
    return $result
}

function Merge-AgentRuntimeConfig($GeneratedConfig, $ExistingConfig, [bool]$ServerChanged = $false) {
    # Lifecycle authority preserves identity; approved RC49 defaults replace obsolete local pilot gates.
    $authoritative = @('agentToken', 'machineId', 'agentVersion', 'installPath', 'configMigrationVersion',
        'operationalActionsEnabled', 'allowedJobTypes', 'allowedOperationalActions', 'administrativeActionsEnabled',
        'allowedServiceOperations', 'allowComputerPolicyRefresh', 'remoteTerminalTransportEnabled',
        'terminalAdministrativeAuthenticationEnabled', 'terminalConPtyEnabled', 'terminalServiceConsentHomologated',
        'windowsUpdateInstallEnabled', 'approvedScriptsEnabled', 'allowedScriptVersions')
    $routes = @('serverBaseUrl', 'heartbeatUrl', 'collectUrl', 'jobsPullUrl', 'jobsResultUrl', 'telemetryUrl')
    if ($null -ne $ExistingConfig) {
        foreach ($property in $ExistingConfig.PSObject.Properties) {
            if ($property.Name -in $authoritative -or ($ServerChanged -and $property.Name -in $routes)) { continue }
            $GeneratedConfig[$property.Name] = $property.Value
        }
    }
    $telemetry = Get-TelemetryConfig $ExistingConfig
    foreach ($key in $telemetry.Keys) { $GeneratedConfig[$key] = $telemetry[$key] }
    return $GeneratedConfig
}

function Save-AgentCredentialCheckpoint($Path, $ExistingConfig, [string]$AgentTokenValue, [string]$MachineIdValue, [string]$ServerBaseValue, [string]$VersionValue, [bool]$ServerChanged = $false) {
    $checkpoint = [ordered]@{
        agentToken = $AgentTokenValue
        machineId = $MachineIdValue
        agentVersion = $VersionValue
        serverBaseUrl = $ServerBaseValue
        heartbeatUrl = Join-AgentUrl $ServerBaseValue "/api/agent/heartbeat/"
        collectUrl = Join-AgentUrl $ServerBaseValue "/api/agent/collect/"
        jobsPullUrl = Join-AgentUrl $ServerBaseValue "/api/agent/jobs/pull/"
        jobsResultUrl = Join-AgentUrl $ServerBaseValue "/api/agent/jobs/result/"
        intervals = [ordered]@{
            heartbeatSeconds = 300
            collectSeconds = 3600
            jobsSeconds = 10
        }
    }
    if ($null -ne $ExistingConfig) {
        if ($ExistingConfig.PSObject.Properties.Name -contains "intervals" -and $null -ne $ExistingConfig.intervals) {
            $checkpoint.intervals = $ExistingConfig.intervals
        }
        $existingVersion = Get-JsonProperty $ExistingConfig @("agentVersion", "agent_version")
        if (-not [string]::IsNullOrWhiteSpace($existingVersion)) {
            $checkpoint.agentVersion = $existingVersion
        }
    }
    $checkpoint = Merge-AgentRuntimeConfig $checkpoint $ExistingConfig $ServerChanged
    Save-AgentConfig -Path $Path -Config $checkpoint
    $reloaded = Read-JsonFile $Path
    $reloadedToken = Get-ConfigAgentToken $reloaded
    $reloadedMachineId = Get-JsonProperty $reloaded @("machineId", "machine_id")
    if ($reloadedToken -ne $AgentTokenValue -or $reloadedMachineId -ne $MachineIdValue) {
        throw "INSTALL_CREDENTIAL_PERSIST_FAILED"
    }
}

function Get-ConfigAgentToken($Config) {
    return Get-JsonProperty $Config @("agentToken", "agent_token", "AgentToken")
}

function Get-ConfigServerUrl($Config) {
    return Get-JsonProperty $Config @("serverBaseUrl", "server_base_url", "ServerBaseUrl")
}

function Read-AgentVersion([string]$InstallDir, $Config) {
    $versionFile = Read-JsonFile (Join-Path $InstallDir "agent.version.json")
    $version = Get-JsonProperty $versionFile @("version")
    if (-not [string]::IsNullOrWhiteSpace($version)) { return $version }
    $configVersion = Get-JsonProperty $Config @("agentVersion", "agent_version")
    if (-not [string]::IsNullOrWhiteSpace($configVersion)) { return $configVersion }
    return ""
}

function Assert-RequiredPackageFiles([string]$SourceDir, [switch]$RequireTrust) {
    $required = @(
        "NightOwl.Agent.Windows.exe",
        "NightOwl.Agent.Tray.exe",
        "NightOwl.Agent.Updater.exe",
        "NightOwl.Agent.Uninstaller.exe",
        "NightOwl.Agent.Diagnostics.exe",
        "agent.version.json",
        "assets\icons\NightOwl.ico"
    )
    if ($RequireTrust) {
        $required += @("release-public-keys.json", "release-trust-roots.json")
    }
    foreach ($relative in $required) {
        $path = Join-Path $SourceDir $relative
        if (-not (Test-Path $path)) {
            throw "INSTALL_PACKAGE_INVALID: pacote sem arquivo obrigatorio $relative"
        }
    }
}

function Test-ProtectedPayloadRelativePath([string]$RelativePath) {
    $normalized = $RelativePath.Replace("/", "\").TrimStart("\")
    $leaf = [System.IO.Path]::GetFileName($normalized)
    if ($leaf -in @(
        "agent.config.json",
        "agent.identity.json",
        "agent.state.json",
        "agent-dotnet.state.json",
        "update-state.json"
    )) {
        return $true
    }
    $firstSegment = $normalized.Split("\")[0]
    if ($firstSegment -in @("Config", "Identity", "State", "Logs", "Diagnostics", "Updates")) {
        return $true
    }
    if ($normalized -match "\.preserved-") {
        return $true
    }
    return $false
}

function Test-PayloadUnchanged([string]$SourceDir, [string]$DestinationDir) {
    try {
        Assert-RequiredPackageFiles -SourceDir $SourceDir -RequireTrust
        foreach ($item in Get-ChildItem -LiteralPath $SourceDir -File -Recurse -Force -ErrorAction Stop) {
            $relative = $item.FullName.Substring($SourceDir.Length).TrimStart('\', '/')
            if ((Test-ProtectedPayloadRelativePath $relative) -or $item.Name -like '*.pdb' -or $relative -eq 'agent.version.json') { continue }
            $target = Join-Path $DestinationDir $relative
            if (-not (Test-Path -LiteralPath $target -PathType Leaf)) { return $false }
            if ((Get-FileHash -LiteralPath $item.FullName -Algorithm SHA256 -ErrorAction Stop).Hash -ne
                (Get-FileHash -LiteralPath $target -Algorithm SHA256 -ErrorAction Stop).Hash) { return $false }
        }
        return $true
    } catch { return $false }
}

function Test-NoOpHeartbeat($State, [string]$ExpectedMachineId) {
    try {
        if ((Get-JsonProperty $State @('machine_id', 'machineId')) -ne $ExpectedMachineId) { return $false }
        $value = Get-JsonProperty $State @('lastHeartbeatAt')
        $when = [DateTimeOffset]::MinValue
        if (-not [DateTimeOffset]::TryParse($value, [ref]$when)) { return $false }
        $age = [DateTimeOffset]::UtcNow - $when.ToUniversalTime()
        return $age.TotalSeconds -ge 0 -and $age.TotalMinutes -le 10
    } catch { return $false }
}

function Test-NoOpServiceBinding([string]$Name, [string]$ExePath) {
    try {
        $services = @(Get-CimInstance Win32_Service -ErrorAction Stop | Where-Object { $_.Name -eq $Name })
        if ($services.Count -ne 1) { return $false }
        $path = ([string]$services[0].PathName).Trim()
        if ($path -match '^"([^"]+)"(?:\s.*)?$') { $path = $matches[1] }
        elseif ($path -match '^(.*?\.exe)(?:\s.*)?$') { $path = $matches[1] }
        else { return $false }
        return [string]::Equals([IO.Path]::GetFullPath($path), [IO.Path]::GetFullPath($ExePath), [StringComparison]::OrdinalIgnoreCase)
    } catch { return $false }
}

function Invoke-OptionalWinRMPreparation([string[]]$Sources) {
    try {
        if (-not $Sources -or $Sources.Count -gt 32) { return 'invalid_sources' }
        $normalized = @()
        foreach ($source in $Sources) {
            if ($source -notmatch '^(\d{1,3}(?:\.\d{1,3}){3})(?:/(\d{1,2}))?$') { return 'invalid_sources' }
            $ipText = $matches[1]; $prefix = if ($matches[2]) { [int]$matches[2] } else { 32 }
            $ip = $null
            if (-not [Net.IPAddress]::TryParse($ipText, [ref]$ip) -or $ip.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork -or
                $prefix -lt 1 -or $prefix -gt 32 -or $ipText -eq '0.0.0.0' -or $ip.GetAddressBytes()[0] -ge 224) { return 'invalid_sources' }
            $normalized += $ip.ToString() + '/' + $prefix
        }
        $normalized = @($normalized | Sort-Object -Unique)
        if ((Test-Path 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WinRM\Service') -or
            (Test-Path 'HKLM:\SOFTWARE\Policies\Microsoft\WindowsFirewall\DomainProfile') -or
            (Test-Path 'HKLM:\SOFTWARE\Policies\Microsoft\WindowsFirewall\FirewallRules')) { return 'policy_managed' }
        $svc = Get-CimInstance Win32_Service -Filter "Name='WinRM'" -ErrorAction Stop
        if (-not $svc -or $svc.State -ne 'Running' -or $svc.StartMode -eq 'Disabled') { return 'service_not_ready' }
        if (-not @(Get-NetConnectionProfile -ErrorAction Stop | Where-Object { $_.NetworkCategory -eq 'DomainAuthenticated' }).Count) { return 'domain_profile_required' }
        $listener = $null
        foreach ($item in @(Get-ChildItem 'WSMan:\localhost\Listener' -ErrorAction Stop)) {
            $values = @{}
            foreach ($entry in @(Get-ChildItem -LiteralPath $item.PSPath -ErrorAction Stop)) { $values[[string]$entry.Name] = [string]$entry.Value }
            if ($values.Transport -eq 'HTTPS' -and $values.Port -eq '5986' -and $values.Enabled -eq 'true' -and $values.CertificateThumbprint -match '^[a-fA-F0-9]{40}$') { $listener = $values; break }
        }
        if (-not $listener) { return 'https_listener_required' }
        $cert = Get-Item -LiteralPath ('Cert:\LocalMachine\My\' + $listener.CertificateThumbprint) -ErrorAction Stop
        if (-not $cert.HasPrivateKey -or $cert.NotBefore -gt (Get-Date) -or $cert.NotAfter -le (Get-Date)) { return 'certificate_invalid' }
        $bytes = [Text.Encoding]::UTF8.GetBytes(($normalized -join ','))
        $sha = [Security.Cryptography.SHA256]::Create()
        try { $id = ([BitConverter]::ToString($sha.ComputeHash($bytes))).Replace('-', '').Substring(0,16) } finally { $sha.Dispose() }
        $name = 'NightOwl-WinRM-HTTPS-' + $id
        # An additional scoped allow rule cannot restrict an existing broad allow.
        # Refuse preparation if an effective inbound rule might also permit 5986
        # from a scope other than the explicitly approved sources.
        foreach ($rule in @(Get-NetFirewallRule -PolicyStore ActiveStore -Enabled True -Direction Inbound -Action Allow -ErrorAction Stop)) {
            if ([string]$rule.Profile -in @('Private','Public','Private, Public','Public, Private')) { continue }
            $filters = @($rule | Get-NetFirewallPortFilter -ErrorAction Stop)
            if (-not $filters.Count) { return 'firewall_scope_conflict' }
            foreach ($filter in $filters) {
                if ([string]$filter.Protocol -in @('UDP','17','ICMPv4','ICMPv6')) { continue }
                $overlaps = $false
                foreach ($port in ([string]$filter.LocalPort -split ',')) {
                    $port = $port.Trim()
                    if ($port -match '^\d+$') { if ([int]$port -eq 5986) { $overlaps = $true } }
                    elseif ($port -match '^(\d+)-(\d+)$') { if ([int]$matches[1] -le 5986 -and [int]$matches[2] -ge 5986) { $overlaps = $true } }
                    else { $overlaps = $true }
                }
                if ($overlaps) {
                    $scope = @($rule | Get-NetFirewallAddressFilter -ErrorAction Stop | ForEach-Object { $_.RemoteAddress } | Sort-Object -Unique)
                    if (-not $scope.Count -or @($scope | Where-Object { $_ -notin $normalized }).Count) { return 'firewall_scope_conflict' }
                }
            }
        }
        $existing = Get-NetFirewallRule -Name $name -ErrorAction SilentlyContinue
        if ($existing) {
            $addresses = @($existing | Get-NetFirewallAddressFilter -ErrorAction Stop | ForEach-Object { $_.RemoteAddress } | Sort-Object -Unique)
            $ports = @($existing | Get-NetFirewallPortFilter -ErrorAction Stop)
            if ($existing.Enabled -eq 'True' -and $existing.Direction -eq 'Inbound' -and $existing.Action -eq 'Allow' -and
                [string]$existing.Profile -eq 'Domain' -and $ports.Count -eq 1 -and [string]$ports[0].Protocol -in @('TCP','6') -and
                [string]$ports[0].LocalPort -eq '5986' -and (($addresses -join ',') -eq ($normalized -join ','))) { return 'already_configured' }
            return 'firewall_rule_conflict'
        }
        New-NetFirewallRule -Name $name -DisplayName 'NightOwl WinRM HTTPS (restricted)' -Direction Inbound -Action Allow -Enabled True -Profile Domain -Protocol TCP -LocalPort 5986 -RemoteAddress $normalized -ErrorAction Stop | Out-Null
        return 'firewall_prepared'
    } catch { return 'inspection_or_preparation_failed' }
}

function Copy-AgentBinaries([string]$SourceDir, [string]$DestinationDir) {
    Assert-RequiredPackageFiles -SourceDir $SourceDir -RequireTrust:(-not $TrustLocalPackage)
    New-Item -ItemType Directory -Force -Path $DestinationDir | Out-Null
    $started = Get-Date
    $deadline = $started.AddSeconds(30)
    $copiedCount = 0
    $unchangedCount = 0
    foreach ($item in Get-ChildItem -Path $SourceDir -Force -Recurse) {
        $relative = $item.FullName.Substring($SourceDir.Length).TrimStart("\", "/")
        if (Test-ProtectedPayloadRelativePath $relative) {
            Write-InstallLog "binary.copy.protected_skipped" "Arquivo persistente ignorado durante copia de binarios." @{ path = $relative }
            continue
        }
        $destination = Join-Path $DestinationDir $relative
        if ($item.PSIsContainer) {
            New-Item -ItemType Directory -Force -Path $destination | Out-Null
        }
        else {
            if ($item.Name -like "*.pdb") { continue }
            $destinationParent = Split-Path -Parent $destination
            New-Item -ItemType Directory -Force -Path $destinationParent | Out-Null
            $attempt = 0
            while ($true) {
                $attempt++
                try {
                    if ((Test-Path -LiteralPath $destination -PathType Leaf) -and
                        (Get-FileHash -LiteralPath $item.FullName -Algorithm SHA256 -ErrorAction Stop).Hash -eq
                        (Get-FileHash -LiteralPath $destination -Algorithm SHA256 -ErrorAction Stop).Hash) {
                        $unchangedCount++
                        break
                    }
                    Copy-Item -LiteralPath $item.FullName -Destination $destination -Force
                    $copiedCount++
                    break
                }
                catch [System.UnauthorizedAccessException] {
                    if ((Get-Date) -ge $deadline) {
                        Write-InstallLog "binary.replace.failed" "Falha persistente ao substituir arquivo do agente." @{ path = $relative; attempts = $attempt; error = $_.Exception.Message; error_type = "access_denied" }
                        throw "INSTALL_BINARY_REPLACE_FAILED: acesso negado ao substituir $relative. $($_.Exception.Message)"
                    }
                    Write-InstallLog "binary.replace.retry" "Retry de substituicao de arquivo do agente apos acesso negado." @{ path = $relative; attempt = $attempt; error = $_.Exception.Message; error_type = "access_denied" }
                    Wait-NightOwlProcessesToExit -RootPath $DestinationDir -TimeoutSeconds 3 | Out-Null
                    Start-Sleep -Milliseconds (Get-CopyRetryDelayMilliseconds -Attempt $attempt)
                }
                catch [System.IO.IOException] {
                    if ((Get-Date) -ge $deadline) {
                        Write-InstallLog "binary.replace.failed" "Falha persistente ao substituir arquivo do agente." @{ path = $relative; attempts = $attempt; error = $_.Exception.Message; error_type = "io" }
                        throw "INSTALL_BINARY_REPLACE_FAILED: falha de IO ao substituir $relative. $($_.Exception.Message)"
                    }
                    Write-InstallLog "binary.replace.retry" "Retry de substituicao de arquivo do agente apos falha de IO." @{ path = $relative; attempt = $attempt; error = $_.Exception.Message; error_type = "io" }
                    Wait-NightOwlProcessesToExit -RootPath $DestinationDir -TimeoutSeconds 3 | Out-Null
                    Start-Sleep -Milliseconds (Get-CopyRetryDelayMilliseconds -Attempt $attempt)
                }
            }
        }
    }
    Add-ReportAction "binaries.copied" @{ source = $SourceDir; destination = $DestinationDir; copied = $copiedCount; unchanged = $unchangedCount }
}

function Get-CopyRetryDelayMilliseconds([int]$Attempt) {
    if ($Attempt -le 1) { return 250 }
    if ($Attempt -le 2) { return 500 }
    return 1000
}

function Get-NormalizedPathPrefix([string]$Path) {
    try {
        $full = [System.IO.Path]::GetFullPath($Path)
        if (-not $full.EndsWith("\")) { $full = "$full\" }
        return $full
    }
    catch {
        if (-not $Path.EndsWith("\")) { return "$Path\" }
        return $Path
    }
}

function Get-NightOwlProcessesUnderPath([string]$RootPath) {
    $prefix = Get-NormalizedPathPrefix $RootPath
    $items = New-Object System.Collections.ArrayList
    try {
        $processes = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
            $_.Name -like "NightOwl.Agent*.exe" -and
            -not [string]::IsNullOrWhiteSpace($_.ExecutablePath) -and
            ([System.IO.Path]::GetFullPath([string]$_.ExecutablePath)).StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase)
        }
        foreach ($process in $processes) {
            [void]$items.Add([ordered]@{
                pid = [int]$process.ProcessId
                name = [string]$process.Name
                path = [string]$process.ExecutablePath
            })
        }
    }
    catch {
        Write-InstallLog "process.enumeration.failed" "Falha ao enumerar processos NightOwl." @{ root = $RootPath; error = $_.Exception.Message }
    }
    return @($items)
}

function Wait-NightOwlProcessesToExit([string]$RootPath, [int]$TimeoutSeconds = 30) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    $lastProcesses = @()
    while ((Get-Date) -lt $deadline) {
        $lastProcesses = @(Get-NightOwlProcessesUnderPath -RootPath $RootPath)
        if ($lastProcesses.Count -eq 0) {
            Write-InstallLog "process.wait.completed" "Processos NightOwl encerrados." @{ root = $RootPath }
            return $true
        }
        Write-InstallLog "reinstall.quiesce.waiting_processes" "Aguardando processos NightOwl encerrarem." @{ root = $RootPath; processes = @($lastProcesses | ForEach-Object { @{ pid = $_.pid; name = $_.name } }) }
        Start-Sleep -Milliseconds 500
    }
    Write-InstallLog "process.wait.timeout" "Timeout aguardando processos NightOwl encerrarem." @{ root = $RootPath; timeout_seconds = $TimeoutSeconds; processes = @($lastProcesses | ForEach-Object { @{ pid = $_.pid; name = $_.name } }) }
    return $false
}

function Stop-TrayIfExists([string]$RootPath = $InstallPath) {
    $trayProcesses = @(Get-NightOwlProcessesUnderPath -RootPath $RootPath | Where-Object { $_.name -eq "NightOwl.Agent.Tray.exe" })
    foreach ($process in $trayProcesses) {
        Write-InstallLog "tray.stop.requested" "Solicitando parada do Tray antes de substituir binarios." @{ pid = $process.pid }
        try {
            Stop-Process -Id $process.pid -Force -ErrorAction Stop
        }
        catch {
            Write-InstallLog "tray.stop.failed" "Falha ao solicitar parada do Tray." @{ pid = $process.pid; error = $_.Exception.Message }
        }
    }
    foreach ($process in $trayProcesses) {
        $deadline = (Get-Date).AddSeconds(10)
        while ((Get-Date) -lt $deadline) {
            if (-not (Get-Process -Id $process.pid -ErrorAction SilentlyContinue)) {
                Write-InstallLog "tray.stop.completed" "Tray encerrado antes da substituicao de binarios." @{ pid = $process.pid }
                break
            }
            Start-Sleep -Milliseconds 250
        }
        if (Get-Process -Id $process.pid -ErrorAction SilentlyContinue) {
            Write-InstallLog "process.wait.timeout" "Timeout aguardando Tray encerrar." @{ pid = $process.pid; name = $process.name; timeout_seconds = 10 }
        }
    }
}

function Invoke-ReinstallQuiesce([string]$RootPath, [string]$Name) {
    Write-InstallLog "reinstall.quiesce.started" "Iniciando quiesce antes da substituicao de binarios." @{ install_path = $RootPath; service_name = $Name }
    Stop-TrayIfExists -RootPath $RootPath
    Stop-ServiceIfExists $Name
    if (-not (Wait-NightOwlProcessesToExit -RootPath $RootPath -TimeoutSeconds 30)) {
        Add-ReportWarning "REINSTALL_PROCESS_WAIT_TIMEOUT" "Alguns processos NightOwl ainda estavam ativos apos timeout de quiesce." @{ install_path = $RootPath }
    }
}

function Test-AgentLifecycleHealth([string]$Name, [string]$ConfigPath, [string]$IdentityPath, [string]$ExpectedMachineId, [string]$ExePath, [string]$VersionPath, $ExpectedReleaseMetadata, [string]$LegacyConfigPath, [bool]$RequireNoLegacyConfig, [bool]$RequireTrayTask, [string]$TrayTaskName, [string]$TrayExePath, [string]$StartMenuShortcutPath) {
    $errors = @()
    $service = Get-Service -Name $Name -ErrorAction SilentlyContinue
    if (-not $service) {
        $errors += "service_missing"
    }
    elseif ($service.Status -ne "Running") {
        $errors += "service_not_running:$($service.Status)"
    }
    if (-not (Test-Path $ExePath)) { $errors += "agent_exe_missing" }
    if (-not (Test-JsonFile $ConfigPath)) { $errors += "config_invalid" }
    if (-not (Test-JsonFile $IdentityPath)) { $errors += "identity_invalid" }
    if (-not (Test-JsonFile $VersionPath)) { $errors += "version_invalid" }
    if ($RequireNoLegacyConfig -and (Test-Path $LegacyConfigPath)) { $errors += "legacy_config_present_on_clean_install" }
    $identity = Read-JsonFile $IdentityPath
    $identityMachineId = Get-JsonProperty $identity @("machine_id", "machineId")
    if ((Test-MachineId $ExpectedMachineId) -and (Test-MachineId $identityMachineId) -and $identityMachineId -ne $ExpectedMachineId) {
        $errors += "machine_id_mismatch"
    }
    $versionInfo = Read-JsonFile $VersionPath
    if ($null -ne $ExpectedReleaseMetadata) {
        if ((Get-JsonProperty $versionInfo @("version")) -ne [string]$ExpectedReleaseMetadata.version) { $errors += "version_metadata_mismatch" }
        if ((Get-JsonProperty $versionInfo @("channel")) -ne [string]$ExpectedReleaseMetadata.channel) { $errors += "channel_metadata_mismatch" }
        if ((Get-JsonProperty $versionInfo @("packageSha256", "package_sha256")).ToLowerInvariant() -ne ([string]$ExpectedReleaseMetadata.packageSha256).ToLowerInvariant()) { $errors += "sha_metadata_mismatch" }
    }
    if ($RequireTrayTask) {
        if (-not (Test-Path $TrayExePath)) { $errors += "tray_binary_exists:false" }
        $trayTask = Get-ScheduledTask -TaskName $TrayTaskName -ErrorAction SilentlyContinue
        if (-not $trayTask) {
            $errors += "tray_task_exists:false"
        }
        elseif (-not (Test-TrayTaskValid -TaskName $TrayTaskName -TrayExePath $TrayExePath)) {
            $errors += "tray_task_valid:false"
        }
        if (-not (Test-Path $StartMenuShortcutPath)) { $errors += "start_menu_shortcut_exists:false" }
    }
    return $errors
}

function Write-StateMachineId($Path, $MachineId) {
    $state = Read-JsonFile $Path
    if ($null -eq $state) {
        $state = [pscustomobject]@{}
    }
    if ($state.PSObject.Properties.Name -notcontains "machine_id") {
        $state | Add-Member -NotePropertyName "machine_id" -NotePropertyValue $MachineId
    }
    else {
        $state.machine_id = $MachineId
    }
    $state | ConvertTo-Json -Depth 8 | Set-Content -Path $Path -Encoding UTF8
}

function Write-InstalledState($Path, $MachineId) {
    $state = Read-JsonFile $Path
    if ($null -eq $state) {
        $state = [pscustomobject]@{}
    }
    if ($state.PSObject.Properties.Name -notcontains "machine_id") {
        $state | Add-Member -NotePropertyName "machine_id" -NotePropertyValue $MachineId
    }
    else {
        $state.machine_id = $MachineId
    }
    if ($state.PSObject.Properties.Name -notcontains "install_status") {
        $state | Add-Member -NotePropertyName "install_status" -NotePropertyValue "installed"
    }
    else {
        $state.install_status = "installed"
    }
    if ($state.PSObject.Properties.Name -contains "uninstalled_at") {
        $state.PSObject.Properties.Remove("uninstalled_at")
    }
    if ($state.PSObject.Properties.Name -notcontains "installed_at") {
        $state | Add-Member -NotePropertyName "installed_at" -NotePropertyValue (Get-Date).ToUniversalTime().ToString("o")
    }
    else {
        $state.installed_at = (Get-Date).ToUniversalTime().ToString("o")
    }
    $state | ConvertTo-Json -Depth 8 | Set-Content -Path $Path -Encoding UTF8
    Write-InstallLog "state.marked_installed" "Estado local marcado como instalado apos healthcheck." @{ path = $Path; machine_id = (Protect-SecretValue $MachineId) }
    Add-ReportAction "state.marked_installed" @{ path = $Path }
}

function Stop-ServiceIfExists([string]$Name) {
    $service = Get-Service -Name $Name -ErrorAction SilentlyContinue
    if ($service -and $service.Status -ne "Stopped") {
        Stop-Service -Name $Name -Force -ErrorAction SilentlyContinue
        $service.WaitForStatus("Stopped", "00:00:20")
    }
    $service = Get-Service -Name $Name -ErrorAction SilentlyContinue
    if ($service -and $service.Status -eq "Stopped") {
        Write-InstallLog "service.stop.completed" "Servico parado antes da substituicao de binarios." @{ service_name = $Name }
    }
}

function New-InstallBinaryBackup([string]$Path) {
    if (-not (Test-Path $Path)) { return "" }
    $backupRoot = Join-Path ([string]$script:NightOwlPaths.UpdatesBackup) ("installer-reinstall-{0}-{1}" -f (Get-Date).ToUniversalTime().ToString("yyyyMMddHHmmss"), [guid]::NewGuid().ToString("N"))
    $backupPath = Join-Path $backupRoot "AgentDotNet"
    New-Item -ItemType Directory -Force -Path $backupRoot | Out-Null
    Copy-Item -LiteralPath $Path -Destination $backupPath -Recurse -Force
    Write-InstallLog "reinstall.backup.created" "Backup dos binarios existentes criado antes do reinstall." @{ backup_path = $backupPath; install_path = $Path }
    Add-ReportAction "reinstall.backup.created" @{ backup_path = $backupPath; install_path = $Path }
    return $backupPath
}

function Restore-InstallBinaryBackup([string]$BackupPath, [string]$Path, [string]$Name) {
    if ([string]::IsNullOrWhiteSpace($BackupPath) -or -not (Test-Path $BackupPath)) {
        throw "backup de binarios ausente."
    }
    $script:BinaryRollbackAttempted = $true
    if ($null -ne $script:Report) { $script:Report.rollback_performed = $true }
    Write-InstallLog "reinstall.rollback.started" "Iniciando rollback dos binarios apos falha de substituicao." @{ backup_path = $BackupPath; install_path = $Path }
    Stop-TrayIfExists -RootPath $Path
    Stop-ServiceIfExists $Name
    Wait-NightOwlProcessesToExit -RootPath $Path -TimeoutSeconds 10 | Out-Null
    if (Test-Path $Path) {
        Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction SilentlyContinue
    }
    New-Item -ItemType Directory -Force -Path $Path | Out-Null
    Copy-Item -Path (Join-Path $BackupPath "*") -Destination $Path -Recurse -Force
    if ($null -ne $script:Report) { $script:Report.rollback_success = $true }
    Write-InstallLog "reinstall.rollback.completed" "Rollback dos binarios concluido." @{ backup_path = $BackupPath; install_path = $Path }
    Add-ReportAction "reinstall.rollback.completed" @{ backup_path = $BackupPath; install_path = $Path }
}

function Install-OrUpdateService([string]$Name, [string]$Display, [string]$ExePath) {
    Write-InstallLog "service.install.started" "Instalando ou atualizando servico .NET." @{
        service_name = $Name
        executable = $ExePath
    }
    $existing = Get-Service -Name $Name -ErrorAction SilentlyContinue
    try {
        if ($existing) {
            Stop-ServiceIfExists $Name
            sc.exe config $Name binPath= "`"$ExePath`"" start= delayed-auto obj= LocalSystem | Out-Null
            sc.exe description $Name "NightOwl RMM monitoring and management agent." | Out-Null
        }
        else {
            New-Service -Name $Name -DisplayName $Display -BinaryPathName "`"$ExePath`"" -StartupType Automatic -Description "NightOwl RMM monitoring and management agent." | Out-Null
            sc.exe config $Name start= delayed-auto | Out-Null
        }
        sc.exe failure $Name reset= 86400 actions= restart/60000/restart/120000/restart/300000 | Out-Null
        Write-InstallLog "service.install.completed" "Servico .NET configurado." @{
            service_name = $Name
            executable = $ExePath
            startup = "delayed-auto"
            account = "LocalSystem"
        }
    }
    catch {
        Write-InstallLog "service.install.failed" "Falha ao configurar servico .NET." @{
            service_name = $Name
            error = $_.Exception.Message
        }
        throw
    }
}

function Install-OrUpdateTrayTask([string]$TrayExePath) {
    if (-not (Test-Path $TrayExePath)) {
        Write-Step "FAIL" "Tray app nao encontrado; tarefa de bandeja nao criada: $TrayExePath"
        Write-InstallLog "tray.install.skipped" "Tray app nao encontrado." @{ tray_exe = $TrayExePath }
        throw "INSTALL_TRAY_BINARY_MISSING: NightOwl.Agent.Tray.exe ausente."
    }

    $taskName = "NightOwl Agent Tray"
    $existingTask = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    Write-InstallLog "tray.install.started" "Configurando tarefa agendada da bandeja." @{
        task_name = $taskName
        tray_exe = $TrayExePath
    }
    try {
        $interactiveSid = "S-1-5-4"
        $escapedExe = [System.Security.SecurityElement]::Escape($TrayExePath)
        $taskXml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>NightOwl Agent Tray</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="InteractiveUsers">
      <GroupId>$interactiveSid</GroupId>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>Parallel</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="InteractiveUsers">
    <Exec>
      <Command>$escapedExe</Command>
    </Exec>
  </Actions>
</Task>
"@
        Register-ScheduledTask -TaskName $taskName -Xml $taskXml -Force | Out-Null
        Write-Step "OK" "Tarefa de bandeja criada: $taskName"
        $eventType = if ($existingTask) { "tray.task.validated" } else { "tray.task.created" }
        $message = if ($existingTask) { "Tarefa agendada da bandeja validada." } else { "Tarefa agendada da bandeja criada." }
        Write-InstallLog $eventType $message @{
            task_name = $taskName
            tray_exe = $TrayExePath
            trigger = "ONLOGON"
            principal_sid = $interactiveSid
        }
        Add-ReportAction $eventType @{ task_name = $taskName; tray_exe = $TrayExePath; principal_sid = $interactiveSid }
    }
    catch {
        Write-InstallLog "tray.install.failed" "Falha ao criar tarefa da bandeja." @{
            task_name = $taskName
            tray_exe = $TrayExePath
            error = $_.Exception.Message
        }
        Write-Step "FAIL" ("Nao foi possivel criar a tarefa de bandeja: {0}" -f $_.Exception.Message)
        throw "INSTALL_TRAY_TASK_FAILED: $($_.Exception.Message)"
    }
}

function Install-OrUpdateHealthcheckTask([string]$UpdaterExePath) {
    if (-not (Test-Path -LiteralPath $UpdaterExePath -PathType Leaf)) {
        Write-InstallLog "healthcheck.task.skipped" "Updater ausente; tarefa de healthcheck nao criada." @{ reason = "updater_missing" }
        throw "INSTALL_UPDATER_BINARY_MISSING: NightOwl.Agent.Updater.exe ausente."
    }

    $taskName = "NightOwl Agent Healthcheck"
    $existingTask = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    $fullUpdaterPath = [System.IO.Path]::GetFullPath($UpdaterExePath)
    $escapedExe = [System.Security.SecurityElement]::Escape($fullUpdaterPath)
    $escapedWorkingDirectory = [System.Security.SecurityElement]::Escape([System.IO.Path]::GetDirectoryName($fullUpdaterPath))
    $startBoundary = (Get-Date).AddMinutes(5).ToString("yyyy-MM-ddTHH:mm:ss")
    $taskXml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>NightOwl local agent service healthcheck and bounded recovery.</Description></RegistrationInfo>
  <Triggers>
    <BootTrigger><Enabled>true</Enabled><Delay>PT2M</Delay></BootTrigger>
    <TimeTrigger><StartBoundary>$startBoundary</StartBoundary><Enabled>true</Enabled><Repetition><Interval>PT5M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition></TimeTrigger>
  </Triggers>
  <Principals><Principal id="System"><UserId>S-1-5-18</UserId><LogonType>ServiceAccount</LogonType><RunLevel>HighestAvailable</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries><StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable><AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled><Hidden>true</Hidden><RunOnlyIfIdle>false</RunOnlyIfIdle><WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT2M</ExecutionTimeLimit><Priority>7</Priority>
  </Settings>
  <Actions Context="System"><Exec><Command>$escapedExe</Command><Arguments>healthcheck --json-output --quiet</Arguments><WorkingDirectory>$escapedWorkingDirectory</WorkingDirectory></Exec></Actions>
</Task>
"@

    try {
        Register-ScheduledTask -TaskName $taskName -Xml $taskXml -Force | Out-Null
        $eventType = if ($existingTask) { "healthcheck.task.updated" } else { "healthcheck.task.created" }
        Write-InstallLog $eventType "Tarefa periodica de healthcheck local configurada." @{
            task_name = $taskName
            interval_minutes = 5
            boot_delay_minutes = 2
            principal_sid = "S-1-5-18"
            config_migration_version = 9
        }
        Add-ReportAction $eventType @{ task_name = $taskName; interval_minutes = 5; principal_sid = "S-1-5-18" }
    }
    catch {
        Write-InstallLog "healthcheck.task.failed" "Falha ao configurar tarefa periodica de healthcheck." @{
            task_name = $taskName
            error_type = $_.Exception.GetType().Name
        } "error"
        throw "INSTALL_HEALTHCHECK_TASK_FAILED: $($_.Exception.GetType().Name)"
    }
}

function Test-InteractiveUserSessionPresent {
    try {
        $explorer = @(Get-CimInstance Win32_Process -Filter "Name='explorer.exe'" -ErrorAction SilentlyContinue | Where-Object { $_.SessionId -gt 0 })
        if ($explorer.Count -gt 0) { return $true }
    }
    catch {}
    try {
        $quser = & quser.exe 2>$null
        if ($LASTEXITCODE -eq 0 -and $quser) { return $true }
    }
    catch {}
    return $false
}

function Start-TrayTaskIfInteractive([string]$TaskName, [switch]$ForceStart) {
    if (-not (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)) {
        Write-InstallLog "tray.start.deferred" "Tray task ausente; inicio imediato adiado." @{ task_name = $TaskName; reason = "task_missing" }
        Add-ReportWarning "TRAY_START_DEFERRED" "Tray task ausente; inicio imediato adiado." @{ task_name = $TaskName; reason = "task_missing" }
        return
    }
    if (-not $ForceStart -and -not (Test-InteractiveUserSessionPresent)) {
        Write-Step "OK" "NightOwl Agent instalado. O icone sera exibido no proximo logon do usuario."
        Write-InstallLog "tray.start.deferred" "Tray app sera iniciado no proximo logon do usuario." @{ task_name = $TaskName; reason = "no_interactive_session" }
        return
    }
    try {
        Write-InstallLog "tray.start.requested" "Solicitando inicio do Tray pela tarefa agendada." @{ task_name = $TaskName }
        Start-ScheduledTask -TaskName $TaskName
        Start-Sleep -Milliseconds 800
        Write-Step "OK" "Tray task acionada"
        Write-InstallLog "tray.start.succeeded" "Tray task acionada pelo instalador." @{ task_name = $TaskName }
        Add-ReportAction "tray.start.succeeded" @{ task_name = $TaskName }
    }
    catch {
        Write-Step "WARN" ("Nao foi possivel iniciar o tray app: {0}" -f $_.Exception.Message)
        Write-InstallLog "tray.start.failed" "Falha ao iniciar tray task." @{ task_name = $TaskName; error = $_.Exception.Message }
        Add-ReportWarning "TRAY_START_FAILED" "Falha ao iniciar Tray pela tarefa agendada." @{ task_name = $TaskName; error = $_.Exception.Message }
    }
}

function Get-StartMenuShortcutPath {
    $programData = if ([string]::IsNullOrWhiteSpace($env:ProgramData)) { "C:\ProgramData" } else { $env:ProgramData }
    return (Join-Path $programData "Microsoft\Windows\Start Menu\Programs\NightOwl\NightOwl.lnk")
}

function Install-OrRepairStartMenuShortcut([string]$TrayExePath, [string]$IconPath) {
    if (-not (Test-Path $TrayExePath)) {
        Write-InstallLog "tray.shortcut.skipped" "Atalho do Menu Iniciar nao criado porque o Tray esta ausente." @{ tray_exe = $TrayExePath }
        Add-ReportWarning "TRAY_SHORTCUT_SKIPPED" "Atalho do Menu Iniciar nao criado porque o Tray esta ausente." @{ tray_exe = $TrayExePath }
        return
    }
    $shortcutPath = Get-StartMenuShortcutPath
    $existed = Test-Path $shortcutPath
    try {
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $shortcutPath) | Out-Null
        $shell = New-Object -ComObject WScript.Shell
        $shortcut = $shell.CreateShortcut($shortcutPath)
        $shortcut.TargetPath = $TrayExePath
        $shortcut.WorkingDirectory = Split-Path -Parent $TrayExePath
        $shortcut.Description = "NightOwl"
        if (Test-Path $IconPath) {
            $shortcut.IconLocation = $IconPath
        }
        $shortcut.Save()
        $eventType = if ($existed) { "tray.shortcut.repaired" } else { "tray.shortcut.created" }
        Write-InstallLog $eventType "Atalho NightOwl do Menu Iniciar configurado." @{ shortcut = $shortcutPath; target = $TrayExePath; icon = $IconPath }
        Add-ReportAction $eventType @{ shortcut = $shortcutPath; target = $TrayExePath; icon = $IconPath }
    }
    catch {
        Write-InstallLog "tray.shortcut.failed" "Falha ao criar atalho NightOwl no Menu Iniciar." @{ shortcut = $shortcutPath; error = $_.Exception.Message }
        Add-ReportWarning "TRAY_SHORTCUT_FAILED" "Falha ao criar atalho NightOwl no Menu Iniciar." @{ shortcut = $shortcutPath; error = $_.Exception.Message }
    }
}

function Test-SameWindowsPath([string]$Actual, [string]$Expected) {
    if ([string]::IsNullOrWhiteSpace($Actual) -or [string]::IsNullOrWhiteSpace($Expected)) { return $false }
    try {
        $actualPath = [System.IO.Path]::GetFullPath($Actual.Trim('"'))
        $expectedPath = [System.IO.Path]::GetFullPath($Expected.Trim('"'))
        return [string]::Equals($actualPath, $expectedPath, [System.StringComparison]::OrdinalIgnoreCase)
    }
    catch {
        return [string]::Equals($Actual.Trim('"'), $Expected.Trim('"'), [System.StringComparison]::OrdinalIgnoreCase)
    }
}

function Test-InteractiveUsersPrincipal([string]$GroupId) {
    if ([string]::IsNullOrWhiteSpace($GroupId)) { return $false }
    if ([string]::Equals($GroupId, "S-1-5-4", [System.StringComparison]::OrdinalIgnoreCase)) { return $true }
    try {
        $sid = (New-Object System.Security.Principal.NTAccount($GroupId)).Translate([System.Security.Principal.SecurityIdentifier]).Value
        return [string]::Equals($sid, "S-1-5-4", [System.StringComparison]::OrdinalIgnoreCase)
    }
    catch {
        return $false
    }
}

function Test-TrayTaskXmlValid([string]$TaskXml, [string]$TrayExePath) {
    if ([string]::IsNullOrWhiteSpace($TaskXml)) { return $false }
    try {
        [xml]$xml = $TaskXml
        $logonTrigger = Select-Xml -Xml $xml -XPath "//*[local-name()='LogonTrigger']" -ErrorAction Stop
        $groupId = Select-Xml -Xml $xml -XPath "//*[local-name()='Principals']/*[local-name()='Principal']/*[local-name()='GroupId']" -ErrorAction Stop
        $instances = Select-Xml -Xml $xml -XPath "//*[local-name()='Settings']/*[local-name()='MultipleInstancesPolicy']" -ErrorAction Stop
        $commands = Select-Xml -Xml $xml -XPath "//*[local-name()='Actions']/*[local-name()='Exec']/*[local-name()='Command']" -ErrorAction Stop

        $hasLogonTrigger = @($logonTrigger).Count -gt 0
        $hasInteractivePrincipal = @($groupId | Where-Object { Test-InteractiveUsersPrincipal ([string]$_.Node.InnerText) }).Count -gt 0
        $hasParallelSessions = @($instances | Where-Object { [string]$_.Node.InnerText -eq "Parallel" }).Count -gt 0
        $hasTrayAction = @($commands | Where-Object { Test-SameWindowsPath ([string]$_.Node.InnerText) $TrayExePath }).Count -gt 0
        return ($hasLogonTrigger -and $hasInteractivePrincipal -and $hasParallelSessions -and $hasTrayAction)
    }
    catch {
        return $false
    }
}

function Test-TrayTaskCimValid($Task, [string]$TrayExePath) {
    if (-not $Task) { return $false }
    $hasLogonTrigger = @($Task.Triggers | Where-Object { $_.CimClass.CimClassName -match "LogonTrigger" -or $_.ToString() -match "LogonTrigger" }).Count -gt 0
    $hasInteractivePrincipal = @($Task.Principal | Where-Object { Test-InteractiveUsersPrincipal ([string]$_.GroupId) }).Count -gt 0
    $hasParallelSessions = $Task.Settings.MultipleInstances -eq "Parallel"
    $hasTrayAction = @($Task.Actions | Where-Object { Test-SameWindowsPath ([string]$_.Execute) $TrayExePath }).Count -gt 0
    return ($hasLogonTrigger -and $hasInteractivePrincipal -and $hasParallelSessions -and $hasTrayAction)
}

function Test-TrayTaskValid([string]$TaskName, [string]$TrayExePath) {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $task) { return $false }
    try {
        $taskXml = Export-ScheduledTask -TaskName $TaskName -ErrorAction Stop
        if (Test-TrayTaskXmlValid -TaskXml $taskXml -TrayExePath $TrayExePath) {
            return $true
        }
    }
    catch {
        Write-InstallLog "tray.task.validation_xml_failed" "Falha ao exportar XML da tarefa Tray; usando validacao CIM como fallback." @{ task = $TaskName; error = $_.Exception.Message }
    }
    return (Test-TrayTaskCimValid -Task $task -TrayExePath $TrayExePath)
}

function Test-RecentHeartbeat([string]$LogPath) {
    if (-not (Test-Path $LogPath)) { return $false }
    $since = (Get-Date).ToUniversalTime().AddMinutes(-10)
    $lines = Get-Content -Path $LogPath -Tail 300 -ErrorAction SilentlyContinue
    foreach ($line in $lines) {
        try {
            $record = $line | ConvertFrom-Json
            if ($record.event_type -eq "heartbeat.sent" -and ([datetime]$record.timestamp) -ge $since) {
                return $true
            }
        }
        catch {}
    }
    return $false
}

$script:Operation = Get-OperationName
$script:Report = New-OperationReport -Operation $script:Operation
try {
Assert-Elevated
Acquire-UpdaterLockOrThrow
Assert-ForceRecoveryAllowed
Assert-NoActiveUpdate

if ($NonInteractive) {
    $NoGui = $true
}

$serverBase = Normalize-ServerUrl $ServerUrl
if ([string]::IsNullOrWhiteSpace($serverBase)) {
    throw "ServerUrl e obrigatorio."
}

$scriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$sourcePath = $scriptRoot
$configPath = [string]$script:NightOwlPaths.ConfigPath
$legacyConfigPath = [string]$script:NightOwlPaths.LegacyConfigPath
$statePath = [string]$script:NightOwlPaths.StatePath
$legacyStatePath = [string]$script:NightOwlPaths.LegacyStatePath
$logPath = [string]$script:NightOwlPaths.AgentLog
$enrollResponse = $null
$existingInstallation = Test-Path (Join-Path $InstallPath "NightOwl.Agent.Windows.exe")
Write-InstallLog ("operation.{0}.started" -f $script:Operation) "Operacao do agente iniciada." @{
    operation = $script:Operation
    server_url = $serverBase
    install_path = $InstallPath
    existing_installation = $existingInstallation
    force_recovery = [bool]$ForceRecovery
}
Add-ReportAction "operation.started" @{ server_url = $serverBase; install_path = $InstallPath; existing_installation = $existingInstallation }

$directories = @(
    [string]$script:NightOwlPaths.Root,
    $InstallPath,
    [string]$script:NightOwlPaths.ConfigDir,
    [string]$script:NightOwlPaths.IdentityDir,
    [string]$script:NightOwlPaths.StateDir,
    [string]$script:NightOwlPaths.PendingResultsPath,
    [string]$script:NightOwlPaths.Trust,
    [string]$script:NightOwlPaths.Logs,
    [string]$script:NightOwlPaths.TrustBackups,
    [string]$script:NightOwlPaths.TrustDownloads,
    [string]$script:NightOwlPaths.Packages,
    [string]$script:NightOwlPaths.Cache,
    [string]$script:NightOwlPaths.Updates,
    [string]$script:NightOwlPaths.UpdatesDownloads,
    [string]$script:NightOwlPaths.UpdatesStaging,
    [string]$script:NightOwlPaths.UpdatesBackup,
    [string]$script:NightOwlPaths.UpdatesPending,
    [string]$script:NightOwlPaths.UpdatesRunner,
    [string]$script:NightOwlPaths.Diagnostics
)
foreach ($dir in $directories) {
    $existed = Test-Path $dir
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    if (-not $existed) {
        Write-InstallLog "path.directory.created" "Diretorio criado." @{ path = $dir }
        Add-ReportAction "directory.created" @{ path = $dir }
    }
}
Set-NightOwlSecureAcl -Paths @(
    [string]$script:NightOwlPaths.Root,
    $InstallPath,
    [string]$script:NightOwlPaths.ConfigDir,
    [string]$script:NightOwlPaths.IdentityDir,
    [string]$script:NightOwlPaths.StateDir,
    [string]$script:NightOwlPaths.PendingResultsPath,
    [string]$script:NightOwlPaths.Trust,
    [string]$script:NightOwlPaths.Logs
) -AllowUsersRead
Set-NightOwlSecureAcl -Paths @(
    [string]$script:NightOwlPaths.Updates,
    [string]$script:NightOwlPaths.UpdatesDownloads,
    [string]$script:NightOwlPaths.UpdatesStaging,
    [string]$script:NightOwlPaths.UpdatesBackup,
    [string]$script:NightOwlPaths.UpdatesPending,
    [string]$script:NightOwlPaths.UpdatesRunner,
    [string]$script:NightOwlPaths.Diagnostics,
    [string]$script:NightOwlPaths.TrustBackups,
    [string]$script:NightOwlPaths.TrustDownloads,
    [string]$script:NightOwlPaths.Packages,
    [string]$script:NightOwlPaths.Cache
)

if ($PrepareWinRM) {
    $winrmPreparation = Invoke-OptionalWinRMPreparation -Sources $WinRMAllowedSources
    Add-ReportAction 'winrm.preparation' @{ result = $winrmPreparation }
    Write-InstallLog 'winrm.preparation' 'Resultado da preparacao opcional WinRM.' @{ result = $winrmPreparation }
    $winrmStepStatus = if ($winrmPreparation -in @('already_configured','firewall_prepared')) { 'OK' } else { 'WARN' }
    Write-Step $winrmStepStatus ("Preparacao WinRM: {0}" -f $winrmPreparation)
}

$configInvalidCode = if ($script:Operation -eq "repair") { "REPAIR_CONFIG_INVALID" } else { "INSTALL_CONFIG_INVALID" }
$identityInvalidCode = if ($script:Operation -eq "repair") { "REPAIR_IDENTITY_INVALID" } else { "INSTALL_IDENTITY_INVALID" }
Repair-JsonFileIfInvalid -Path $configPath -ErrorCode $configInvalidCode
Repair-JsonFileIfInvalid -Path ([string]$script:NightOwlPaths.IdentityPath) -ErrorCode $identityInvalidCode

$preservedConfig = Read-JsonFile $configPath
if ($null -eq $preservedConfig -and (Test-Path $legacyConfigPath)) {
    Copy-Item -Path $legacyConfigPath -Destination $configPath -Force
    Write-InstallLog "path.file.migrated" "Config legado copiado para Config." @{ source = $legacyConfigPath; destination = $configPath }
    $preservedConfig = Read-JsonFile $configPath
}
elseif (Test-Path $legacyConfigPath) {
    Write-InstallLog "path.legacy.preserved" "Config legado preservado; Config ja existe." @{ legacy_path = $legacyConfigPath; config_path = $configPath }
}

$serverChangedExplicitly = $PSBoundParameters.ContainsKey('ServerUrl') -and
    -not [string]::IsNullOrWhiteSpace((Get-ConfigServerUrl $preservedConfig)) -and
    (Normalize-ServerUrl (Get-ConfigServerUrl $preservedConfig)) -ne $serverBase
$existingToken = Get-ConfigAgentToken $preservedConfig
$existingServer = Get-ConfigServerUrl $preservedConfig
if (-not [string]::IsNullOrWhiteSpace($existingServer) -and (-not $PSBoundParameters.ContainsKey('ServerUrl'))) {
    $serverBase = Normalize-ServerUrl $existingServer
}


$localExe = Join-Path $sourcePath "NightOwl.Agent.Windows.exe"
$tempPackageDir = $null
if (-not (Test-Path $localExe) -or -not [string]::IsNullOrWhiteSpace($PackageUrl)) {
    $resolvedPackageUrl = Get-PackageUrl -Base $serverBase -ExplicitPackageUrl $PackageUrl
    $tempPackageDir = Join-Path $env:TEMP ("NightOwlAgentPackage-" + [guid]::NewGuid().ToString("N"))
    $sourcePath = Download-AgentPackage -Url $resolvedPackageUrl -WorkDir $tempPackageDir
    Write-Step "OK" "Modo download HTTPS ativo"
}
else {
    Write-Step "OK" "Modo local/offline ativo"
}

$releaseMetadata = Resolve-InstallerReleaseMetadata -SourcePath $sourcePath
Write-InstallLog "release.metadata.resolved" "Metadata da release resolvida para instalacao." @{
    version = [string]$releaseMetadata.version
    channel = [string]$releaseMetadata.channel
    package_sha256 = [string]$releaseMetadata.packageSha256
    source = [string]$releaseMetadata.source
}

# A no-op is allowed only after signed package validation and under the existing
# update lock. Explicit configuration/lifecycle changes still take the full path.
$noOpAllowedParameters = @('ServerUrl','PackageUrl','TrustedPublicKeysPath','ExpectedVersion','ExpectedChannel',
    'ExpectedPackageSha256','ExpectedReleaseId','ExpectedGitCommit','InstallPath','ServiceName','DisplayName',
    'InstallAsService','RunCheck','NoGui','NonInteractive','Install','Repair','DebugLog','PrepareWinRM','WinRMAllowedSources')
$noOpHasOtherParameters = @($PSBoundParameters.Keys | Where-Object { $_ -notin $noOpAllowedParameters }).Count -gt 0
if ($existingInstallation -and $InstallAsService -and -not $noOpHasOtherParameters -and
    $null -ne $script:ValidatedReleaseMetadata -and -not $serverChangedExplicitly -and
    -not [string]::IsNullOrWhiteSpace($existingToken) -and -not [string]::IsNullOrWhiteSpace($existingServer) -and
    (Normalize-ServerUrl $existingServer) -eq $serverBase -and
    [string]::IsNullOrWhiteSpace($EnrollmentToken) -and [string]::IsNullOrWhiteSpace($AgentToken) -and
    [string]::IsNullOrWhiteSpace($ManualValidationToken)) {
    $noOpId = Get-JsonProperty $preservedConfig @('machineId', 'machine_id')
    $noOpIdentity = Read-JsonFile ([string]$script:NightOwlPaths.IdentityPath)
    $noOpState = Read-JsonFile $statePath
    if ((Test-MachineId $noOpId) -and (Get-JsonProperty $noOpIdentity @('machine_id', 'machineId')) -eq $noOpId -and
        (Test-NoOpHeartbeat $noOpState $noOpId) -and
        (Test-NoOpServiceBinding $ServiceName (Join-Path $InstallPath 'NightOwl.Agent.Windows.exe')) -and
        (Test-PayloadUnchanged $sourcePath $InstallPath)) {
        $noOpHealth = @(Test-AgentLifecycleHealth -Name $ServiceName -ConfigPath $configPath `
            -IdentityPath ([string]$script:NightOwlPaths.IdentityPath) -ExpectedMachineId $noOpId `
            -ExePath (Join-Path $InstallPath 'NightOwl.Agent.Windows.exe') -VersionPath (Join-Path $InstallPath 'agent.version.json') `
            -ExpectedReleaseMetadata $releaseMetadata -LegacyConfigPath $legacyConfigPath -RequireNoLegacyConfig:$false `
            -RequireTrayTask:$true -TrayTaskName 'NightOwl Agent Tray' -TrayExePath (Join-Path $InstallPath 'NightOwl.Agent.Tray.exe') `
            -StartMenuShortcutPath (Get-StartMenuShortcutPath))
        if ($noOpHealth.Count -eq 0) {
            $script:Report.machine_id = Protect-SecretValue $noOpId
            $script:Report.identity_preserved = $true
            $script:Report.previous_version = [string]$releaseMetadata.version
            $script:Report.installed_version = [string]$releaseMetadata.version
            Add-ReportAction 'operation.unchanged' @{ reason = 'verified_payload_and_recent_health' }
            Write-OperationReport -Status 'completed'
            Write-Step 'OK' 'Pacote e instalacao saudavel ja correspondem; nenhuma parada necessaria.'
            return
        }
    }
}

if ((-not (Test-Path $statePath)) -and (Test-Path $legacyStatePath)) {
    Copy-Item -Path $legacyStatePath -Destination $statePath -Force
    Write-InstallLog "path.file.migrated" "State legado copiado para State." @{ source = $legacyStatePath; destination = $statePath }
}

$identity = Resolve-MachineId -ConfigPath $configPath -StatePath $statePath
$machineId = $identity.Value
$identitySource = $identity.Source
$existingIdentity = Read-JsonFile ([string]$script:NightOwlPaths.IdentityPath)
$existingIdentityMachineId = Get-JsonProperty $existingIdentity @("machine_id", "machineId")
if ((Test-MachineId $machineId) -and (Test-MachineId $existingIdentityMachineId) -and $existingIdentityMachineId -ne $machineId) {
    Preserve-File -Path ([string]$script:NightOwlPaths.IdentityPath) -Reason "REPAIR_IDENTITY_CONFLICT" | Out-Null
    Write-InstallLog "identity.conflict" "Conflito entre Config/State e Identity; Config/State sera fonte de verdade." @{
        config_or_state_machine_id = (Protect-SecretValue $machineId)
        identity_machine_id = (Protect-SecretValue $existingIdentityMachineId)
    }
    Add-ReportWarning "REPAIR_IDENTITY_CONFLICT" "Conflito de machine_id; Config/State preservado como fonte operacional." @{}
}
$script:Report.machine_id = Protect-SecretValue $machineId
$script:Report.identity_preserved = Test-MachineId $machineId

$isDeploymentEnrollment = (-not [string]::IsNullOrWhiteSpace($EnrollmentToken) -and $EnrollmentToken.StartsWith("deploy_"))

if (-not [string]::IsNullOrWhiteSpace($EnrollmentToken) -and $EnrollmentToken.StartsWith("rmm_live_")) {
    Write-Step "WARN" "EnrollmentToken parece ser agent token legado/dev; usando como AgentToken."
    $AgentToken = $EnrollmentToken
}
elseif ((-not $isDeploymentEnrollment) -and [string]::IsNullOrWhiteSpace($AgentToken) -and -not [string]::IsNullOrWhiteSpace($existingToken) -and (Test-MachineId $machineId)) {
    $AgentToken = $existingToken
    Write-Step "OK" "Identidade existente preservada; enrollment nao sera executado"
    Write-InstallLog "identity.preserved" "Token e machine_id existentes preservados." @{
        machine_id = (Protect-SecretValue $machineId)
        operation = $script:Operation
    }
    Add-ReportAction "identity.preserved" @{ source = $identitySource }
}
elseif ([string]::IsNullOrWhiteSpace($AgentToken)) {
    Write-Step "OK" "Executando enrollment no servidor NightOwl"
    $enrollResponse = Invoke-NightOwlEnrollment -BaseUrl $serverBase -EnrollmentTokenValue $EnrollmentToken -ManualTokenValue $ManualValidationToken -MachineId $machineId -InstallPath $InstallPath -AgentVersion ([string]$releaseMetadata.version) -NoGuiMode:$NoGui -CurrentAgentToken $existingToken
    $script:Report.enrollment_performed = $true
    if ($enrollResponse.agent_token) {
        $AgentToken = [string]$enrollResponse.agent_token
    }
    if ($enrollResponse.machine_id -and -not (Test-MachineId $machineId)) {
        $machineId = [string]$enrollResponse.machine_id
        $identitySource = "enrollment"
    }
    if ($enrollResponse.config) {
        Write-Step "OK" "Config de intervalos recebida do servidor"
    }
    if ($isDeploymentEnrollment) {
        Save-AgentCredentialCheckpoint -Path $configPath -ExistingConfig $preservedConfig -AgentTokenValue $AgentToken -MachineIdValue $machineId -ServerBaseValue $serverBase -VersionValue (Read-AgentVersion -InstallDir $InstallPath -Config $preservedConfig) -ServerChanged $serverChangedExplicitly
        Write-InstallLog "credential.persisted" "Credencial de deployment persistida antes da instalacao." @{
            machine_id = (Protect-SecretValue $machineId)
            credential_source = if ($existingToken -eq $AgentToken) { "preserved" } else { "recovered" }
        }
        Add-ReportAction "credential.persisted" @{ source = "deployment"; recovered = ($existingToken -ne $AgentToken) }
    }
}

if ([string]::IsNullOrWhiteSpace($AgentToken)) {
    throw "AgentToken nao configurado. Verifique o enrollment token ou informe -AgentToken em modo legado/dev."
}

$previousVersion = Read-AgentVersion -InstallDir $InstallPath -Config $preservedConfig
if ($existingInstallation) {
    $script:BinaryBackupPath = New-InstallBinaryBackup -Path $InstallPath
}
if ($InstallAsService) {
    Invoke-ReinstallQuiesce -RootPath $InstallPath -Name $ServiceName
}

$script:BinaryReplacementStarted = $existingInstallation
Copy-AgentBinaries -SourceDir $sourcePath -DestinationDir $InstallPath
$exePath = Join-Path $InstallPath "NightOwl.Agent.Windows.exe"
if (-not (Test-Path $exePath)) {
    throw "Executavel do agente nao encontrado apos copia: $exePath"
}
$trayExePath = Join-Path $InstallPath "NightOwl.Agent.Tray.exe"
$iconPath = Join-Path $InstallPath "assets\icons\NightOwl.ico"
Write-Step "OK" "Arquivos copiados"
if (-not (Test-Path $trayExePath)) {
    Write-Step "WARN" "NightOwl.Agent.Tray.exe nao encontrado no pacote"
}
if (-not (Test-Path $iconPath)) {
    Write-Step "WARN" "NightOwl.ico nao encontrado no pacote em assets\\icons"
    Write-InstallLog "tray.icon.missing" "Icone NightOwl nao encontrado no caminho esperado." @{ icon_path = $iconPath }
}

$packageVersion = [string]$releaseMetadata.version
$script:Report.previous_version = $previousVersion
$script:Report.installed_version = $packageVersion

$existingConfig = $preservedConfig
if ($null -eq $existingConfig) {
    $existingConfig = [pscustomobject]@{}
}

$config = [ordered]@{
    agentToken = $AgentToken
    machineId = $machineId
    agentVersion = $packageVersion
    serverBaseUrl = $serverBase
    heartbeatUrl = Join-AgentUrl $serverBase "/api/agent/heartbeat/"
    collectUrl = Join-AgentUrl $serverBase "/api/agent/collect/"
    jobsPullUrl = Join-AgentUrl $serverBase "/api/agent/jobs/pull/"
    jobsResultUrl = Join-AgentUrl $serverBase "/api/agent/jobs/result/"
    intervals = [ordered]@{
        heartbeatSeconds = if ($enrollResponse.config.heartbeat_seconds) { [int]$enrollResponse.config.heartbeat_seconds } else { 300 }
        collectSeconds = if ($enrollResponse.config.collect_seconds) { [int]$enrollResponse.config.collect_seconds } else { 3600 }
        jobsSeconds = if ($enrollResponse.config.jobs_seconds) { [int]$enrollResponse.config.jobs_seconds } else { 10 }
    }
    logPath = $logPath
    statePath = $statePath
    pendingResultsPath = [string]$script:NightOwlPaths.PendingResultsPath
    installPath = $InstallPath
    packagesPath = [string]$script:NightOwlPaths.Packages
    cachePath = [string]$script:NightOwlPaths.Cache
    jobsPath = [string]$script:NightOwlPaths.StateDir
    allowedJobTypes = @("ping", "collect_logs", "collect_disks", "collect_software", "collect_security", "windows_update_scan", "force_inventory", "update_agent", "update_trusted_release_keys", "repair_agent", "restart_agent", "uninstall_agent", "collect_printers", "operational_action", "collect_services")
    configMigrationVersion = 9
    operationalActionsEnabled = $true
    allowedOperationalActions = @("flush_dns", "query_service", "run_approved_script", "start_service", "stop_service", "restart_service", "gpupdate", "windows_update_install", "disk_cleanup", "windows_restart", "printer_profile_operation")
    windowsUpdateInstallEnabled = $true
    approvedScriptsEnabled = $true
    allowedScriptVersions = @("environment_diagnostic:1", "connectivity_dns:1", "connectivity_dns:2", "domain_secure_channel:1", "domain_secure_channel:2", "printer_spooler:1", "printer_spooler:2", "storage_diagnostic:1", "storage_diagnostic:2")
    administrativeActionsEnabled = $true
    allowedServiceOperations = @{}
    allowComputerPolicyRefresh = $true
    remoteTerminalTransportEnabled = $true
    terminalAdministrativeAuthenticationEnabled = $true
    terminalConPtyEnabled = $true
    terminalServiceConsentHomologated = $true
}
$config = Merge-AgentRuntimeConfig $config $preservedConfig $serverChangedExplicitly
Save-AgentConfig -Path $configPath -Config $config
if (-not $existingInstallation -and (Test-Path $legacyConfigPath)) {
    Remove-Item -Path $legacyConfigPath -Force
    Write-InstallLog "path.legacy_config.removed" "Config legado removido durante instalacao limpa; Config canonico e a fonte de verdade." @{ legacy_path = $legacyConfigPath; config_path = $configPath }
}
Write-StateMachineId -Path $statePath -MachineId $machineId
$identityInfo = [ordered]@{
    machine_id = $machineId
    source = $identitySource
    updated_at = (Get-Date).ToUniversalTime().ToString("o")
}
$identityInfo | ConvertTo-Json -Depth 5 | Set-Content -Path ([string]$script:NightOwlPaths.IdentityPath) -Encoding UTF8
$versionInfo = [ordered]@{
    version = $packageVersion
    installedAt = (Get-Date).ToUniversalTime().ToString("o")
    channel = [string]$releaseMetadata.channel
    packageSha256 = [string]$releaseMetadata.packageSha256
    packageSize = [long]$releaseMetadata.packageSize
    releaseId = [string]$releaseMetadata.releaseId
    buildId = [string]$releaseMetadata.buildId
    gitCommit = [string]$releaseMetadata.gitCommit
    updatedBy = "installer"
}
$versionInfo | ConvertTo-Json -Depth 5 | Set-Content -Path (Join-Path $InstallPath "agent.version.json") -Encoding UTF8
Write-Step "OK" "Configuracao atualizada"
Write-Step "OK" ("Machine ID: {0} ({1})" -f $machineId, $identitySource)

if ($DisablePowerShellAgent) {
    $legacyTask = Get-ScheduledTask -TaskName "RMM-Agent-Heartbeat" -ErrorAction SilentlyContinue
    if ($legacyTask) {
        Disable-ScheduledTask -TaskName "RMM-Agent-Heartbeat" | Out-Null
        Write-Step "OK" "Tarefa PowerShell legada desabilitada"
    }
}
elseif ($KeepPowerShellAgent) {
    Write-Step "OK" "Agente PowerShell legado preservado"
}

if ($InstallAsService) {
    Install-OrUpdateService -Name $ServiceName -Display $DisplayName -ExePath $exePath
    Install-OrUpdateHealthcheckTask -UpdaterExePath (Join-Path $InstallPath "NightOwl.Agent.Updater.exe")
    Write-Step "OK" "Servico instalado"
    if ($StartService) {
        Start-Service -Name $ServiceName
        Start-Sleep -Seconds 3
        Write-Step "OK" "Servico iniciado"
    }
}

if (-not $NoTray) {
    Install-OrUpdateTrayTask -TrayExePath $trayExePath
    Install-OrRepairStartMenuShortcut -TrayExePath $trayExePath -IconPath $iconPath
    Start-TrayTaskIfInteractive -TaskName "NightOwl Agent Tray" -ForceStart:$StartTray
}
else {
    Write-Step "OK" "Tray app nao configurado por opcao -NoTray"
}

if ($RunCheck) {
    $service = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
    if ($service) {
        Write-Step "OK" ("Service status: {0}" -f $service.Status)
        $serviceInfo = Get-CimInstance Win32_Service -Filter "Name='$ServiceName'" -ErrorAction SilentlyContinue
        if ($serviceInfo) {
            Write-Step "OK" ("Service startup type: {0}" -f $serviceInfo.StartMode)
            Write-Step "OK" ("Service account: {0}" -f $serviceInfo.StartName)
            Write-Step "OK" ("Service executable: {0}" -f $serviceInfo.PathName)
        }
    }
    else {
        Write-Step "WARN" "Servico nao encontrado"
    }
    if (Test-Path $configPath) { Write-Step "OK" "Config existe" } else { Write-Step "FAIL" "Config ausente" }
    if (-not $NoTray) {
        $shortcutPath = Get-StartMenuShortcutPath
        if (Test-Path $trayExePath) { Write-Step "OK" "tray_binary_exists=true" } else { Write-Step "WARN" "tray_binary_exists=false" }
        if (Test-Path $iconPath) { Write-Step "OK" "NightOwl.ico existe em assets\\icons" } else { Write-Step "WARN" "NightOwl.ico ausente em assets\\icons" }
        $trayTask = Get-ScheduledTask -TaskName "NightOwl Agent Tray" -ErrorAction SilentlyContinue
        if ($trayTask) { Write-Step "OK" "tray_task_exists=true" } else { Write-Step "WARN" "tray_task_exists=false" }
        if (Test-TrayTaskValid -TaskName "NightOwl Agent Tray" -TrayExePath $trayExePath) { Write-Step "OK" "tray_task_valid=true" } else { Write-Step "WARN" "tray_task_valid=false" }
        if (Test-Path $shortcutPath) { Write-Step "OK" "start_menu_shortcut_exists=true" } else { Write-Step "WARN" "start_menu_shortcut_exists=false" }
    }
    if ([string]::IsNullOrWhiteSpace($AgentToken) -or $AgentToken -eq "TOKEN") { Write-Step "FAIL" "Token invalido/placeholder" } else { Write-Step "OK" "Token configurado" }
    if (Test-Path $logPath) { Write-Step "OK" "Log existe" } else { New-Item -ItemType File -Force -Path $logPath | Out-Null; Write-Step "OK" "Log criado" }
    try {
        Invoke-WebRequest -Method Head -Uri (Join-AgentUrl $serverBase "/api/agent/heartbeat/") -TimeoutSec 10 | Out-Null
        Write-Step "OK" "Endpoint heartbeat acessivel"
    }
    catch {
        Write-Step "WARN" "Heartbeat nao validado via HEAD; o endpoint pode aceitar apenas POST"
    }
    if (Test-RecentHeartbeat $logPath) {
        Write-Step "OK" "Heartbeat recente encontrado no log"
    }
    else {
        Write-Step "WARN" "Heartbeat recente ainda nao encontrado; aguarde o ciclo do servico"
    }
}

$healthErrors = Test-AgentLifecycleHealth `
    -Name $ServiceName `
    -ConfigPath $configPath `
    -IdentityPath ([string]$script:NightOwlPaths.IdentityPath) `
    -ExpectedMachineId $machineId `
    -ExePath $exePath `
    -VersionPath (Join-Path $InstallPath "agent.version.json") `
    -ExpectedReleaseMetadata $releaseMetadata `
    -LegacyConfigPath $legacyConfigPath `
    -RequireNoLegacyConfig:(-not $existingInstallation -and $script:Operation -eq "install") `
    -RequireTrayTask:(-not $NoTray) `
    -TrayTaskName "NightOwl Agent Tray" `
    -TrayExePath $trayExePath `
    -StartMenuShortcutPath (Get-StartMenuShortcutPath)
if ($healthErrors.Count -gt 0) {
    $healthCode = switch ($script:Operation) {
        "repair" { "REPAIR_HEALTHCHECK_FAILED" }
        "reinstall" { "REPAIR_HEALTHCHECK_FAILED" }
        default { "INSTALL_HEALTHCHECK_FAILED" }
    }
    Add-ReportWarning $healthCode "Health check local encontrou pendencias." @{ errors = $healthErrors }
    Write-InstallLog "operation.healthcheck.failed" "Health check local encontrou pendencias." @{ operation = $script:Operation; errors = $healthErrors; error_code = $healthCode }
    throw ("{0}: {1}" -f $healthCode, ($healthErrors -join ","))
}
else {
    Add-ReportAction "healthcheck.ok" @{ service_name = $ServiceName; version = $packageVersion }
    Write-InstallLog "operation.healthcheck.ok" "Health check local concluido." @{ operation = $script:Operation; service_name = $ServiceName; version = $packageVersion }
}

Write-InstalledState -Path $statePath -MachineId $machineId

Write-OperationReport -Status "completed"
Write-InstallLog ("operation.{0}.completed" -f $script:Operation) "Operacao do agente concluida." @{ operation = $script:Operation; version = $packageVersion; machine_id = (Protect-SecretValue $machineId) }
Write-Step "OK" ("Operacao concluida: {0}" -f $script:Operation)
}
catch {
    $message = $_.Exception.Message
    $code = if ($message -match "^([A-Z0-9_]+):") { $matches[1] } else { Get-OperationErrorCode "UNEXPECTED_ERROR" }
    if ($script:BinaryReplacementStarted -and $code -eq "INSTALL_BINARY_REPLACE_FAILED" -and -not $script:BinaryRollbackAttempted) {
        try {
            Restore-InstallBinaryBackup -BackupPath $script:BinaryBackupPath -Path $InstallPath -Name $ServiceName
            if ($StartService -and (Test-Path (Join-Path $InstallPath "NightOwl.Agent.Windows.exe"))) {
                Install-OrUpdateService -Name $ServiceName -Display $DisplayName -ExePath (Join-Path $InstallPath "NightOwl.Agent.Windows.exe")
                Start-Service -Name $ServiceName -ErrorAction SilentlyContinue
                Write-InstallLog "reinstall.rollback.service_restored" "Servico restaurado apos rollback dos binarios." @{ service_name = $ServiceName }
            }
        }
        catch {
            if ($null -ne $script:Report) { $script:Report.rollback_success = $false }
            Write-InstallLog "reinstall.rollback.failed" "Falha ao restaurar binarios apos erro de substituicao." @{ error = $_.Exception.Message; backup_path = $script:BinaryBackupPath; install_path = $InstallPath }
            Add-ReportWarning "REINSTALL_ROLLBACK_FAILED" "Falha ao restaurar binarios apos erro de substituicao." @{ error = $_.Exception.Message }
        }
    }
    Write-InstallLog ("operation.{0}.failed" -f $script:Operation) "Operacao do agente falhou." @{ operation = $script:Operation; error_code = $code; error = $message }
    Write-OperationReport -Status "failed" -ErrorCode $code -ErrorMessage $message
    throw
}
finally {
    Release-UpdaterLock
    if ($tempPackageDir -and (Test-Path $tempPackageDir)) {
        Remove-Item -Path $tempPackageDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
