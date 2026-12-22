param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^(?i)[a-f0-9]{40}$')]
    [string]$CertificateThumbprint,
    [string]$OutputDirectory = 'artifacts/rec04-gpo',
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $PSScriptRoot
$resolvedOutput = [IO.Path]::GetFullPath((Join-Path $repoRoot $OutputDirectory))
$sourcePaths = @(
    (Join-Path $PSScriptRoot 'Invoke-NightOwlRecoveryBootstrap.ps1'),
    (Join-Path $PSScriptRoot 'Recover-NightOwlAgent.ps1')
)

$cert = @(
    Get-ChildItem Cert:\LocalMachine\My, Cert:\CurrentUser\My -ErrorAction SilentlyContinue |
        Where-Object { $_.Thumbprint -ieq $CertificateThumbprint -and $_.HasPrivateKey -and
            $_.NotBefore -le (Get-Date) -and $_.NotAfter -gt (Get-Date) -and
            @($_.EnhancedKeyUsageList | Where-Object { $_.ObjectId.Value -eq '1.3.6.1.5.5.7.3.3' }).Count -gt 0 }
) | Select-Object -First 1
if (-not $cert) { throw 'RECOVERY_CODESIGN_CERTIFICATE_NOT_FOUND_OR_INVALID' }
if (-not (Test-Path -LiteralPath $resolvedOutput)) {
    New-Item -ItemType Directory -Path $resolvedOutput -Force | Out-Null
} elseif (-not $Force) {
    throw 'RECOVERY_PACKAGE_OUTPUT_EXISTS_USE_FORCE_TO_REPLACE'
}

$stage = Join-Path $resolvedOutput ('package-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $stage | Out-Null
try {
    foreach ($source in $sourcePaths) {
        if (-not (Test-Path -LiteralPath $source -PathType Leaf)) { throw 'RECOVERY_PACKAGE_SOURCE_MISSING' }
        Copy-Item -LiteralPath $source -Destination $stage
    }
    $files = @()
    foreach ($name in @('Invoke-NightOwlRecoveryBootstrap.ps1', 'Recover-NightOwlAgent.ps1')) {
        $path = Join-Path $stage $name
        $signature = Set-AuthenticodeSignature -FilePath $path -Certificate $cert -HashAlgorithm SHA256
        if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Thumbprint -ine $CertificateThumbprint) {
            throw 'RECOVERY_PACKAGE_SIGNATURE_FAILED'
        }
        $files += @{ name=$name; sha256=(Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant() }
    }
    $manifest = @{ schema=1; package='NightOwl-REC-04-GPO'; created_at_utc=(Get-Date).ToUniversalTime().ToString('o');
        signer_thumbprint=$cert.Thumbprint.ToUpperInvariant(); files=$files }
    $manifestPath = Join-Path $stage 'manifest.json'
    [IO.File]::WriteAllText($manifestPath, ($manifest | ConvertTo-Json -Depth 4), (New-Object Text.UTF8Encoding($false)))
    $zipPath = Join-Path $resolvedOutput 'NightOwl-REC-04-GPO.zip'
    if ((Test-Path -LiteralPath $zipPath) -and -not $Force) { throw 'RECOVERY_PACKAGE_EXISTS_USE_FORCE_TO_REPLACE' }
    if (Test-Path -LiteralPath $zipPath) { Remove-Item -LiteralPath $zipPath -Force }
    Compress-Archive -Path (Join-Path $stage '*') -DestinationPath $zipPath -CompressionLevel Optimal
    $manifestOutput = Join-Path $resolvedOutput 'NightOwl-REC-04-GPO.manifest.json'
    Copy-Item -LiteralPath $manifestPath -Destination $manifestOutput -Force
    [pscustomobject]@{
        status='SIGNED'; package=$zipPath; package_sha256=(Get-FileHash $zipPath -Algorithm SHA256).Hash.ToLowerInvariant();
        manifest=$manifestOutput; signer_thumbprint=$cert.Thumbprint.ToUpperInvariant(); files=$files
    } | ConvertTo-Json -Depth 5 -Compress
} finally {
    if (Test-Path -LiteralPath $stage) {
        $resolvedStage = [IO.Path]::GetFullPath($stage)
        $prefix = [IO.Path]::GetFullPath($resolvedOutput).TrimEnd('\') + '\'
        if (-not $resolvedStage.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
            throw 'RECOVERY_PACKAGE_CLEANUP_PATH_INVALID'
        }
        Remove-Item -LiteralPath $resolvedStage -Recurse -Force
    }
}
