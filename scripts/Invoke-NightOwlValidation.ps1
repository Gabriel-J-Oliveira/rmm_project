param(
    [ValidateSet("quick", "full")]
    [string]$Mode = "quick"
)

$ErrorActionPreference = "Stop"
$python = if (Test-Path ".\\venv\\Scripts\\python.exe") { ".\\venv\\Scripts\\python.exe" } elseif (Test-Path ".\\.venv\\Scripts\\python.exe") { ".\\.venv\\Scripts\\python.exe" } else { "python" }

function Invoke-Check {
    param([string[]]$Arguments)
    & $python @Arguments
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

Invoke-Check @("manage.py", "check", "--settings=config.settings_test")
Invoke-Check @("manage.py", "makemigrations", "--check", "--dry-run", "--settings=config.settings_test")

if ($Mode -eq "quick") {
    Write-Host "Quick validation passed. Add the focused test module or modules relevant to your changes when invoking manage.py test."
    exit 0
}

Invoke-Check @("manage.py", "migrate", "--plan", "--settings=config.settings_test")
Invoke-Check @("manage.py", "test", "--settings=config.settings_test", "--noinput")

if (Get-Command dotnet -ErrorAction SilentlyContinue) {
    foreach ($project in @(
        "NightOwl.Agent.Shared.Tests/NightOwl.Agent.Shared.Tests.csproj",
        "NightOwl.Agent.Updater.Tests/NightOwl.Agent.Updater.Tests.csproj",
        "NightOwl.Agent.Uninstaller.Tests/NightOwl.Agent.Uninstaller.Tests.csproj",
        "NightOwl.Agent.Windows.Tests/NightOwl.Agent.Windows.Tests.csproj"
    )) {
        & dotnet test $project --configuration Release --no-restore
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
} else {
    Write-Warning "dotnet is unavailable. The .NET suites remain available in Windows CI."
    exit 2
}