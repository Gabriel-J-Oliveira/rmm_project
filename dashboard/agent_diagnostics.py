"""Bounded, read-only WinRM collection for diagnosing installed NightOwl agents."""

import json
import re
from urllib.parse import urlsplit

from django.conf import settings

from dashboard.remote_install_preflight import _remote_identity_failure

MAX_DIAGNOSTIC_BYTES = 24576
MAX_ITEMS = 8
MAX_TEXT = 320
_AUTH_VALUE = re.compile(r'(?i)\b(Bearer|Basic)(\s+)[A-Za-z0-9+/=_\-.]+')
_SECRET = re.compile(
    r'''(?i)(\b(?:[A-Z0-9_]*(?:TOKEN|PASSWORD|PASSWD|PWD|PASSPHRASE|SECRET|CREDENTIAL|API[_-]?KEY|PRIVATE[_-]?KEY|AUTHORIZATION))\b["']?\s*[:=]\s*)(?:"[^"\r\n]*"|'[^'\r\n]*'|[^,;\r\n]+)'''
)
_SECRET_OPTION = re.compile(
    r'''(?i)(-{1,2}(?:password|passwd|pwd|token|secret|credential|api[_-]?key|access[_-]?token)(?:\s+|\s*[:=]\s*))(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;]+)'''
)
_JWT = re.compile(r'\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b')
_URL_USERINFO = re.compile(r'(?i)(https?://)[^/@\s]+:[^/@\s]+@')


def _safe_backend_url():
    value = str(settings.NIGHTOWL_AGENT_PUBLIC_SERVER_URL).rstrip('/')
    parsed = urlsplit(value)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
            or any(char in value for char in "'\"`\r\n ")):
        raise ValueError('backend_url_invalid')
    return value


