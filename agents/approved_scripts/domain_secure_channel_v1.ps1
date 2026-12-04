$ErrorActionPreference = 'Stop'
$computer = [Environment]::MachineName
$domain = ''
$secure = 'unknown'
try {
    $system = Get-CimInstance -ClassName Win32_ComputerSystem -ErrorAction Stop
    if ($system.PartOfDomain) {
        $domain = [string]$system.Domain
        try {
            if (Test-ComputerSecureChannel -ErrorAction Stop) { $secure = 'secure' } else { $secure = 'not_secure' }
        } catch { $secure = 'unknown' }
    }
} catch { }
[ordered]@{ computer_name = $computer; domain = $domain; secure_channel = $secure } | ConvertTo-Json -Compress -Depth 4
