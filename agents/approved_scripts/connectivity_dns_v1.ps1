$ErrorActionPreference = 'Stop'
$p = $scriptParameters
$addresses = @()
$resolution = 'not_resolved'
try {
    $answers = @(Resolve-DnsName -Name $p.hostname -ErrorAction Stop | Where-Object { $_.IPAddress } | Select-Object -First 8)
    $addresses = @($answers | ForEach-Object { [string]$_.IPAddress })
    if ($addresses.Count -gt 0) { $resolution = 'resolved' }
} catch { }
[ordered]@{ hostname = $p.hostname; resolution = $resolution; addresses = $addresses } | ConvertTo-Json -Compress -Depth 4
