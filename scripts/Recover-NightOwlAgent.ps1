param(
    [ValidateSet('Diagnose', 'Repair')]
    [string]$Mode = 'Diagnose',
    [string]$ComputerName = 'CS-CVEL-0207.control.local',
    [string]$ExpectedHostname = 'CS-CVEL-0207',
    [string]$ExpectedDomain = 'control.local',
    [string]$ExpectedMachineId = '315b643d-6ae6-481e-9f53-5113f5e066cf',
    [string]$ExpectedAddress = '192.168.101.44',
    [switch]$LocalExecution,
    [switch]$UseCurrentCredentials,
    [switch]$PreflightOnly,
    [System.Management.Automation.PSCredential]$Credential,
    [string]$CorruptFilePath,
    [string]$ExpectedSha256,
    [string]$ConfirmedExceptionSite,
    [string]$CancelledJobId,
    [string]$BackendAuditEventId,
    [string]$GpoPolicyId,
    [ValidateRange(30, 600)]
    [int]$WaitSeconds = 120
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

function Test-GpoRecoveryAuthorization([string]$PolicyId) {
    if (-not $LocalExecution -or $PolicyId -notmatch '^(?i)[a-f0-9-]{36}$') { return $false }
    try {
        $sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        $policy = Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Policies\NightOwl\Recovery' -ErrorAction Stop
        return ($sid -eq 'S-1-5-18' -and [int]$policy.Enabled -eq 1 -and
            [string]$policy.PolicyId -ieq $PolicyId -and
            [string]$policy.SignerThumbprint -match '^(?i)[a-f0-9]{40}$')
    } catch { return $false }
}

$gpoPolicyAuthorized = Test-GpoRecoveryAuthorization $GpoPolicyId

function Write-JsonResult($Value, [int]$ExitCode = 0) {
    $Value | ConvertTo-Json -Depth 9 -Compress
    exit $ExitCode
}

function Test-LocalTransport {
    param([string]$HostName, [string]$ExpectedIp)
    $addresses = @()
    try { $addresses = @([System.Net.Dns]::GetHostAddresses($HostName) | ForEach-Object IPAddressToString) }
    catch { return @{ ok=$false; stage='DNS'; error='DNS_RESOLUTION_FAILED' } }
    if ($ExpectedIp -and $ExpectedIp -notin $addresses) {
        return @{ ok=$false; stage='DNS_IDENTITY'; error='EXPECTED_ADDRESS_NOT_IN_DNS'; addresses=$addresses }
    }
    $client = $null
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $connect = $client.BeginConnect($HostName, 5986, $null, $null)
        if (-not $connect.AsyncWaitHandle.WaitOne(8000)) { throw 'WINRM_HTTPS_TIMEOUT' }
        $client.EndConnect($connect)
    } catch {
        return @{ ok=$false; stage='WINRM_HTTPS'; error='WINRM_HTTPS_UNREACHABLE'; addresses=$addresses }
    } finally { if ($client) { $client.Dispose() } }
    return @{ ok=$true; stage='LOCAL_PREFLIGHT'; addresses=$addresses; expected_address=$ExpectedIp; port=5986 }
}

if ($PreflightOnly) {
    $preflight = Test-LocalTransport -HostName $ComputerName -ExpectedIp $ExpectedAddress
    Write-JsonResult @{ status=if ($preflight.ok) {'PREFLIGHT_OK'} else {'FAILED'}; preflight=$preflight } $(if ($preflight.ok) {0} else {1})
}

if ($Mode -eq 'Repair') {
    if ([string]::IsNullOrWhiteSpace($CorruptFilePath) -or
        $ExpectedSha256 -notmatch '^(?i)[a-f0-9]{64}$' -or
        $ConfirmedExceptionSite -ne 'StateService.Load') {
        Write-JsonResult @{ status='BLOCKED'; stage='REPAIR_GUARD'; code='EXACT_CORRUPT_STATE_AND_STACK_CONFIRMATION_REQUIRED' } 2
    }
    if (-not $gpoPolicyAuthorized -and
        ($CancelledJobId -notmatch '^(?i)[a-f0-9-]{36}$' -or $BackendAuditEventId -notmatch '^(?i)[a-f0-9-]{36}$')) {
        Write-JsonResult @{ status='BLOCKED'; stage='REPAIR_GUARD'; code='AUDITED_JOB_CANCELLATION_REFERENCE_REQUIRED' } 2
    }
}

