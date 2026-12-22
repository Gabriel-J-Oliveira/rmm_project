param(
    [string]$ServiceName = "NightOwlAgentDotNet",
    [string]$RootPath = "",
    [string]$InstallPath = "",
    [switch]$Purge,
    [switch]$Force,
    [switch]$NonInteractive,
    [switch]$RemoveData
)

$ErrorActionPreference = "Stop"

function New-NightOwlPaths([string]$RequestedRoot, [string]$RequestedInstallPath) {
    $root = if ([string]::IsNullOrWhiteSpace($RequestedRoot)) {
        if ([string]::IsNullOrWhiteSpace($env:NIGHTOWL_HOME)) { "C:\ProgramData\NightOwl" } else { $env:NIGHTOWL_HOME }
    } else {
        $RequestedRoot
    }
    $install = if ([string]::IsNullOrWhiteSpace($RequestedInstallPath)) { Join-Path $root "AgentDotNet" } else { $RequestedInstallPath }
    $state = Join-Path $root "State"
    $logs = Join-Path $root "Logs"
    $diagnostics = Join-Path $root "Diagnostics"
    return [ordered]@{
        Root = $root
        Install = $install
        Config = Join-Path $root "Config"
        Identity = Join-Path $root "Identity"
        State = $state
        Logs = $logs
        Diagnostics = $diagnostics
        Updates = Join-Path $root "Updates"
        Packages = Join-Path $root "Packages"
        Cache = Join-Path $root "Cache"
        ConfigPath = Join-Path (Join-Path $root "Config") "agent.config.json"
        IdentityPath = Join-Path (Join-Path $root "Identity") "agent.identity.json"
        StatePath = Join-Path $state "agent.state.json"
        PendingResultsPath = Join-Path $state "pending-results"
        UpdateStatePath = Join-Path $state "update-state.json"
        LogPath = Join-Path $logs "service-install.log"
    }
}

$script:Paths = New-NightOwlPaths -RequestedRoot $RootPath -RequestedInstallPath $InstallPath
$InstallPath = [string]$script:Paths.Install
$script:Operation = if ($Purge) { "purge" } else { "uninstall" }
$script:LifecycleErrorCodes = @(
    "UNINSTALL_SERVICE_REMOVE_FAILED",
    "UNINSTALL_UPDATE_IN_PROGRESS",
    "UNINSTALL_BACKEND_NOTIFY_FAILED",
    "PURGE_CONFIRMATION_REQUIRED",
    "PURGE_UPDATE_IN_PROGRESS",
    "PURGE_REVOKE_FAILED"
)
$script:Report = [ordered]@{
    operation = $script:Operation
    started_at = (Get-Date).ToUniversalTime().ToString("o")
    completed_at = $null
    status = "running"
    installed_version = ""
    previous_version = ""
    machine_id = ""
    identity_preserved = -not $Purge
    enrollment_performed = $false
    service_status = ""
    actions = New-Object System.Collections.ArrayList
    warnings = New-Object System.Collections.ArrayList
    error_code = ""
    error_message = ""
}
$script:UpdateMutex = $null
$script:UpdateMutexAcquired = $false

