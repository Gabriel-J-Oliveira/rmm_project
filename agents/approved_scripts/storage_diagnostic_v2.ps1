$ErrorActionPreference = 'Stop'
$queryStatus = 'complete'
$volumes = @()
try {
    $items = @(Get-CimInstance -ClassName Win32_LogicalDisk -Filter 'DriveType=3' -ErrorAction Stop | Select-Object -First 33)
    if ($items.Count -gt 32) { throw 'VolumeCountLimitExceeded' }
    foreach ($item in $items) {
        if ([string]::IsNullOrWhiteSpace([string]$item.DeviceID) -or $null -eq $item.FreeSpace -or $null -eq $item.Size -or
            [long]$item.FreeSpace -lt 0 -or [long]$item.Size -lt [long]$item.FreeSpace) { throw 'IncompleteVolumeEvidence' }
    }
    $volumes = @($items | ForEach-Object {
        [ordered]@{ drive = ([string]$_.DeviceID).ToUpperInvariant(); filesystem = [string]$_.FileSystemName
            free_bytes = [long]$_.FreeSpace; total_bytes = [long]$_.Size }
    })
} catch {
    $queryStatus = 'failed'
    $volumes = $null
}
[ordered]@{ query_status = $queryStatus; volumes = $volumes } | ConvertTo-Json -Compress -Depth 5