$remote = {
    param($Mode, $ExpectedHostname, $ExpectedDomain, $ExpectedMachineId, $CorruptFilePath,
        $ExpectedSha256, $ConfirmedExceptionSite, $CancelledJobId, $BackendAuditEventId, $WaitSeconds,
        $GpoPolicyId, $GpoPolicyAuthorized)

    $ErrorActionPreference = 'Stop'
    $root = Join-Path $env:ProgramData 'NightOwl'
    $configPath = Join-Path $root 'Config\agent.config.json'
    $identityPath = Join-Path $root 'Identity\agent.identity.json'
    $stateDir = Join-Path $root 'State'
    $statePath = Join-Path $stateDir 'agent.state.json'
    $pendingDir = Join-Path $stateDir 'pending-results'
    $quarantineRoot = if ($GpoPolicyAuthorized) {
        Join-Path $root 'Diagnostics\REC-04\quarantine'
    } else {
        Join-Path $root 'Diagnostics\REC-01\quarantine'
    }
    $serviceName = 'NightOwlAgentDotNet'
    if ($GpoPolicyAuthorized -and (-not $LocalExecution -or
        -not (Test-GpoRecoveryAuthorization $GpoPolicyId))) {
        return @{ status='BLOCKED'; stage='GPO_AUTHORIZATION'; code='GPO_POLICY_AUTHORIZATION_INVALID' }
    }

    function Get-Sha256([string]$Path) {
        $stream = [System.IO.File]::OpenRead($Path)
        try { $sha = [System.Security.Cryptography.SHA256]::Create(); try { return ([BitConverter]::ToString($sha.ComputeHash($stream))).Replace('-', '').ToLowerInvariant() } finally { $sha.Dispose() } }
        finally { $stream.Dispose() }
    }
    function Read-SafeJson([string]$Path) {
        if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return @{ exists=$false; valid=$null; sha256=''; length=0; error='FILE_NOT_FOUND'; value=$null } }
        try {
            $item = Get-Item -LiteralPath $Path
            $raw = [System.IO.File]::ReadAllText($Path)
            $parsed = ConvertFrom-Json -InputObject $raw -ErrorAction Stop
            return @{ exists=$true; valid=$true; sha256=(Get-Sha256 $Path); length=[long]$item.Length; error=''; value=$parsed }
        } catch {
            $hash = ''
            try { $hash = Get-Sha256 $Path } catch { }
            $length = 0
            try { $length = [long](Get-Item -LiteralPath $Path).Length } catch { }
            return @{ exists=$true; valid=$false; sha256=$hash; length=$length; error=$_.Exception.GetType().Name; value=$null }
        }
    }
    function Protect-Text([string]$Text, [int]$Limit = 5000) {
        $safe = $Text -replace '(?i)\b(Bearer|Basic)(\s+)[A-Za-z0-9+/=_\-.]+', '$1$2[redacted]'
        $safe = $safe -replace '(?i)((?:TOKEN|PASSWORD|PASSWD|PWD|SECRET|CREDENTIAL|API[_-]?KEY|AUTHORIZATION)\s*[=:]\s*)("[^"]*"|''[^'']*''|[^\s,;]+)', '$1[redacted]'
        if ($safe.Length -gt $Limit) { return $safe.Substring(0, $Limit) }
        return $safe
    }
    function Get-PendingSnapshot {
        $entries = @()
        if (Test-Path -LiteralPath $pendingDir -PathType Container) {
            $entries = @(Get-ChildItem -LiteralPath $pendingDir -File -Filter '*.json' | Sort-Object FullName | ForEach-Object {
            @{ name=$_.Name; length=[long]$_.Length; sha256=(Get-Sha256 $_.FullName) }
            })
        }
        return @{ count=$entries.Count; entries=$entries }
    }
    function Get-FileInventory {
        $paths = @(
            $configPath, $identityPath, $statePath,
            (Join-Path $stateDir 'update-state.json'),
            (Join-Path $root 'Trust\release-public-keys.json'),
            (Join-Path $root 'Trust\release-public-keys.meta.json'),
            (Join-Path $root 'Trust\state.json'),
            (Join-Path $root 'AgentDotNet\agent-dotnet.state.json')
        )
        $records = @()
        foreach ($path in $paths) {
            $row = Read-SafeJson $path
            $records += @{ path=$path; exists=$row.exists; valid=$row.valid; length=$row.length; sha256=$row.sha256; error=$row.error }
        }
        foreach ($folder in @($pendingDir, (Join-Path $stateDir 'Jobs\Pending'),
            (Join-Path $stateDir 'Jobs\dispatch-v2'))) {
            if (Test-Path -LiteralPath $folder -PathType Container) {
                $files = @(Get-ChildItem -LiteralPath $folder -File -Filter '*.json' -Recurse -ErrorAction SilentlyContinue | Select-Object -First 300)
                foreach ($file in $files) {
                    $row = Read-SafeJson $file.FullName
                    $records += @{ path=$file.FullName; exists=$true; valid=$row.valid; length=$row.length; sha256=$row.sha256; error=$row.error }
                }
            }
        }
        return ,$records
    }
    function Read-Events([string]$LogName, [int[]]$Ids, [int]$Days, [string]$Pattern) {
        try {
            $start = (Get-Date).AddDays(-$Days)
            $events = @(Get-WinEvent -FilterHashtable @{LogName=$LogName; Id=$Ids; StartTime=$start} -MaxEvents 120 -ErrorAction Stop |
                Where-Object { $_.Message -match $Pattern } | Select-Object -First 20 | ForEach-Object {
                    @{ time=$_.TimeCreated.ToUniversalTime().ToString('o'); id=$_.Id; provider=$_.ProviderName;
                       message=(Protect-Text ([string]$_.Message) 7000) }
                })
            return @{ status='ok'; entries=$events }
        } catch { return @{ status='partial'; error=$_.Exception.GetType().Name; entries=@() } }
    }

    $computer = Get-CimInstance Win32_ComputerSystem
    if ($computer.Name -ine $ExpectedHostname -or $computer.Domain -ine $ExpectedDomain) {
        return @{ status='BLOCKED'; stage='IDENTITY'; code='HOST_OR_DOMAIN_MISMATCH'; observed_host=$computer.Name; observed_domain=$computer.Domain }
    }
    $config = Read-SafeJson $configPath
    $identity = Read-SafeJson $identityPath
    if (-not $config.valid -or -not $identity.valid) {
        return @{ status='BLOCKED'; stage='IDENTITY'; code='CONFIG_OR_IDENTITY_INVALID'; config_valid=$config.valid; identity_valid=$identity.valid }
    }
    $configId = [string]$config.value.machineId
    if (-not $configId) { $configId = [string]$config.value.machine_id }
    $identityId = [string]$identity.value.machine_id
    if ($configId -cne $ExpectedMachineId -or $identityId -cne $ExpectedMachineId) {
        return @{ status='BLOCKED'; stage='IDENTITY'; code='MACHINE_ID_MISMATCH'; config_matches=($configId -ceq $ExpectedMachineId); identity_matches=($identityId -ceq $ExpectedMachineId) }
    }
    $configuredStatePath = [string]$config.value.statePath
    if ($configuredStatePath) { $statePath = [System.IO.Path]::GetFullPath($configuredStatePath) }
    $rootPrefix = [System.IO.Path]::GetFullPath($root).TrimEnd('\') + '\'
    if (-not $statePath.StartsWith($rootPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        return @{ status='BLOCKED'; stage='IDENTITY'; code='CONFIGURED_STATE_PATH_OUTSIDE_NIGHTOWL_ROOT' }
    }
    $configuredPendingPath = [string]$config.value.pendingResultsPath
    if ($configuredPendingPath) { $pendingDir = [System.IO.Path]::GetFullPath($configuredPendingPath) }

    $files = Get-FileInventory
    $service = Get-CimInstance Win32_Service -Filter "Name='$serviceName'" -ErrorAction SilentlyContinue
    $process = @(Get-Process -Name 'NightOwl.Agent.Windows','NightOwl.Agent.Updater' -ErrorAction SilentlyContinue |
        Select-Object ProcessName, Id, StartTime, Path)
    $binaryRecords = @()
    foreach ($name in @('NightOwl.Agent.Windows.exe','NightOwl.Agent.Updater.exe','NightOwl.Agent.Tray.exe')) {
        $path = Join-Path (Join-Path $root 'AgentDotNet') $name
        if (Test-Path -LiteralPath $path -PathType Leaf) {
            $file = Get-Item -LiteralPath $path
            $sig = Get-AuthenticodeSignature -FilePath $path
            $binaryRecords += @{ name=$name; path=$path; length=[long]$file.Length; sha256=(Get-Sha256 $path);
                file_version=$file.VersionInfo.FileVersion; product_version=$file.VersionInfo.ProductVersion;
                signature_status=[string]$sig.Status; signer=$(if ($sig.SignerCertificate) {$sig.SignerCertificate.Subject} else {''}) }
        } else { $binaryRecords += @{ name=$name; path=$path; exists=$false } }
    }
    $events = @{
        dotnet=Read-Events 'Application' @(1026,1000,1001) 90 'NightOwl|System\.Text\.Json|JsonException|RmmAgent'
        scm=Read-Events 'System' @(7000,7001,7009,7011,7023,7024,7031,7034,7035,7036,7040,7045) 90 'NightOwlAgentDotNet|NightOwl\.Agent|RMM-Agent-Heartbeat|Night Owl'
    }
    $scheduled = @()
    try {
        foreach ($task in @(Get-ScheduledTask -TaskName 'RMM-Agent-Heartbeat' -ErrorAction SilentlyContinue)) {
            $info = Get-ScheduledTaskInfo -TaskName $task.TaskName -ErrorAction SilentlyContinue
            $scheduled += @{ name=$task.TaskName; state=[string]$task.State; enabled=[bool]$task.Settings.Enabled;
                action=@($task.Actions | ForEach-Object { @{ executable=[IO.Path]::GetFileName([string]$_.Execute); arguments=(Protect-Text ([string]$_.Arguments) 300) } });
                last_run=$info.LastRunTime; last_result=$info.LastTaskResult }
        }
    } catch { $scheduled = @(@{error=$_.Exception.GetType().Name}) }

    if ($Mode -eq 'Diagnose') {
        $stateSalvage = @{ leading_null_json_valid=$false; leading_zero_filled=$false; machine_id_matches=$false }
        if ($currentState = Read-SafeJson $statePath) {
            if ($currentState.exists -and -not $currentState.valid) {
                try {
                    $bytes = [System.IO.File]::ReadAllBytes($statePath)
                    $zeroCount = 0
                    while ($zeroCount -lt $bytes.Length -and $bytes[$zeroCount] -eq 0) { $zeroCount++ }
                    if ($zeroCount -eq $bytes.Length -and $bytes.Length -gt 0) {
                        $stateSalvage.leading_zero_filled = $true
                    } elseif ($zeroCount -gt 0) {
                        $candidateText = ([System.Text.UTF8Encoding]::new($false, $true)).GetString($bytes, $zeroCount, $bytes.Length - $zeroCount)
                        $candidateState = ConvertFrom-Json -InputObject $candidateText -ErrorAction Stop
                        $candidateId = [string]$candidateState.machine_id
                        if (-not $candidateId) { $candidateId = [string]$candidateState.machineId }
                        $stateSalvage = @{ leading_null_json_valid=$true; leading_zero_filled=$false; machine_id_matches=($candidateId -ceq $ExpectedMachineId) }
                    }
                } catch { }
            }
        }
        return @{ status='DIAGNOSED'; identity=@{hostname=$computer.Name;domain=$computer.Domain;machine_id=$ExpectedMachineId};
            service=$(if ($service) {@{name=$service.Name;state=$service.State;start_mode=$service.StartMode;exit_code=$service.ExitCode;service_exit_code=$service.ServiceSpecificExitCode;path=(Protect-Text ([string]$service.PathName) 500)}} else {$null});
            processes=$process; binaries=$binaryRecords; json_files=$files; dotnet_events=$events.dotnet; scm_events=$events.scm;
            legacy_tasks=$scheduled; state_salvage=$stateSalvage; pending_results=(Get-PendingSnapshot) }
    }

    # Repair is intentionally limited to the one state file that StateService.Load
    # deserializes without a corruption guard. Config, identity, update state,
    # trust roots, job journals and pending results are never quarantined here.
    $canonicalState = [System.IO.Path]::GetFullPath($statePath)
    $requestedState = [System.IO.Path]::GetFullPath($CorruptFilePath)
    if (-not [string]::Equals($canonicalState, $requestedState, [StringComparison]::OrdinalIgnoreCase)) {
        return @{ status='BLOCKED'; stage='REPAIR_GUARD'; code='ONLY_CANONICAL_AGENT_STATE_CAN_BE_QUARANTINED' }
    }
    $currentState = Read-SafeJson $statePath
    $alreadyRepaired = $false
    if ($currentState.valid) {
        $stateId = [string]$currentState.value.machine_id
        if (-not $stateId) { $stateId = [string]$currentState.value.machineId }
        $markerName = if ($GpoPolicyAuthorized) { 'REC-04-recovery-' + $GpoPolicyId + '.json' } else { 'REC-01-recovery.json' }
        $marker = Join-Path $quarantineRoot $markerName
        $markerRecord = Read-SafeJson $marker
        $markerAuthorizationMismatch = if ($GpoPolicyAuthorized) {
            -not ($markerRecord.valid -and [string]$markerRecord.value.authorization_source -ceq 'domain_gpo' -and
                [string]$markerRecord.value.gpo_policy_id -ieq $GpoPolicyId)
        } else {
            -not ($markerRecord.valid -and [string]$markerRecord.value.cancelled_job_id -ceq $CancelledJobId -and
                [string]$markerRecord.value.backend_audit_event_id -ceq $BackendAuditEventId)
        }
        if ($stateId -cne $ExpectedMachineId -or -not $markerRecord.valid -or
            [string]$markerRecord.value.machine_id -cne $ExpectedMachineId -or $markerAuthorizationMismatch) {
            return @{ status='BLOCKED'; stage='REPAIR_GUARD'; code='STATE_IS_VALID_OR_NOT_PREVIOUSLY_QUARANTINED' }
        }
        $alreadyRepaired = $true
    } else {
        if ($ConfirmedExceptionSite -ne 'StateService.Load') {
            return @{ status='BLOCKED'; stage='REPAIR_GUARD'; code='STARTUP_STACK_DOES_NOT_CONFIRM_STATE_SERVICE_LOAD' }
        }
        $confirmedFault = @($events.dotnet.entries | Where-Object {
            $_.message -match '(?i)System\.Text\.Json\.JsonException' -and
            $_.message -match '(?i)0x00' -and $_.message -match '(?i)StateService\.Load'
        })
        if (-not $confirmedFault.Count) {
            return @{ status='BLOCKED'; stage='REPAIR_GUARD'; code='DOTNET_EVENT_DOES_NOT_CONFIRM_STATE_DESERIALIZATION_FAILURE' }
        }
        if (-not $currentState.exists -or $currentState.sha256 -ine $ExpectedSha256) {
            return @{ status='BLOCKED'; stage='REPAIR_GUARD'; code='CORRUPT_STATE_HASH_CHANGED_OR_FILE_MISSING'; observed_sha256=$currentState.sha256 }
        }
        $stateRecoveryJson = $null
        $recoverySource = ''
        $stateBytes = [System.IO.File]::ReadAllBytes($statePath)
        $zeroPrefix = 0
        while ($zeroPrefix -lt $stateBytes.Length -and $stateBytes[$zeroPrefix] -eq 0) { $zeroPrefix++ }
        try {
            if ($zeroPrefix -gt 0 -and $zeroPrefix -lt $stateBytes.Length) {
                $candidateText = ([System.Text.UTF8Encoding]::new($false, $true)).GetString($stateBytes, $zeroPrefix, $stateBytes.Length - $zeroPrefix)
                $candidateState = ConvertFrom-Json -InputObject $candidateText -ErrorAction Stop
                $candidateId = [string]$candidateState.machine_id
                if (-not $candidateId) { $candidateId = [string]$candidateState.machineId }
                if ($candidateId -ceq $ExpectedMachineId) { $stateRecoveryJson=$candidateText; $recoverySource='leading_zero_prefix_removed' }
            }
        } catch { }
        if (-not $stateRecoveryJson) {
            $legacyStatePath = Join-Path $root 'AgentDotNet\agent-dotnet.state.json'
            $legacyState = Read-SafeJson $legacyStatePath
            if ($legacyState.valid) {
                $legacyId = [string]$legacyState.value.machine_id
                if (-not $legacyId) { $legacyId=[string]$legacyState.value.machineId }
                if ($legacyId -ceq $ExpectedMachineId) {
                    $stateRecoveryJson=[System.IO.File]::ReadAllText($legacyStatePath)
                    $recoverySource='identity_matched_legacy_state'
                }
            }
        }
        if (-not $stateRecoveryJson) {
            if ($stateBytes.Length -gt 0 -and $zeroPrefix -eq $stateBytes.Length) {
                $stateRecoveryJson = @{ machine_id=$ExpectedMachineId } | ConvertTo-Json -Compress
                $recoverySource = 'zero_filled_state_reinitialized'
            } else {
                return @{ status='BLOCKED'; stage='STATE_RECOVERY'; code='STATE_HISTORY_CANNOT_BE_RECONSTRUCTED_SAFELY'; original_sha256=$ExpectedSha256 }
            }
        }
        if ($service -and $service.State -ne 'Stopped') {
            return @{ status='BLOCKED'; stage='REPAIR_GUARD'; code='AGENT_SERVICE_MUST_BE_STOPPED'; service_state=$service.State }
        }
        if ($process | Where-Object ProcessName -in @('NightOwl.Agent.Windows','NightOwl.Agent.Updater')) {
            return @{ status='BLOCKED'; stage='REPAIR_GUARD'; code='AGENT_OR_UPDATER_PROCESS_STILL_RUNNING' }
        }
        $updateStatePath = Join-Path $stateDir 'update-state.json'
        $updateState = Read-SafeJson $updateStatePath
        if ($updateState.exists -and -not $updateState.valid) {
            return @{ status='BLOCKED'; stage='REPAIR_GUARD'; code='UPDATER_STATE_INVALID' }
        }
        if ($updateState.valid -and ([string]$updateState.value.status -match '(?i)running|downloading|installing|rollback|pending')) {
            return @{ status='BLOCKED'; stage='REPAIR_GUARD'; code='UPDATER_OPERATION_ACTIVE' }
        }
        $pendingBefore = Get-PendingSnapshot
        New-Item -ItemType Directory -Path $quarantineRoot -Force | Out-Null
        $quarantinedPath = Join-Path $quarantineRoot ('agent.state.json.corrupt.' + (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ'))
        Move-Item -LiteralPath $statePath -Destination $quarantinedPath -ErrorAction Stop
        $manifest = @{ schema=2; at_utc=(Get-Date).ToUniversalTime().ToString('o');
            endpoint=$ExpectedHostname; machine_id=$ExpectedMachineId; original_path=$statePath;
            quarantined_path=$quarantinedPath; sha256=$ExpectedSha256; exception_site='StateService.Load';
            recovered_from=$recoverySource; authorization_source=$(if ($GpoPolicyAuthorized) {'domain_gpo'} else {'panel_winrm'});
            gpo_policy_id=$(if ($GpoPolicyAuthorized) {$GpoPolicyId} else {''});
            cancelled_job_id=$(if ($GpoPolicyAuthorized) {''} else {$CancelledJobId});
            backend_audit_event_id=$(if ($GpoPolicyAuthorized) {''} else {$BackendAuditEventId}) }
        $manifestName = if ($GpoPolicyAuthorized) { 'REC-04-recovery-' + $GpoPolicyId + '.json' } else { 'REC-01-recovery.json' }
        $manifestPath = Join-Path $quarantineRoot $manifestName
        $manifest | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $manifestPath -Encoding UTF8
        $tempPath = $statePath + '.rec01.tmp'
        [System.IO.File]::WriteAllText($tempPath, $stateRecoveryJson, (New-Object System.Text.UTF8Encoding($false)))
        Move-Item -LiteralPath $tempPath -Destination $statePath -ErrorAction Stop
        $pendingAfter = Get-PendingSnapshot
        $beforeDigest = ConvertTo-Json -InputObject $pendingBefore -Depth 5 -Compress
        $afterDigest = ConvertTo-Json -InputObject $pendingAfter -Depth 5 -Compress
        if ($beforeDigest -cne $afterDigest) {
            return @{ status='FAILED'; stage='PENDING_RESULT_INTEGRITY'; code='PENDING_RESULTS_CHANGED_DURING_REPAIR'; quarantined_sha256=$ExpectedSha256 }
        }
    }

    $stateCheck = Read-SafeJson $statePath
    $verifiedStateId = if ($stateCheck.valid) { [string]$stateCheck.value.machine_id } else { '' }
    if (-not $verifiedStateId -and $stateCheck.valid) { $verifiedStateId = [string]$stateCheck.value.machineId }
    if (-not $stateCheck.valid -or $verifiedStateId -cne $ExpectedMachineId) {
        return @{ status='FAILED'; stage='STATE_REPLACEMENT'; code='REPLACEMENT_STATE_INVALID' }
    }
    if (-not $service) { return @{ status='FAILED'; stage='SERVICE'; code='AGENT_SERVICE_NOT_FOUND'; already_repaired=$alreadyRepaired } }
    try {
        if ($service.State -eq 'Stopped') { Start-Service -Name $serviceName -ErrorAction Stop }
    } catch { return @{ status='FAILED'; stage='SERVICE_START'; code=$_.Exception.GetType().Name; already_repaired=$alreadyRepaired } }
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    $stableSince = $null
    $samples = @()
    do {
        Start-Sleep -Seconds 3
        $current = Get-CimInstance Win32_Service -Filter "Name='$serviceName'" -ErrorAction SilentlyContinue
        if (-not $current -or $current.State -ne 'Running') {
            $stableSince = $null
        } elseif (-not $stableSince) {
            $stableSince = Get-Date
        }
        if ($current) { $samples += @{ at=(Get-Date).ToUniversalTime().ToString('o'); state=$current.State; exit_code=$current.ExitCode } }
        if ($stableSince -and ((Get-Date) - $stableSince).TotalSeconds -ge 30) { break }
    } while ((Get-Date) -lt $deadline)
    if (-not $stableSince -or ((Get-Date) - $stableSince).TotalSeconds -lt 30) {
        return @{ status='FAILED'; stage='SERVICE_STABILITY'; code='SERVICE_NOT_STABLE_WITHIN_TIMEOUT'; already_repaired=$alreadyRepaired; samples=$samples }
    }
    return @{ status='REPAIRED'; stage='SERVICE_STABLE'; already_repaired=$alreadyRepaired;
        endpoint=$ExpectedHostname; machine_id=$ExpectedMachineId; service_state='Running'; stable_seconds=30;
        quarantined_sha256=$(if ($alreadyRepaired) {''} else {$ExpectedSha256});
        pending_results_unchanged=$true; heartbeat='NOT_CONFIRMED_BY_LOCAL_SCRIPT' }
}

if ($Mode -eq 'Diagnose' -and -not $LocalExecution) {
    $preflight = Test-LocalTransport -HostName $ComputerName -ExpectedIp $ExpectedAddress
    if (-not $preflight.ok) { Write-JsonResult @{status='FAILED';stage=$preflight.stage;code=$preflight.error;details=$preflight} 1 }
}

try {
    if ($LocalExecution) {
        $result = & $remote $Mode $ExpectedHostname $ExpectedDomain $ExpectedMachineId $CorruptFilePath `
            $ExpectedSha256 $ConfirmedExceptionSite $CancelledJobId $BackendAuditEventId $WaitSeconds `
            $GpoPolicyId $gpoPolicyAuthorized
    } else {
        $invokeArgs = @{ ComputerName=$ComputerName; UseSSL=$true; Port=5986; Authentication='Kerberos';
            ScriptBlock=$remote; ArgumentList=@($Mode,$ExpectedHostname,$ExpectedDomain,$ExpectedMachineId,
                $CorruptFilePath,$ExpectedSha256,$ConfirmedExceptionSite,$CancelledJobId,$BackendAuditEventId,$WaitSeconds,
                $GpoPolicyId,$false); ErrorAction='Stop' }
        if ($Credential) { $invokeArgs.Credential=$Credential }
        elseif (-not $UseCurrentCredentials) { $invokeArgs.Credential=Get-Credential -Message 'Credencial administrativa para WinRM HTTPS do endpoint NightOwl' }
        $result = Invoke-Command @invokeArgs
    }
    if ($result -is [array] -and $result.Count -gt 1) { $result = $result[0] }
    $exit = if ($result.status -in @('DIAGNOSED','REPAIRED')) {0} elseif ($result.status -eq 'BLOCKED') {2} else {1}
    Write-JsonResult $result $exit
} catch {
    $exception = $_.Exception
    $code = if ($exception -is [System.Management.Automation.Remoting.PSRemotingTransportException]) {'WINRM_TRANSPORT_FAILED'}
        elseif ($exception -is [System.UnauthorizedAccessException]) {'WINRM_AUTHORIZATION_FAILED'}
        else { $exception.GetType().Name.ToUpperInvariant() }
    Write-JsonResult @{ status='FAILED'; stage=if ($LocalExecution) {'LOCAL_EXECUTION'} else {'WINRM_EXECUTION'}; code=$code } 1
}
