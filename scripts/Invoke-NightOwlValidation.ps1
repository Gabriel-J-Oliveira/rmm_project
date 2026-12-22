param(
    [ValidateSet("quick", "full")]
    [string]$Mode = "quick",
    [string[]]$TestLabel = @()
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $repoRoot
try {
    $python = if (Test-Path "venv/Scripts/python.exe") { "venv/Scripts/python.exe" } elseif (Test-Path ".venv/Scripts/python.exe") { ".venv/Scripts/python.exe" } else { "python" }
    $settings = "config.settings_test"

    function Invoke-Django {
        param([string[]]$Arguments)
        & $python @Arguments
        if ($LASTEXITCODE -ne 0) { throw "Django command failed with exit code $LASTEXITCODE" }
    }

    Invoke-Django @("manage.py", "check", "--settings=$settings")
    Invoke-Django @("manage.py", "makemigrations", "--check", "--dry-run", "--settings=$settings")

    if ($TestLabel.Count -gt 0) {
        Invoke-Django (@("manage.py", "test", "--settings=$settings", "--noinput") + $TestLabel)
    } elseif ($Mode -eq "full") {
        Invoke-Django @("manage.py", "test", "--settings=$settings", "--noinput")
    }

    if ($Mode -eq "quick") { return }

    Invoke-Django @("manage.py", "migrate", "--plan", "--settings=$settings")
    foreach ($project in @(
        "NightOwl.Agent.Shared.Tests/NightOwl.Agent.Shared.Tests.csproj",
        "NightOwl.Agent.Updater.Tests/NightOwl.Agent.Updater.Tests.csproj",
        "NightOwl.Agent.Uninstaller.Tests/NightOwl.Agent.Uninstaller.Tests.csproj",
        "NightOwl.Agent.Windows.Tests/NightOwl.Agent.Windows.Tests.csproj"
    )) {
        & dotnet test $project --configuration Release
        if ($LASTEXITCODE -ne 0) { throw "dotnet test failed for $project with exit code $LASTEXITCODE" }
    }
} finally {
    Pop-Location
}