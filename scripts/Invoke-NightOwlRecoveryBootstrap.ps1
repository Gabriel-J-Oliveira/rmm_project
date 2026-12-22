param(
    [ValidateSet('Diagnose', 'Repair')]
    [string]$Mode = 'Diagnose',
    [ValidateRange(30, 120)]
    [int]$ServiceWaitSeconds = 45
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$policyPath = 'HKLM:\SOFTWARE\Policies\NightOwl\Recovery'
$agentRoot = Join-Path $env:ProgramData 'NightOwl'
$coreScript = Join-Path $PSScriptRoot 'Recover-NightOwlAgent.ps1'
$stateRoot = Join-Path $agentRoot 'Diagnostics\REC-04'
$ownsBootstrapMutex = $false

function Save-LocalRecord($Record) {
    try {
        New-Item -ItemType Directory -Path $stateRoot -Force | Out-Null
        $recordPath = Join-Path $stateRoot 'last-run.json'
        $tempPath = $recordPath + '.tmp'
        [IO.File]::WriteAllText($tempPath, ($Record | ConvertTo-Json -Depth 7 -Compress), (New-Object Text.UTF8Encoding($false)))
        Move-Item -LiteralPath $tempPath -Destination $recordPath -Force
    } catch { }
}

function Stop-Bootstrap([string]$Code, [int]$ExitCode = 2) {
    $record = @{ schema=1; status='BLOCKED'; code=$Code; mode=$Mode; at_utc=(Get-Date).ToUniversalTime().ToString('o') }
    if (Get-Variable -Name policy -ErrorAction SilentlyContinue) { $record.policy_id=$policy.PolicyId }
    if (Get-Variable -Name machineId -ErrorAction SilentlyContinue) { $record.machine_id=$machineId }
    try {
        if ($ownsBootstrapMutex -eq $true -and
            [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value -eq 'S-1-5-18') {
            Save-LocalRecord $record
        }
    } catch { }
    $record | ConvertTo-Json -Compress | Write-Output
    exit $ExitCode
}

function Read-JsonFile([string]$Path) {
    try {
        if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
        return Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json -ErrorAction Stop
    } catch { return $null }
}

function Get-ObjectMachineId($Value) {
    if (-not $Value) { return '' }
    foreach ($name in @('machineId', 'machine_id')) {
        $property = $Value.PSObject.Properties[$name]
        if ($property -and $property.Value -is [string]) { return $property.Value }
    }
    return ''
}

function Invoke-Core([string]$CoreMode, [string]$HostName, [string]$Domain, [string]$MachineId,
    [string]$CorruptPath = '', [string]$Sha256 = '') {
    $powershell = Join-Path $PSHOME 'powershell.exe'
    $arguments = @('-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'AllSigned', '-File', $coreScript,
        '-Mode', $CoreMode, '-LocalExecution', '-ExpectedHostname', $HostName,
        '-ExpectedDomain', $Domain, '-ExpectedMachineId', $MachineId, '-GpoPolicyId', $policy.PolicyId,
        '-WaitSeconds', '120')
    if ($CoreMode -eq 'Repair') {
        $arguments += @('-CorruptFilePath', $CorruptPath, '-ExpectedSha256', $Sha256,
            '-ConfirmedExceptionSite', 'StateService.Load')
    }
    $output = @(& $powershell @arguments 2>&1)
    $exit = $LASTEXITCODE
    $json = $output -join "`n"
    try { $result = $json | ConvertFrom-Json -ErrorAction Stop }
    catch { return @{status='FAILED';code='RECOVERY_RESULT_INVALID';exit_code=$exit} }
    if (-not $result -or $result.status -notin @('DIAGNOSED', 'REPAIRED', 'BLOCKED', 'FAILED')) {
        return @{status='FAILED';code='RECOVERY_RESULT_INVALID';exit_code=$exit}
    }
    return $result
}

$bootstrapMutex = New-Object System.Threading.Mutex($false, 'Global\NightOwlREC04RecoveryBootstrap')
try { $ownsBootstrapMutex = $bootstrapMutex.WaitOne(0) }
catch { Stop-Bootstrap 'RECOVERY_BOOTSTRAP_LOCK_FAILED' 1 }
if (-not $ownsBootstrapMutex) { Stop-Bootstrap 'RECOVERY_BOOTSTRAP_ALREADY_RUNNING' 0 }

try {
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    if ($identity.User.Value -ne 'S-1-5-18') { Stop-Bootstrap 'SYSTEM_CONTEXT_REQUIRED' }

    $policy = Get-ItemProperty -LiteralPath $policyPath -ErrorAction Stop
    if ([int]$policy.Enabled -ne 1 -or $policy.PolicyId -notmatch '^(?i)[a-f0-9-]{36}$' -or
        $policy.SignerThumbprint -notmatch '^(?i)[a-f0-9]{40}$') {
        Stop-Bootstrap 'GPO_POLICY_INVALID'
    }

    foreach ($path in @($PSCommandPath, $coreScript)) {
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { Stop-Bootstrap 'RECOVERY_PAYLOAD_MISSING' }
        $signature = Get-AuthenticodeSignature -LiteralPath $path
        if ($signature.Status -ne 'Valid' -or
            $signature.SignerCertificate.Thumbprint -ine [string]$policy.SignerThumbprint) {
            Stop-Bootstrap 'RECOVERY_PAYLOAD_SIGNATURE_INVALID'
        }
    }

    $configPath = Join-Path $agentRoot 'Config\agent.config.json'
    $identityPath = Join-Path $agentRoot 'Identity\agent.identity.json'
    $config = Read-JsonFile $configPath
    $localIdentity = Read-JsonFile $identityPath
    $machineId = Get-ObjectMachineId $config
    $identityMachineId = Get-ObjectMachineId $localIdentity
    if ($machineId -notmatch '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,254}$' -or $identityMachineId -cne $machineId) {
        Stop-Bootstrap 'LOCAL_IDENTITY_MISSING_OR_CONFLICTING'
    }
    $tokenProperty = if ($config) { $config.PSObject.Properties['agentToken'] } else { $null }
    if (-not $tokenProperty -or -not ($tokenProperty.Value -is [string]) -or
        [string]::IsNullOrWhiteSpace($tokenProperty.Value) -or $tokenProperty.Value -match '(?i)placeholder|replace[_-]?me') {
        Stop-Bootstrap 'AGENT_TOKEN_NOT_PRESENT_OR_PLACEHOLDER'
    }

    $computer = Get-CimInstance Win32_ComputerSystem -ErrorAction Stop
    if (-not $computer.PartOfDomain -or -not $computer.Domain) { Stop-Bootstrap 'DOMAIN_IDENTITY_UNAVAILABLE' }
    $diagnostic = Invoke-Core 'Diagnose' $env:COMPUTERNAME ([string]$computer.Domain) $machineId
    if ($Mode -eq 'Diagnose') {
        $result = @{schema=1;status=$diagnostic.status;code=$diagnostic.code;mode='Diagnose';
            policy_id=$policy.PolicyId;machine_id=$machineId;at_utc=(Get-Date).ToUniversalTime().ToString('o')}
        if ($diagnostic.status -eq 'DIAGNOSED') { $result.diagnostic=$diagnostic }
    } else {
        $service = Get-CimInstance Win32_Service -Filter "Name='NightOwlAgentDotNet'" -ErrorAction SilentlyContinue
        if (-not $service) { Stop-Bootstrap 'AGENT_SERVICE_MISSING' }
        $servicePath = [string]$service.PathName
        $servicePath = $servicePath.Trim()
        if ($servicePath.StartsWith('"')) {
            $closingQuote = $servicePath.IndexOf('"', 1)
            if ($closingQuote -lt 2) { Stop-Bootstrap 'AGENT_SERVICE_PATH_INVALID' }
            $servicePath = $servicePath.Substring(1, $closingQuote - 1)
        } else {
            $servicePath = ($servicePath -split '\s+', 2)[0]
        }
        $servicePath = [Environment]::ExpandEnvironmentVariables($servicePath)
        $fullServicePath = [IO.Path]::GetFullPath($servicePath)
        $allowedRoots = @((Join-Path $env:ProgramFiles 'NightOwl'), $agentRoot) |
            ForEach-Object { [IO.Path]::GetFullPath($_).TrimEnd('\') + '\' }
        if (-not ($allowedRoots | Where-Object { $fullServicePath.StartsWith($_, [StringComparison]::OrdinalIgnoreCase) })) {
            Stop-Bootstrap 'AGENT_SERVICE_PATH_UNTRUSTED'
        }
        if (-not (Test-Path -LiteralPath $fullServicePath -PathType Leaf)) { Stop-Bootstrap 'AGENT_BINARY_MISSING' }

        $statePath = Join-Path $agentRoot 'State\agent.state.json'
        if (-not (Test-Path -LiteralPath $statePath -PathType Leaf)) { Stop-Bootstrap 'AGENT_STATE_MISSING' }
        $state = Read-JsonFile $statePath
        if (-not $state) {
            if ($service.State -ne 'Stopped' -or $diagnostic.status -ne 'DIAGNOSED') {
                Stop-Bootstrap 'CORRUPT_STATE_NOT_CONFIRMED'
            }
            $sha = (Get-FileHash -LiteralPath $statePath -Algorithm SHA256).Hash.ToLowerInvariant()
            $repair = Invoke-Core 'Repair' $env:COMPUTERNAME ([string]$computer.Domain) $machineId $statePath $sha
            $result = @{schema=1;status=$repair.status;code=$repair.code;mode='Repair';
                policy_id=$policy.PolicyId;machine_id=$machineId;at_utc=(Get-Date).ToUniversalTime().ToString('o')}
        } else {
            if ((Get-ObjectMachineId $state) -cne $machineId) { Stop-Bootstrap 'STATE_IDENTITY_CONFLICT' }
            $updateStatePath = Join-Path $agentRoot 'State\update-state.json'
            $updateState = Read-JsonFile $updateStatePath
            $updateStatus = if ($updateState) { [string]$updateState.status } else { '' }
            $updater = Get-Process -Name 'NightOwl.Agent.Updater' -ErrorAction SilentlyContinue
            if ($updater -or $updateStatus -match '(?i)running|downloading|installing|rollback|pending') {
                Stop-Bootstrap 'AGENT_UPDATE_IN_PROGRESS'
            }
            if ($service.StartMode -eq 'Disabled') { Stop-Bootstrap 'AGENT_SERVICE_DISABLED' }
            if ($service.State -eq 'Running') {
                $result = @{schema=1;status='HEALTHY';code='SERVICE_RUNNING';mode='Repair';
                    policy_id=$policy.PolicyId;machine_id=$machineId;service_state='Running';
                    at_utc=(Get-Date).ToUniversalTime().ToString('o')}
            } else {
                Start-Service -Name 'NightOwlAgentDotNet' -ErrorAction Stop
                $deadline = (Get-Date).AddSeconds($ServiceWaitSeconds)
                do {
                    Start-Sleep -Seconds 1
                    $service = Get-CimInstance Win32_Service -Filter "Name='NightOwlAgentDotNet'" -ErrorAction Stop
                    if ($service.State -eq 'Running') { break }
                    if ($service.State -eq 'Stopped') { break }
                } while ((Get-Date) -lt $deadline)
                $result = @{schema=1;status=$(if ($service.State -eq 'Running') {'SERVICE_STARTED'} else {'FAILED'});
                    code=$(if ($service.State -eq 'Running') {'HEALTHCHECK_START_CONFIRMED'} else {'SERVICE_FAILED_AFTER_START'});
                    mode='Repair';policy_id=$policy.PolicyId;machine_id=$machineId;service_state=$service.State;
                    at_utc=(Get-Date).ToUniversalTime().ToString('o')}
            }
        }
    }

    Save-LocalRecord $result
    $result | ConvertTo-Json -Depth 7 -Compress | Write-Output
    if ($result.status -in @('HEALTHY', 'SERVICE_STARTED', 'REPAIRED', 'DIAGNOSED')) { exit 0 }
    exit 1
} catch {
    Stop-Bootstrap 'RECOVERY_BOOTSTRAP_FAILED' 1
}
