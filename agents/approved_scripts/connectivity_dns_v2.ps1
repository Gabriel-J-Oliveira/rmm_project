$ErrorActionPreference = 'Stop'
$p = $scriptParameters
$addresses = @()
$queryFailed = $false
foreach ($type in @('A', 'AAAA')) {
    try {
        $records = @(Resolve-DnsName -Name $p.hostname -Type $type -ErrorAction Stop |
            Where-Object { $_.IPAddress } | Select-Object -First 8)
        $addresses += @($records | ForEach-Object { [string]$_.IPAddress })
    } catch {
        $errorId = [string]$_.FullyQualifiedErrorId
        if ($errorId -notmatch 'DNS_ERROR_RCODE_(NAME_ERROR|NXRRSET)') { $queryFailed = $true }
    }
}
$addresses = @($addresses | Select-Object -Unique -First 8)
if ($queryFailed) { $addresses = @() }
$queryStatus = if ($queryFailed) { 'failed' } else { 'complete' }
$resolution = if ($queryFailed) { 'indeterminate' } elseif ($addresses.Count) { 'resolved' } else { 'no_ip_records' }
[ordered]@{ hostname = $p.hostname; query_status = $queryStatus; resolution = $resolution; addresses = $addresses } |
    ConvertTo-Json -Compress -Depth 4