function Write-Step($Status, $Message) {
    Write-Host ("[{0}] {1}" -f $Status, $Message)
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

function Write-UninstallLog($EventType, $Message, $Metadata = @{}) {
    try {
        New-Item -ItemType Directory -Force -Path ([string]$script:Paths.Logs) | Out-Null
        $entry = [ordered]@{
            timestamp = (Get-Date).ToUniversalTime().ToString("o")
            event_type = $EventType
            message = $Message
            metadata = $Metadata
        }
        Write-NightOwlBoundedLog -Path ([string]$script:Paths.LogPath) -Json ($entry | ConvertTo-Json -Depth 6 -Compress)
    }
    catch {}
}

function Add-Action([string]$Action, $Metadata = @{}) {
    [void]$script:Report.actions.Add([ordered]@{
        timestamp = (Get-Date).ToUniversalTime().ToString("o")
        action = $Action
        metadata = $Metadata
    })
}

function Add-Warning([string]$Code, [string]$Message, $Metadata = @{}) {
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

function Read-JsonFile([string]$Path) {
    if (-not (Test-Path $Path)) { return $null }
    try { return Get-Content -Path $Path -Raw | ConvertFrom-Json } catch { return $null }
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

function Write-Report([string]$Status, [string]$ErrorCode = "", [string]$ErrorMessage = "") {
    try {
        $script:Report.completed_at = (Get-Date).ToUniversalTime().ToString("o")
        $script:Report.status = $Status
        $script:Report.error_code = $ErrorCode
        $script:Report.error_message = $ErrorMessage
        New-Item -ItemType Directory -Force -Path ([string]$script:Paths.Diagnostics) | Out-Null
        $stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMddHHmmss")
        $name = "{0}-report-{1}.json" -f $script:Operation, $stamp
        $path = Join-Path ([string]$script:Paths.Diagnostics) $name
        $script:Report | ConvertTo-Json -Depth 8 | Set-Content -Path $path -Encoding UTF8
        Write-UninstallLog "operation.report.written" "Relatorio de desinstalacao gravado." @{ operation = $script:Operation; path = $path; status = $Status; error_code = $ErrorCode }
        if ($NonInteractive) {
            $script:Report | ConvertTo-Json -Depth 8
        }
    }
    catch {}
}

function Assert-Elevated {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw "INSTALL_ADMIN_REQUIRED: Execute este script em um PowerShell como Administrador."
    }
}

function Assert-PurgeConfirmed {
    if (-not $Purge) { return }
    if ($RemoveData) {
        Add-Warning "PURGE_LEGACY_REMOVEDATA" "-RemoveData foi recebido, mas purge continua exigindo -Purge explicito." @{}
    }
    if ($NonInteractive -and -not $Force) {
        throw "PURGE_CONFIRMATION_REQUIRED: use -Purge -NonInteractive -Force para purge silencioso."
    }
    if (-not $Force) {
        $answer = Read-Host "Purge remove identidade, token, state, logs e exige novo enrollment. Digite NIGHTOWL PURGE para continuar"
        if ($answer -ne "NIGHTOWL PURGE") {
            throw "PURGE_CONFIRMATION_REQUIRED: purge cancelado."
        }
    }
}

function Get-OperationErrorCode([string]$Suffix) {
    if ($Purge) { return "PURGE_$Suffix" }
    return "UNINSTALL_$Suffix"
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
        Add-Action "updater.lock.acquired"
        Write-UninstallLog "operation.update_lock.acquired" "Lock global do updater adquirido." @{ operation = $script:Operation }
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
    $path = [string]$script:Paths.UpdateStatePath
    if (-not (Test-Path $path)) { return $null }
    $state = Read-JsonFile $path
    if ($null -eq $state) {
        Add-Warning "UPDATE_STATE_INVALID" "update-state.json existe, mas nao foi possivel ler JSON." @{ path = $path }
        Write-UninstallLog "operation.update_state.invalid" "update-state.json invalido preservado." @{ operation = $script:Operation; path = $path }
        return [pscustomobject]@{ status = "invalid"; current_stage = "invalid"; update_id = ""; job_id = "" }
    }
    return $state
}

function Assert-NoActiveUpdate {
    $runningUpdater = Get-Process -Name "NightOwl.Agent.Updater" -ErrorAction SilentlyContinue | Where-Object { $_.Id -ne $PID }
    if ($runningUpdater) {
        $code = Get-OperationErrorCode "UPDATE_IN_PROGRESS"
        Write-UninstallLog "operation.blocked.update_process" "Updater em execucao; operacao bloqueada." @{ operation = $script:Operation; process_count = @($runningUpdater).Count; error_code = $code }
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
        Write-UninstallLog "operation.blocked.update_active" "Update ou rollback ativo; operacao bloqueada." @{ operation = $script:Operation; update_id = $state.update_id; job_id = $state.job_id; stage = $stage; status = $status; error_code = $code }
        throw "${code}: update/rollback ativo ($stage). Nao removendo binarios."
    }

    Add-Action "update-state.preserved" @{ stage = $stage; status = $status; update_id = [string]$state.update_id }
}

function Stop-AndRemoveService {
    $existing = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
    if ($existing) {
        $script:Report.service_status = [string]$existing.Status
        if ($existing.Status -ne "Stopped") {
            Stop-Service -Name $ServiceName -Force -ErrorAction SilentlyContinue
            try { $existing.WaitForStatus("Stopped", "00:00:30") } catch {}
        }
        $result = sc.exe delete $ServiceName 2>&1
        if ($LASTEXITCODE -ne 0) {
            throw "UNINSTALL_SERVICE_REMOVE_FAILED: sc.exe delete falhou: $result"
        }
        Add-Action "service.removed" @{ service_name = $ServiceName }
        Write-Step "OK" "Servico removido: $ServiceName"
        return
    }
    Add-Action "service.absent" @{ service_name = $ServiceName }
    Write-Step "OK" "Servico nao encontrado: $ServiceName"
}

function Remove-Tray {
    foreach ($taskName in @("NightOwl Agent Tray", "NightOwl Agent Healthcheck")) {
        $task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
        if ($task) {
            Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction Stop
            Add-Action "owned.task.removed" @{ task_name = $taskName }
            Write-Step "OK" "Tarefa removida: $taskName"
        }
        else {
            Add-Action "owned.task.absent" @{ task_name = $taskName }
            Write-Step "OK" "Tarefa NightOwl nao encontrada: $taskName"
        }
    }
    Get-Process -Name "NightOwl.Agent.Tray" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Add-Action "tray.process.stopped"
}

function Remove-DirectoryIfExists([string]$Path, [string]$ActionName) {
    if (Test-Path $Path) {
        Remove-Item -Path $Path -Recurse -Force
        Add-Action $ActionName @{ path = $Path }
        Write-Step "OK" "Removido: $Path"
    }
    else {
        Add-Action "$ActionName.absent" @{ path = $Path }
    }
}

function Write-UninstalledState {
    if ($Purge) { return }
    try {
        New-Item -ItemType Directory -Force -Path ([string]$script:Paths.State) | Out-Null
        $state = Read-JsonFile ([string]$script:Paths.StatePath)
        if ($null -eq $state) { $state = [pscustomobject]@{} }
        if ($state.PSObject.Properties.Name -notcontains "install_status") {
            $state | Add-Member -NotePropertyName "install_status" -NotePropertyValue "uninstalled"
        } else {
            $state.install_status = "uninstalled"
        }
        if ($state.PSObject.Properties.Name -notcontains "uninstalled_at") {
            $state | Add-Member -NotePropertyName "uninstalled_at" -NotePropertyValue (Get-Date).ToUniversalTime().ToString("o")
        } else {
            $state.uninstalled_at = (Get-Date).ToUniversalTime().ToString("o")
        }
        $state | ConvertTo-Json -Depth 8 | Set-Content -Path ([string]$script:Paths.StatePath) -Encoding UTF8
        Add-Action "state.marked_uninstalled" @{ path = [string]$script:Paths.StatePath }
    }
    catch {
        Add-Warning "UNINSTALL_STATE_WRITE_FAILED" "Nao foi possivel registrar estado uninstalled." @{ error = $_.Exception.Message }
    }
}

try {
    Assert-Elevated
    Assert-PurgeConfirmed
    Acquire-UpdaterLockOrThrow
    Assert-NoActiveUpdate

    $config = Read-JsonFile ([string]$script:Paths.ConfigPath)
    $identity = Read-JsonFile ([string]$script:Paths.IdentityPath)
    $machineId = Get-JsonProperty $identity @("machine_id", "machineId")
    if ([string]::IsNullOrWhiteSpace($machineId)) {
        $machineId = Get-JsonProperty $config @("machineId", "machine_id")
    }
    $script:Report.machine_id = Protect-SecretValue $machineId
    $version = Get-JsonProperty (Read-JsonFile (Join-Path ([string]$script:Paths.Install) "agent.version.json")) @("version")
    $script:Report.previous_version = $version
    $script:Report.installed_version = if ($Purge) { "" } else { $version }

    Write-UninstallLog ("operation.{0}.started" -f $script:Operation) "Operacao de remocao iniciada." @{
        operation = $script:Operation
        install_path = [string]$script:Paths.Install
        root = [string]$script:Paths.Root
        purge = [bool]$Purge
    }

    Remove-Tray
    Stop-AndRemoveService
    Remove-DirectoryIfExists -Path ([string]$script:Paths.Install) -ActionName "binaries.removed"

    if ($Purge) {
        foreach ($dir in @(
            [string]$script:Paths.Config,
            [string]$script:Paths.Identity,
            [string]$script:Paths.State,
            [string]$script:Paths.Updates,
            [string]$script:Paths.Diagnostics,
            [string]$script:Paths.Packages,
            [string]$script:Paths.Cache
        )) {
            Remove-DirectoryIfExists -Path $dir -ActionName "persistent.removed"
        }
        Add-Warning "PURGE_REVOKE_FAILED" "Revogacao no backend ainda nao esta implementada neste fluxo local." @{}
        Write-Step "WARN" "Revogacao backend nao implementada neste fluxo local; remova/revogue no painel se necessario."
        Remove-DirectoryIfExists -Path ([string]$script:Paths.Logs) -ActionName "logs.removed"
    }
    else {
        Write-UninstalledState
        Write-Step "OK" "Persistencia preservada: Config, Identity, State, Logs, Diagnostics e Updates"
    }

    Write-Report -Status "completed"
    Write-UninstallLog ("operation.{0}.completed" -f $script:Operation) "Operacao de remocao concluida." @{ operation = $script:Operation; machine_id = (Protect-SecretValue $machineId) }
    Write-Step "OK" ("Operacao concluida: {0}" -f $script:Operation)
}
catch {
    $message = $_.Exception.Message
    $code = if ($message -match "^([A-Z0-9_]+):") { $matches[1] } else { "UNINSTALL_UNEXPECTED_ERROR" }
    Write-UninstallLog ("operation.{0}.failed" -f $script:Operation) "Operacao de remocao falhou." @{ operation = $script:Operation; error_code = $code; error = $message }
    Write-Report -Status "failed" -ErrorCode $code -ErrorMessage $message
    throw
}
finally {
    Release-UpdaterLock
}
