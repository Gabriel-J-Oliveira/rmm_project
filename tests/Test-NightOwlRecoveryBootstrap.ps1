$ErrorActionPreference = 'Stop'

$repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$bootstrapPath = Join-Path $repoRoot 'scripts\Invoke-NightOwlRecoveryBootstrap.ps1'
$corePath = Join-Path $repoRoot 'scripts\Recover-NightOwlAgent.ps1'
$builderPath = Join-Path $repoRoot 'scripts\Build-NightOwlRecoveryGpoPackage.ps1'
$windowsPowerShell = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'
if (-not (Test-Path -LiteralPath $windowsPowerShell)) { throw 'REC04 test requires Windows PowerShell 5.1.' }

foreach ($path in @($bootstrapPath, $corePath, $builderPath)) {
    $tokens = $null
    $parseErrors = $null
    [void][Management.Automation.Language.Parser]::ParseFile($path, [ref]$tokens, [ref]$parseErrors)
    if (@($parseErrors).Count) { throw ('PowerShell parse failed: ' + (@($parseErrors | ForEach-Object Message) -join '; ')) }
}

$tempRoot = Join-Path ([IO.Path]::GetTempPath()) ('REC04-test-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $tempRoot | Out-Null
try {
    $stdout = Join-Path $tempRoot 'stdout.txt'
    $stderr = Join-Path $tempRoot 'stderr.txt'
    $process = Start-Process -FilePath $windowsPowerShell -ArgumentList @(
        '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', $bootstrapPath, '-Mode', 'Repair'
    ) -PassThru -Wait -NoNewWindow -RedirectStandardOutput $stdout -RedirectStandardError $stderr
    $resultText = Get-Content -LiteralPath $stdout -Raw
    try { $result = $resultText | ConvertFrom-Json -ErrorAction Stop }
    catch { throw 'REC04 bootstrap did not return structured JSON for a denied context.' }
    if ($process.ExitCode -eq 0 -or $result.code -ne 'SYSTEM_CONTEXT_REQUIRED') {
        throw 'REC04 bootstrap did not fail closed outside SYSTEM/GPO context.'
    }
    if ($resultText -match '(?i)password|token|secret|credential') { throw 'REC04 output contains sensitive-looking content.' }
    if ((Get-Content -LiteralPath $stderr -Raw) -match '(?i)password|token|secret|credential') {
        throw 'REC04 stderr contains sensitive-looking content.'
    }

    $guardCommand = "& '$($corePath.Replace("'", "''"))' -Mode Repair -LocalExecution -CorruptFilePath 'C:\ProgramData\NightOwl\State\agent.state.json' -ExpectedSha256 ('a' * 64) -ConfirmedExceptionSite StateService.Load"
    $guardEncoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($guardCommand))
    $guardOut = Join-Path $tempRoot 'guard.txt'
    $guardProcess = Start-Process -FilePath $windowsPowerShell -ArgumentList @(
        '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', $guardEncoded
    ) -PassThru -Wait -NoNewWindow -RedirectStandardOutput $guardOut -RedirectStandardError (Join-Path $tempRoot 'guard.err')
    $guardResult = Get-Content -LiteralPath $guardOut -Raw | ConvertFrom-Json
    if ($guardProcess.ExitCode -eq 0 -or $guardResult.code -ne 'AUDITED_JOB_CANCELLATION_REFERENCE_REQUIRED') {
        throw 'REC01 panel repair guard no longer requires an audit reference without GPO authorization.'
    }

    $packageRelative = 'artifacts\rec04-test-' + [guid]::NewGuid().ToString('N')
    $packageOut = Join-Path $repoRoot $packageRelative
    $builderOut = Join-Path $tempRoot 'builder.txt'
    $builderProcess = Start-Process -FilePath $windowsPowerShell -ArgumentList @(
        '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', $builderPath,
        '-CertificateThumbprint', ('0' * 40), '-OutputDirectory', $packageRelative
    ) -PassThru -Wait -NoNewWindow -RedirectStandardOutput $builderOut -RedirectStandardError (Join-Path $tempRoot 'builder.err')
    if ($builderProcess.ExitCode -eq 0 -or (Test-Path -LiteralPath $packageOut)) {
        throw 'REC04 package builder did not fail closed for an unavailable signing certificate.'
    }
    Write-Output 'PASS_REC04_PS51_PARSE=YES PASS_REC04_NON_SYSTEM_DENIED=YES PASS_REC01_GPO_AUTH_REQUIRED=YES PASS_REC04_SIGNER_REQUIRED=YES'
}
finally {
    $tempPrefix = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\') + '\'
    $resolvedTemp = [IO.Path]::GetFullPath($tempRoot)
    if (-not $resolvedTemp.StartsWith($tempPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'REC04 test cleanup refused an unexpected path.'
    }
    if (Test-Path -LiteralPath $resolvedTemp) { Remove-Item -LiteralPath $resolvedTemp -Recurse -Force }
}
