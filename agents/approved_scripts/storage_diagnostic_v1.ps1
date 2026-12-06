$ErrorActionPreference = 'Stop'
$volumes = @()
try {
    $volumes = @(Get-CimInstance -ClassName Win32_LogicalDisk -Filter 'DriveType=3' -ErrorAction Stop |
        Select-Object -First 32 | ForEach-Object {
            [ordered]@{ drive = ([string]$_.DeviceID).ToUpperInvariant(); filesystem = [string]$_.FileSystemName
                free_bytes = [long]$_.FreeSpace; total_bytes = [long]$_.Size }
        })
} catch { }
[ordered]@{ volumes = $volumes } | ConvertTo-Json -Compress -Depth 5
