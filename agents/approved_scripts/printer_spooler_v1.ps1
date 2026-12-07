$ErrorActionPreference = 'Stop'
$state = 'Unknown'
$startup = 'Unknown'
$count = 0
try {
    $service = Get-Service -Name Spooler -ErrorAction Stop
    if ($service.Status -in @('Running','Stopped')) { $state = [string]$service.Status } else { $state = 'Other' }
    $cim = Get-CimInstance -ClassName Win32_Service -Filter "Name='Spooler'" -ErrorAction Stop
    switch ([string]$cim.StartMode) {
        'Auto' { $startup = 'Automatic' }
        'Manual' { $startup = 'Manual' }
        'Disabled' { $startup = 'Disabled' }
        default { $startup = 'Other' }
    }
    try { $count = [Math]::Min(10000, @((Get-Printer -ErrorAction Stop)).Count) } catch { $count = 0 }
} catch { }
[ordered]@{ spooler_state = $state; startup_type = $startup; queue_count = [int]$count } | ConvertTo-Json -Compress -Depth 4
