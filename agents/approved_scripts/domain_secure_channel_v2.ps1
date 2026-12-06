$ErrorActionPreference = 'Stop'
$computer = [Environment]::MachineName
$queryStatus = 'complete'
$membership = 'indeterminate'
$domain = $null
$secure = 'indeterminate'
try {
    $system = Get-CimInstance -ClassName Win32_ComputerSystem -ErrorAction Stop
    if ($system.PartOfDomain -isnot [bool]) { throw 'DomainMembershipUnavailable' }
    if ($system.PartOfDomain) {
        $membership = 'joined'
        $domain = [string]$system.Domain
        if ([string]::IsNullOrWhiteSpace($domain)) { throw 'DomainNameUnavailable' }
        try {
            if (Test-ComputerSecureChannel -ErrorAction Stop) { $secure = 'secure' } else { $secure = 'not_secure' }
        } catch {
            $queryStatus = 'partial'
        }
    } else {
        $membership = 'not_joined'
        $secure = 'not_applicable'
    }
} catch {
    $queryStatus = 'failed'
    $membership = 'indeterminate'
    $domain = $null
    $secure = 'indeterminate'
}
[ordered]@{ computer_name = $computer; query_status = $queryStatus; domain_membership = $membership;
    domain = $domain; secure_channel = $secure } | ConvertTo-Json -Compress -Depth 4
