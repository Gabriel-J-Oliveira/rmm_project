$ErrorActionPreference = 'Stop'
$spoolerState = 'Unknown'
$serviceStatus = 'failed'
$startupType = 'Unknown'
$startupStatus = 'failed'
$queueCount = $null
$queueStatus = 'failed'
try {
    $service = Get-Service -Name Spooler -ErrorAction Stop
    if ($service.Status -in @('Running','Stopped')) { $spoolerState = [string]$service.Status } else { $spoolerState = 'Other' }
    $serviceStatus = 'complete'
} catch { }
try {
    $cim = Get-CimInstance -ClassName Win32_Service -Filter "Name='Spooler'" -ErrorAction Stop
    switch ([string]$cim.StartMode) {
        'Auto' { $startupType = 'Automatic' }
        'Manual' { $startupType = 'Manual' }
        'Disabled' { $startupType = 'Disabled' }
        default { $startupType = 'Other' }
    }
    $startupStatus = 'complete'
} catch { }
try {
    $printers = @(Get-Printer -ErrorAction Stop | Select-Object -First 10001)
    if ($printers.Count -gt 10000) { throw 'QueueCountLimitExceeded' }
    $queueCount = $printers.Count
    $queueStatus = 'complete'
} catch { }
$statuses = @($serviceStatus, $startupStatus, $queueStatus)
$collectionStatus = if ($statuses -contains 'failed' -and $statuses -contains 'complete') { 'partial' } `
    elseif ($statuses -contains 'failed') { 'failed' } else { 'complete' }
[ordered]@{ collection_status = $collectionStatus; service_query_status = $serviceStatus;
    spooler_state = $spoolerState; startup_query_status = $startupStatus; startup_type = $startupType;
    queue_query_status = $queueStatus; queue_count = $queueCount } | ConvertTo-Json -Compress -Depth 4