def build_diagnostic_script(machine_id):
    if not isinstance(machine_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,254}', machine_id):
        raise ValueError('machine_id_invalid')
    backend = _safe_backend_url().replace("'", "''")
    expected = machine_id.replace("'", "''")
    return r'''
$ErrorActionPreference = 'Stop'
$collectionStatus = [ordered]@{}
function Set-CollectionStatus([string]$Name, [string]$Status, [string]$Code = '') {
    $item = @{ category=$Name; status=$Status }
    if ($Code -match '^[A-Z0-9_]{1,64}$') { $item.error_code=$Code }
    $script:collectionStatus[$Name] = $item
}
function Safe-Text([object]$Value, [int]$Limit = 320) {
    $text = [string]$Value
    $text = $text -replace '(?i)\b(Bearer|Basic)(\s+)[A-Za-z0-9+/=_\-.]+', '$1$2[redacted]'
    $text = $text -replace '(?i)((?:[A-Z0-9_]*(?:TOKEN|PASSWORD|PASSWD|PWD|PASSPHRASE|SECRET|CREDENTIAL|API[_-]?KEY|PRIVATE[_-]?KEY|AUTHORIZATION))\s*[=:]\s*)("[^"\r\n]*"|''[^''\r\n]*''|[^,;\r\n]+)', '$1[redacted]'
    $text = $text -replace '(?i)(-{1,2}(?:password|passwd|pwd|token|secret|credential|api[_-]?key|access[_-]?token)(?:\s+|\s*[:=]\s*))("[^"\r\n]*"|''[^''\r\n]*''|[^\s,;]+)', '$1[redacted]'
    $text = $text -replace '\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b', '[redacted]'
    $text = $text -replace '(?i)(https?://)[^/@\s]+:[^/@\s]+@', '$1[redacted]@'
    $text = $text -replace '(https?://[^\s?]+)\?[^\s]+', '$1?[redacted]'
    $text = $text -replace '[\r\n\t]+', ' '
    if ($text.Length -gt $Limit) { $text = $text.Substring(0, $Limit) }
    return $text
}
function Read-Service([string]$Name) {
    try {
        $s = Get-CimInstance Win32_Service -Filter "Name='$Name'" -ErrorAction Stop
        if (-not $s) { return @{ name=$Name; present=$false } }
        return @{ name=$Name; present=$true; state=[string]$s.State; pid=[int]$s.ProcessId;
            start_mode=[string]$s.StartMode; exit_code=[int]$s.ExitCode;
            service_exit_code=[int]$s.ServiceSpecificExitCode; path=Safe-Text $s.PathName 240 }
    } catch { return @{ name=$Name; present=$null; read_error='SERVICE_QUERY_FAILED' } }
}
function Read-Binary([string]$Path) {
    try {
        if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return @{ present=$false } }
        $item = Get-Item -LiteralPath $Path -ErrorAction Stop
        $sig = Get-AuthenticodeSignature -LiteralPath $Path -ErrorAction Stop
        return @{ present=$true; file_version=[string]$item.VersionInfo.FileVersion;
            product_version=[string]$item.VersionInfo.ProductVersion;
            sha256=(Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant();
            signature_status=[string]$sig.Status; signer=Safe-Text $sig.SignerCertificate.Subject 160 }
    } catch { return @{ present=$null; read_error='BINARY_READ_FAILED' } }
}
$expectedMachine = '__EXPECTED_MACHINE__'
$backendUrl = '__BACKEND_URL__'
$computer = $null
$os = $null
$principal = $null
try {
    $computer = Get-CimInstance Win32_ComputerSystem -ErrorAction Stop
    $os = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion' -ErrorAction Stop
    $principal = [Security.Principal.WindowsPrincipal]([Security.Principal.WindowsIdentity]::GetCurrent())
    Set-CollectionStatus 'system_identity' 'complete'
} catch { Set-CollectionStatus 'system_identity' 'failed' 'SYSTEM_QUERY_FAILED' }
$computerSid = ''
try {
    if (-not $computer) { throw 'computer_query_unavailable' }
    $account = [Security.Principal.NTAccount]::new([string]$computer.Domain, ([string]$env:COMPUTERNAME + '$'))
    $computerSid = $account.Translate([Security.Principal.SecurityIdentifier]).Value
} catch { }
$agentRoot = Join-Path $env:ProgramData 'NightOwl\AgentDotNet'
$agentExe = Join-Path $agentRoot 'NightOwl.Agent.Windows.exe'
$updaterExe = Join-Path $agentRoot 'NightOwl.Agent.Updater.exe'
$configPath = Join-Path $env:ProgramData 'NightOwl\Config\agent.config.json'
$configLocation = 'current_config_dir'
$configPathAccessible = $true
try {
    if (-not (Test-Path -LiteralPath $configPath -PathType Leaf -ErrorAction Stop)) {
        $legacyConfigPath = Join-Path $agentRoot 'agent.config.json'
        if (Test-Path -LiteralPath $legacyConfigPath -PathType Leaf -ErrorAction Stop) {
            $configPath = $legacyConfigPath
            $configLocation = 'legacy_install_dir'
        } else { $configLocation = 'missing' }
    }
} catch {
    $configPathAccessible = $false
    $configLocation = 'inaccessible'
    Set-CollectionStatus 'agent_configuration' 'partial' 'CONFIG_PATH_QUERY_FAILED'
}
$versionPath = Join-Path $agentRoot 'agent.version.json'
$releaseVersion = ''
try { $releaseVersion = [string](Get-Content -LiteralPath $versionPath -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop).version } catch { }
$identityPath = Join-Path $env:ProgramData 'NightOwl\Identity\agent.identity.json'
$config = @{ present=$null; valid=$null; json_valid=$null; config_location=$configLocation;
    machine_id_matches=$null; token_present=$null; backend_host_matches=$null;
    identity_present=$null; identity_valid=$null; identity_machine_id_matches=$null }
try {
    if (-not $configPathAccessible) { throw 'config_path_query_failed' }
    $config.present = Test-Path -LiteralPath $configPath -PathType Leaf -ErrorAction Stop
    $config.identity_present = Test-Path -LiteralPath $identityPath -PathType Leaf -ErrorAction Stop
    if ($config.present) {
        try {
            $cfg = Get-Content -LiteralPath $configPath -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
            $config.json_valid = $true
            $config.machine_id_matches = ([string]$cfg.machineId -ceq $expectedMachine)
            $config.token_present = ([string]$cfg.agentToken).Length -gt 0
            try {
                $configuredHost = ([uri][string]$cfg.serverBaseUrl).DnsSafeHost
                $config.backend_host_matches = ($configuredHost -and $configuredHost -ieq ([uri]$backendUrl).DnsSafeHost)
            } catch { $config.backend_host_matches = $false }
            $config.valid = ($config.machine_id_matches -and $config.token_present -and $config.backend_host_matches)
        } catch {
            $config.json_valid = $false
            $config.valid = $false
            $config.parse_error='CONFIG_JSON_INVALID'
        }
    } elseif ($config.present -eq $false) {
        $config.valid = $false
        $config.json_valid = $false
    }
    if ($config.identity_present) {
        try {
            $identity = Get-Content -LiteralPath $identityPath -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
            $config.identity_valid = $true
            $config.identity_machine_id_matches = ([string]$identity.machine_id -ceq $expectedMachine)
        } catch {
            $config.identity_valid=$false
            $config.identity_machine_id_matches=$false
        }
    } elseif ($config.identity_present -eq $false) {
        $config.identity_valid=$false
        $config.identity_machine_id_matches=$false
    }
    Set-CollectionStatus 'agent_configuration' 'complete'
} catch {
    $config.read_error = if ($configLocation -eq 'inaccessible') {'CONFIG_PATH_QUERY_FAILED'} else {'CONFIG_QUERY_FAILED'}
    Set-CollectionStatus 'agent_configuration' 'partial' $config.read_error
}
$backend = @{ host=([uri]$backendUrl).DnsSafeHost; dns='UNKNOWN'; https='UNKNOWN'; tls='UNKNOWN';
    http_status=$null; redirected=$false; redirect_target_scheme=''; redirect_target_host=''; error_code=''; exception_type='' }
try {
    [void][System.Net.Dns]::GetHostAddresses($backend.host)
    $backend.dns='RESOLVED'
} catch { $backend.dns='FAILED' }
$response = $null
try {
    $request = [System.Net.HttpWebRequest]::Create([uri]$backendUrl)
    $request.Method = 'GET'
    $request.Timeout = 8000
    $request.ReadWriteTimeout = 8000
    $request.AllowAutoRedirect = $false
    $request.UserAgent = 'NightOwl-Agent-Diagnostic/1.0'
    try { $response = [System.Net.HttpWebResponse]$request.GetResponse() }
    catch [System.Net.WebException] {
        if ($_.Exception.Response -is [System.Net.HttpWebResponse]) {
            $response = [System.Net.HttpWebResponse]$_.Exception.Response
        } else { throw }
    }
    $backend.https='REACHABLE'; $backend.tls='VALID'; $backend.http_status=[int]$response.StatusCode
    $backend.redirected=($backend.http_status -ge 300 -and $backend.http_status -lt 400)
    if ($backend.redirected -and $response.Headers['Location']) {
        try {
            $redirectTarget = [uri]::new([uri]$backendUrl, [string]$response.Headers['Location'])
            $backend.redirect_target_scheme=$redirectTarget.Scheme.ToLowerInvariant()
            $backend.redirect_target_host=$redirectTarget.DnsSafeHost
        } catch { $backend.error_code='BACKEND_REDIRECT_LOCATION_INVALID' }
    }
    if ($backend.redirected) {
        Set-CollectionStatus 'backend_https' 'partial' 'BACKEND_HTTP_REDIRECT'
    } elseif ($backend.http_status -ge 500) {
        Set-CollectionStatus 'backend_https' 'partial' 'BACKEND_HTTP_SERVER_ERROR'
    } else { Set-CollectionStatus 'backend_https' 'complete' }
} catch {
    $rootException=$_.Exception
    $leafException=$rootException
    $webException=$null
    $socketException=$null
    while ($leafException) {
        if ($leafException -is [System.Net.WebException]) { $webException=$leafException }
        if ($leafException -is [System.Net.Sockets.SocketException]) { $socketException=$leafException }
        if ($leafException.InnerException) { $leafException=$leafException.InnerException } else { break }
    }
    $backend.exception_type=$leafException.GetType().Name.ToUpperInvariant()
    if ($webException -and $webException.Response -is [System.Net.HttpWebResponse]) {
        $response=[System.Net.HttpWebResponse]$webException.Response
        $backend.https='REACHABLE'; $backend.tls='VALID'; $backend.http_status=[int]$response.StatusCode
        $backend.redirected=($backend.http_status -ge 300 -and $backend.http_status -lt 400)
        if ($backend.redirected -and $response.Headers['Location']) {
            try {
                $redirectTarget = [uri]::new([uri]$backendUrl, [string]$response.Headers['Location'])
                $backend.redirect_target_scheme=$redirectTarget.Scheme.ToLowerInvariant()
                $backend.redirect_target_host=$redirectTarget.DnsSafeHost
            } catch { $backend.error_code='BACKEND_REDIRECT_LOCATION_INVALID' }
        }
        if ($backend.redirected) { Set-CollectionStatus 'backend_https' 'partial' 'BACKEND_HTTP_REDIRECT' }
        elseif ($backend.http_status -ge 500) { Set-CollectionStatus 'backend_https' 'partial' 'BACKEND_HTTP_SERVER_ERROR' }
        else { Set-CollectionStatus 'backend_https' 'complete' }
    } elseif ($webException) {
        switch ([string]$webException.Status) {
            'TrustFailure' { $backend.error_code='BACKEND_TLS_VALIDATION_FAILED'; $backend.tls='INVALID' }
            'SecureChannelFailure' { $backend.error_code='BACKEND_TLS_HANDSHAKE_FAILED'; $backend.tls='INVALID' }
            'NameResolutionFailure' { $backend.error_code='BACKEND_DNS_FAILED' }
            'ProxyNameResolutionFailure' { $backend.error_code='BACKEND_PROXY_DNS_FAILED' }
            'ConnectFailure' { $backend.error_code='BACKEND_CONNECT_FAILED' }
            'Timeout' { $backend.error_code='BACKEND_TIMEOUT' }
            default { $backend.error_code='BACKEND_WEB_REQUEST_FAILED' }
        }
        $backend.https='FAILED'
        Set-CollectionStatus 'backend_https' 'failed' $backend.error_code
    } elseif ($socketException) {
        switch ([string]$socketException.SocketErrorCode) {
            'HostNotFound' { $backend.error_code='BACKEND_DNS_FAILED' }
            'ConnectionRefused' { $backend.error_code='BACKEND_CONNECT_FAILED' }
            'TimedOut' { $backend.error_code='BACKEND_TIMEOUT' }
            default { $backend.error_code='BACKEND_SOCKET_FAILED' }
        }
        $backend.https='FAILED'; Set-CollectionStatus 'backend_https' 'failed' $backend.error_code
    } elseif ($leafException -is [System.InvalidOperationException]) {
        $backend.error_code='BACKEND_PROBE_INVALID_OPERATION'
        $backend.https='FAILED'; Set-CollectionStatus 'backend_https' 'failed' $backend.error_code
    } else {
        $backend.error_code='BACKEND_PROBE_FAILED'
        $backend.https='FAILED'; Set-CollectionStatus 'backend_https' 'failed' $backend.error_code
    }
} finally {
    if ($response) { $response.Close() }
}
if ($backend.dns -eq 'RESOLVED' -and $backend.https -eq 'REACHABLE') {
    Set-CollectionStatus 'backend_connectivity' $(if ($backend.redirected -or $backend.http_status -ge 500) {'partial'} else {'complete'}) $(if ($backend.redirected) {'BACKEND_HTTP_REDIRECT'} elseif ($backend.http_status -ge 500) {'BACKEND_HTTP_SERVER_ERROR'} else {''})
} else {
    Set-CollectionStatus 'backend_connectivity' 'partial' $(if ($backend.error_code) {$backend.error_code} else {'BACKEND_CONNECTIVITY_INCOMPLETE'})
}
$events = @()
try {
    $events = @(Get-WinEvent -FilterHashtable @{LogName='System'; StartTime=(Get-Date).AddDays(-14);
        Id=@(7000,7001,7009,7011,7023,7024,7031,7034,7036)} -MaxEvents 40 -ErrorAction Stop |
        Where-Object { $_.Message -match 'NightOwlAgentDotNet|NightOwl\.Agent\.Updater|NightOwl Agent' } |
        Select-Object -First 6 | ForEach-Object { @{ log='System'; provider=Safe-Text $_.ProviderName 80;
            id=[int]$_.Id; time=$_.TimeCreated.ToUniversalTime().ToString('o'); message=Safe-Text $_.Message 320 } })
    Set-CollectionStatus 'scm_events' 'complete'
} catch { $events=@(@{log='System'; read_error='EVENT_QUERY_FAILED'}); Set-CollectionStatus 'scm_events' 'failed' 'SCM_EVENT_QUERY_FAILED' }
$dotnet = @()
try {
    $dotnet = @(Get-WinEvent -FilterHashtable @{LogName='Application'; StartTime=(Get-Date).AddDays(-14)} -MaxEvents 80 -ErrorAction Stop |
        Where-Object { $_.ProviderName -match '\.NET Runtime|Application Error' -and $_.Message -match 'NightOwl' } |
        Select-Object -First 6 | ForEach-Object { @{ log='Application'; provider=Safe-Text $_.ProviderName 80;
            id=[int]$_.Id; time=$_.TimeCreated.ToUniversalTime().ToString('o'); message=Safe-Text $_.Message 320 } })
    Set-CollectionStatus 'dotnet_events' 'complete'
} catch { $dotnet=@(@{log='Application'; read_error='EVENT_QUERY_FAILED'}); Set-CollectionStatus 'dotnet_events' 'failed' 'DOTNET_EVENT_QUERY_FAILED' }
function Read-RecentLog([string]$Path) {
    try {
        if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return @{ present=$false; entries=@() } }
        $rows = @(Get-Content -LiteralPath $Path -Tail 160 -ErrorAction Stop | ForEach-Object {
            try {
                $entry = $_ | ConvertFrom-Json -ErrorAction Stop
                @{ timestamp=Safe-Text $entry.timestamp 40; event=Safe-Text $entry.event 100;
                    level=Safe-Text $entry.level 30; error_code=Safe-Text $entry.error_code 80;
                    message=Safe-Text $entry.message 240 }
            } catch { $null }
        } | Where-Object { $_ -and ($_.level -match '(?i)error|critical|warning' -or $_.error_code) } | Select-Object -Last 6)
        return @{ present=$true; entries=$rows }
    } catch { return @{ present=$null; read_error='LOG_READ_FAILED'; entries=@() } }
}
$serviceNames = @('NightOwlAgentDotNet')
$services = @()
try {
    $services = @($serviceNames | ForEach-Object { Read-Service $_ })
    Set-CollectionStatus 'agent_services' $(if ($services | Where-Object read_error) {'partial'} else {'complete'}) $(if ($services | Where-Object read_error) {'SERVICE_QUERY_FAILED'} else {''})
} catch { Set-CollectionStatus 'agent_services' 'failed' 'SERVICE_QUERY_FAILED' }
$processes = @()
try {
    $processes = @(Get-CimInstance Win32_Process -Filter "Name='NightOwl.Agent.Updater.exe'" -ErrorAction Stop |
        Select-Object -First 4 | ForEach-Object { @{ name=([IO.Path]::GetFileNameWithoutExtension([string]$_.Name)); pid=[int]$_.ProcessId } })
    Set-CollectionStatus 'updater_process' 'complete'
} catch { Set-CollectionStatus 'updater_process' 'partial' 'UPDATER_PROCESS_QUERY_FAILED' }
$trayTask = @{ present=$false; state='NOT_FOUND' }
try {
    $t = Get-ScheduledTask -TaskName 'NightOwl Agent Tray' -ErrorAction Stop
    $trayTask = @{ present=$true; state=[string]$t.State }
    Set-CollectionStatus 'tray_task' 'complete'
} catch {
    $taskErrorId = [string]$_.FullyQualifiedErrorId
    if ($taskErrorId -match '(?i)NoMSFT_ScheduledTaskObjectsFound|ObjectNotFound') {
        $trayTask = @{ present=$false; state='NOT_FOUND' }
        Set-CollectionStatus 'tray_task' 'complete'
    } else {
        $trayTask = @{ present=$null; state='UNKNOWN'; read_error='TRAY_TASK_QUERY_FAILED' }
        Set-CollectionStatus 'tray_task' 'partial' 'TRAY_TASK_QUERY_FAILED'
    }
}
$identityDomain = [string]$computer.Domain
if (-not $computer) { $identityDomain = '' }
$binaries = @{agent=(Read-Binary $agentExe); updater=(Read-Binary $updaterExe)}
if ($binaries.agent.read_error -or $binaries.updater.read_error) {
    Set-CollectionStatus 'agent_binaries' 'partial' 'BINARY_QUERY_FAILED'
} else { Set-CollectionStatus 'agent_binaries' 'complete' }
$logs = @{agent=(Read-RecentLog (Join-Path $env:ProgramData 'NightOwlLogsagent-dotnet.jsonl'));
    updater=(Read-RecentLog (Join-Path $env:ProgramData 'NightOwlLogsagent-updater.jsonl'))}
if ($logs.agent.read_error -or $logs.updater.read_error) {
    Set-CollectionStatus 'agent_logs' 'partial' 'LOG_QUERY_FAILED'
} else { Set-CollectionStatus 'agent_logs' 'complete' }
@{
    hostname=[string]$env:COMPUTERNAME; windows_name=$(if ($os) {[string]$os.ProductName} else {''});
    build=$(if ($os) {[int]$os.CurrentBuildNumber} else {$null}); architecture=$(if ([Environment]::Is64BitOperatingSystem) {'x64'} else {'x86'});
    powershell_major=[int]$PSVersionTable.PSVersion.Major;
    admin=$(if ($principal) {[bool]$principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)} else {$null});
    part_of_domain=$(if ($computer) {[bool]$computer.PartOfDomain} else {$null}); domain=$identityDomain; computer_sid=$computerSid;
    expected_machine_id=$expectedMachine; agent_version=$(if ($releaseVersion -match '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+-[A-Za-z0-9.-]{1,32}$') {$releaseVersion} else {(Read-Binary $agentExe).product_version});
    services=$services; updater_service_model='on_demand_process'; updater_processes=$processes; tray_task=$trayTask;
    binaries=$binaries;
    configuration=$config; backend=$backend; scm_events=$events; dotnet_events=$dotnet;
    collection_status=@($collectionStatus.Values);
    logs=$logs
} | ConvertTo-Json -Compress -Depth 8
'''.replace('__EXPECTED_MACHINE__', expected).replace('__BACKEND_URL__', backend)


