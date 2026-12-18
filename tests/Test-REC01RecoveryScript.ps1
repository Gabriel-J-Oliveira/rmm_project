$ErrorActionPreference = 'Stop'

$scriptPath = Join-Path $PSScriptRoot '../scripts/Recover-NightOwlAgent.ps1'
$scriptPath = [IO.Path]::GetFullPath($scriptPath)
$tokens = $null
$parseErrors = $null
[void][Management.Automation.Language.Parser]::ParseFile($scriptPath, [ref]$tokens, [ref]$parseErrors)
if (@($parseErrors).Count) {
    throw ('REC01 PowerShell parse failed: ' + (@($parseErrors | ForEach-Object Message) -join '; '))
}

$windowsPowerShell = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'
if (-not (Test-Path -LiteralPath $windowsPowerShell)) {
    throw 'REC01 guard test requires Windows PowerShell 5.1.'
}

$tempRoot = Join-Path ([IO.Path]::GetTempPath()) ('REC01-test-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $tempRoot | Out-Null
try {
    $stdout = Join-Path $tempRoot 'stdout.txt'
    $stderr = Join-Path $tempRoot 'stderr.txt'
    $quotedScript = $scriptPath.Replace("'", "''")
    $command = "& '$quotedScript' -Mode Repair -CorruptFilePath 'C:\ProgramData\NightOwl\State\agent.state.json' -ExpectedSha256 ('a' * 64) -ConfirmedExceptionSite StateService.Load"
    $encodedCommand = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($command))
    $process = Start-Process -FilePath $windowsPowerShell -ArgumentList @(
        '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', $encodedCommand
    ) -PassThru -Wait -NoNewWindow -RedirectStandardOutput $stdout -RedirectStandardError $stderr
    $resultText = Get-Content -LiteralPath $stdout -Raw
    if ($process.ExitCode -eq 0) { throw 'REC01 repair guard did not return a failing exit code.' }
    try { $result = $resultText | ConvertFrom-Json -ErrorAction Stop }
    catch { throw 'REC01 repair guard did not emit a JSON result.' }
    if ($result.status -ne 'BLOCKED' -or $result.code -ne 'AUDITED_JOB_CANCELLATION_REFERENCE_REQUIRED') {
        throw 'REC01 repair guard did not fail closed before remote execution.'
    }
    if ((Get-Content -LiteralPath $stderr -Raw) -match '(?i)password|token|credential') {
        throw 'REC01 guard emitted sensitive-looking stderr.'
    }
    Write-Output 'PASS_REC01_PS51_PARSE=YES PASS_REC01_AUDIT_GUARD=YES REMOTE_CALL=NOT_STARTED'
}
finally {
    $tempPrefix = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\') + '\'
    $resolvedTemp = [IO.Path]::GetFullPath($tempRoot)
    if (-not $resolvedTemp.StartsWith($tempPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'REC01 test cleanup refused an unexpected path.'
    }
    if (Test-Path -LiteralPath $resolvedTemp) { Remove-Item -LiteralPath $resolvedTemp -Recurse -Force }
}