def sanitize_diagnostics(data, *, expected_machine_id):
    """Whitelist remote fields and classify evidence; never persist raw WinRM output."""
    if not isinstance(data, dict):
        raise ValueError('diagnostic_payload_invalid')
    if data.get('expected_machine_id') != expected_machine_id:
        raise ValueError('diagnostic_identity_mismatch')

    def text(value, limit=MAX_TEXT):
        if not isinstance(value, str):
            return ''
        value = _AUTH_VALUE.sub(lambda match: f'{match.group(1)}{match.group(2)}[redacted]', value)
        value = _SECRET.sub(lambda match: match.group(1) + '[redacted]', value)
        value = _SECRET_OPTION.sub(lambda match: match.group(1) + '[redacted]', value)
        value = _JWT.sub('[redacted]', value)
        value = _URL_USERINFO.sub(r'\1[redacted]@', value)
        value = re.sub(r'https?://[^\s?]+\?[^\s]+', '[url-redacted]', value)
        return value.replace('\r', ' ').replace('\n', ' ').replace('\t', ' ')[:limit]

    def safe_value(key, value):
        if key in ('message', 'provider', 'event', 'level', 'error_code', 'timestamp', 'time'):
            return text(value, 320)
        if key in ('present', 'valid', 'json_valid', 'machine_id_matches', 'token_present', 'backend_host_matches', 'redirected',
                   'identity_present', 'identity_valid', 'identity_machine_id_matches'):
            return value if type(value) is bool else None
        if key in ('pid', 'exit_code', 'service_exit_code', 'id', 'http_status'):
            return value if type(value) is int and 0 <= value <= 2**31 - 1 else None
        if key == 'sha256':
            return value.lower() if isinstance(value, str) and re.fullmatch(r'[a-fA-F0-9]{64}', value) else ''
        if key in ('name', 'state', 'start_mode', 'log', 'signature_status', 'file_version', 'product_version', 'signer', 'read_error', 'dns', 'https', 'tls', 'config_location', 'redirect_target_scheme', 'exception_type'):
            return text(value, 160)
        if key == 'error_code':
            return value if isinstance(value, str) and re.fullmatch(r'[A-Z0-9_]{1,64}', value) else ''
        return None

    def safe_items(value, fields):
        if not isinstance(value, list):
            return []
        return [{key: safe_value(key, item.get(key)) for key in fields if key in item}
                for item in value[:MAX_ITEMS] if isinstance(item, dict)]

    raw_collection = data.get('collection_status')
    collection_status = []
    if isinstance(raw_collection, list):
        for item in raw_collection[:16]:
            if not isinstance(item, dict):
                continue
            category = item.get('category')
            status = item.get('status')
            error_code = item.get('error_code')
            if not isinstance(category, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}', category):
                continue
            if status not in ('complete', 'partial', 'failed'):
                status = 'failed'
            safe = {'category': category, 'status': status}
            if isinstance(error_code, str) and re.fullmatch(r'[A-Z0-9_]{1,64}', error_code):
                safe['error_code'] = error_code
            collection_status.append(safe)

    result = {
        'identity': {key: text(data.get(key), 160) for key in ('hostname', 'windows_name', 'domain', 'computer_sid')},
        'agent_version': text(data.get('agent_version'), 80),
        'services': safe_items(data.get('services'), ('name','present','state','pid','start_mode','exit_code','service_exit_code','read_error')),
        'updater_service_model': 'on_demand_process' if data.get('updater_service_model') == 'on_demand_process' else 'unknown',
        'updater_processes': safe_items(data.get('updater_processes'), ('name','pid')),
        'tray_task': safe_items([data.get('tray_task')], ('present','state')),
        'binaries': {}, 'configuration': {}, 'backend': {},
        'scm_events': safe_items(data.get('scm_events'), ('log','provider','id','time','message','read_error')),
        'dotnet_events': safe_items(data.get('dotnet_events'), ('log','provider','id','time','message','read_error')),
        'logs': {}, 'collection_status': collection_status,
        'facts': [], 'hypotheses': [], 'recommendations': [],
    }
    remote_execution = data.get('_remote_execution') if isinstance(data.get('_remote_execution'), dict) else {}
    if remote_execution:
        exit_code = remote_execution.get('exit_code')
        category = remote_execution.get('error_category')
        result['execution'] = {
            'exit_code': exit_code if type(exit_code) is int and 0 <= exit_code <= 2**31 - 1 else None,
            'error_category': category if isinstance(category, str) and re.fullmatch(r'[A-Z0-9_]{1,64}', category) else '',
            'stderr': text(remote_execution.get('stderr'), MAX_TEXT),
        }
    for name in ('agent', 'updater'):
        binary = data.get('binaries', {}).get(name, {}) if isinstance(data.get('binaries'), dict) else {}
        result['binaries'][name] = {key: safe_value(key, binary.get(key))
                                    for key in ('present','file_version','product_version','sha256','signature_status','signer','read_error') if key in binary}
    config = data.get('configuration') if isinstance(data.get('configuration'), dict) else {}
    result['configuration'] = {key: safe_value(key, config.get(key)) for key in ('present','valid','json_valid','machine_id_matches','token_present','backend_host_matches','identity_present','identity_valid','identity_machine_id_matches','config_location','read_error') if key in config}
    if config.get('parse_error'):
        result['configuration']['parse_error'] = 'CONFIG_JSON_INVALID'
    backend = data.get('backend') if isinstance(data.get('backend'), dict) else {}
    result['backend'] = {key: text(backend.get(key), 160) if key in ('host','redirect_target_host') else safe_value(key, backend.get(key))
                         for key in ('host','dns','https','tls','http_status','redirected','redirect_target_scheme',
                                     'redirect_target_host','error_code','exception_type') if key in backend}
    raw_logs = data.get('logs') if isinstance(data.get('logs'), dict) else {}
    for name in ('agent','updater'):
        log = raw_logs.get(name) if isinstance(raw_logs.get(name), dict) else {}
        result['logs'][name] = {'present': safe_value('present', log.get('present')), 'read_error': text(log.get('read_error'), 80),
                                'entries': safe_items(log.get('entries'), ('timestamp','event','level','error_code','message'))}

    services = result['services']
    agent = next((item for item in services if item.get('name') == 'NightOwlAgentDotNet'), {})
    if agent.get('state') == 'Running':
        result['facts'].append('agent_service_running')
    elif agent.get('present') is False:
        result['facts'].append('agent_service_missing')
        result['hypotheses'].append('agent_service_removed_or_installation_incomplete')
        result['recommendations'].append('review_agent_installation_before_repair')
    elif agent.get('state') == 'Stopped':
        result['facts'].append('agent_service_stopped')
        result['hypotheses'].append('service_exit_or_startup_failure')
        result['recommendations'].append('review_service_exit_codes_and_recent_events')
    if result['configuration'].get('present') is False:
        result['facts'].append('agent_configuration_missing')
        result['recommendations'].append('verify_agent_configuration_presence_without_exposing_credentials')
    elif result['configuration'].get('valid') is False:
        result['facts'].append('agent_configuration_invalid')
        result['recommendations'].append('inspect_configuration_integrity_without_exposing_credentials')
    if result['configuration'].get('present') is True and result['configuration'].get('machine_id_matches') is False:
        result['facts'].append('local_machine_identity_mismatch')
        result['recommendations'].append('stop_recovery_and_resolve_identity_binding')
    if result['configuration'].get('identity_present') is False:
        result['facts'].append('local_identity_file_missing')
        result['recommendations'].append('verify_local_identity_file_before_agent_reenrollment')
    elif result['configuration'].get('identity_valid') is False or result['configuration'].get('identity_machine_id_matches') is False:
        result['facts'].append('local_identity_file_invalid_or_mismatched')
        result['recommendations'].append('resolve_local_identity_file_before_agent_reenrollment')
    for name, binary in result['binaries'].items():
        if binary.get('present') is False:
            result['facts'].append(f'{name}_binary_missing')
            result['hypotheses'].append(f'{name}_installation_incomplete_or_removed')
            result['recommendations'].append('verify_signed_installer_and_installed_file_inventory')
        elif binary.get('signature_status') not in (None, '', 'Valid'):
            result['facts'].append(f'{name}_signature_not_valid')
            result['recommendations'].append('verify_binary_provenance_before_recovery')
    if result['backend'].get('dns') == 'FAILED':
        result['facts'].append('backend_dns_resolution_failed')
        result['hypotheses'].append('endpoint_dns_configuration_or_name_resolution')
        result['recommendations'].append('review_endpoint_dns_configuration_and_resolution')
    if any(item.get('id') in (7031, 7034) for item in result['scm_events']):
        result['facts'].append('scm_recorded_unexpected_service_termination')
        result['hypotheses'].append('agent_process_crash_or_unhandled_failure')
        result['recommendations'].append('correlate_service_termination_with_dotnet_events_and_agent_log')
    if any(item.get('exit_code', 0) not in (0, None) or item.get('service_exit_code', 0) not in (0, None)
           for item in services if item.get('name') == 'NightOwlAgentDotNet'):
        result['facts'].append('agent_service_reported_nonzero_exit_code')
        result['hypotheses'].append('windows_service_start_or_runtime_failure')
        result['recommendations'].append('review_agent_service_exit_codes_and_correlated_event_timestamps')
    log_codes = {entry.get('error_code') for name in ('agent', 'updater')
                 for entry in result['logs'].get(name, {}).get('entries', []) if entry.get('error_code')}
    if 'HEARTBEAT_TIMEOUT' in log_codes:
        result['facts'].append('agent_log_contains_heartbeat_timeout')
        result['hypotheses'].append('agent_to_backend_network_or_authentication_path')
        result['recommendations'].append('compare_backend_dns_tls_and_recent_agent_error_timestamps')
    if result['backend'].get('tls') == 'INVALID':
        result['facts'].append('backend_tls_validation_failed')
        result['recommendations'].append('review_backend_certificate_trust_and_hostname')
    elif result['backend'].get('https') == 'FAILED':
        result['facts'].append('backend_https_unreachable')
        result['hypotheses'].append('network_policy_dns_or_backend_availability')
        result['recommendations'].append('review_remote_dns_route_firewall_and_backend_health')
    if not result['facts']:
        result['facts'].append('no_definitive_failure_observed')
        result['hypotheses'].append('available_evidence_did_not_confirm_a_root_cause')
    return result


def diagnostic_script_output_limit():
    return MAX_DIAGNOSTIC_BYTES
