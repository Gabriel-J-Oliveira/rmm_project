param([switch]$BrowserOnly)
$ErrorActionPreference = 'Stop'

# GitHub's hosted runner is elevated. The real assisted ConPTY contract requires
# an explicitly authenticated interactive standard user, not a reduced test token.
$user = 'nw-e2e-' + [guid]::NewGuid().ToString('N').Substring(0, 10)
$plainPassword = 'Nw!' + [guid]::NewGuid().ToString('N') + '9a'
$password = ConvertTo-SecureString $plainPassword -AsPlainText -Force
$credential = [pscredential]::new(".\$user", $password)
$adminUser = 'nwae2e-' + [guid]::NewGuid().ToString('N').Substring(0, 12)
$plainAdminPassword = 'Nw!' + [guid]::NewGuid().ToString('N') + 'aA7'
$adminPassword = ConvertTo-SecureString $plainAdminPassword -AsPlainText -Force
$workspace = [IO.Path]::GetFullPath($env:GITHUB_WORKSPACE).TrimEnd('\')
$work = [IO.Path]::GetFullPath((Join-Path $workspace '.windows-e2e'))
if ([IO.Path]::GetDirectoryName($work) -ine $workspace) { throw 'Invalid test workspace path' }
$created = $false
$adminCreated = $false
$profileRoot = $null
$systemRoot = $null
$env:NIGHTOWL_E2E_ARTIFACT_DIR = Join-Path $work 'terminal-admin-artifacts'
try {
    $account = New-LocalUser -Name $user -Password $password -AccountNeverExpires
    $created = $true
    Write-Output "::add-mask::$plainPassword"
    $env:NIGHTOWL_TEST_STANDARD_USER = $user
    $env:NIGHTOWL_TEST_STANDARD_PASSWORD = $plainPassword
    if (-not $BrowserOnly) {
        $adminAccount = New-LocalUser -Name $adminUser -Password $adminPassword -PasswordNeverExpires -AccountNeverExpires
        Add-LocalGroupMember -SID 'S-1-5-32-544' -Member $adminAccount
        $adminCreated = $true
        Write-Output "::add-mask::$plainAdminPassword"
        $env:NIGHTOWL_TEST_ADMIN_USER = $adminUser
        $env:NIGHTOWL_TEST_ADMIN_PASSWORD = $plainAdminPassword
        $env:NIGHTOWL_TEST_ADMIN_SID = $adminAccount.SID.Value
    }
    New-Item -ItemType Directory -Path $work -Force | Out-Null
    $acl = Get-Acl $env:GITHUB_WORKSPACE
    $rule = [System.Security.AccessControl.FileSystemAccessRule]::new(
        "$env:COMPUTERNAME\$user", 'Modify', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
    $acl.AddAccessRule($rule)
    Set-Acl $env:GITHUB_WORKSPACE $acl
    $env:DOTNET_CLI_HOME = $work
    $python = (Get-Command python -CommandType Application | Select-Object -First 1).Source
    $out = Join-Path $work 'stdout.txt'
    $err = Join-Path $work 'stderr.txt'
    $dotnet = (Get-Command dotnet -CommandType Application | Select-Object -First 1).Source
    # Materialize this uniquely-created account's real Windows profile first.
    $facts = Start-Process -FilePath $dotnet -ArgumentList @('NightOwl.Agent.Windows.Tests/bin/Release/net8.0-windows/NightOwl.Agent.Windows.Tests.dll', '--ci-terminal-facts') `
        -Credential $credential -LoadUserProfile -WorkingDirectory $env:GITHUB_WORKSPACE -RedirectStandardOutput $out -RedirectStandardError $err -Wait -PassThru
    Get-Content $out
    if ($facts.ExitCode -ne 0) { throw "Windows identity probe failed with exit code $($facts.ExitCode)" }
    $record = Get-CimInstance Win32_UserProfile -Filter "SID='$($account.SID.Value)'" -ErrorAction Stop
    if ($null -eq $record -or -not $record.LocalPath) { throw 'Temporary Windows profile unavailable' }
    $candidate = [IO.Path]::GetFullPath($record.LocalPath).TrimEnd('\')
    $profileBase = [Environment]::ExpandEnvironmentVariables((Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList').ProfilesDirectory)
    $profileBase = [IO.Path]::GetFullPath($profileBase).TrimEnd('\')
    if ([IO.Path]::GetDirectoryName($candidate) -ine $profileBase -or
        -not [IO.Path]::GetFileName($candidate).StartsWith($user, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Temporary Windows profile path rejected'
    }
    $profileItem = Get-Item -LiteralPath $candidate -Force
    if (($profileItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw 'Temporary Windows profile is a reparse point' }
    $profileRoot = $candidate
    # Credentialed children otherwise inherit runneradmin's environment. Keep
    # every profile variable consistent with the loaded temporary user's token.
    $env:USERPROFILE = $profileRoot
    $env:APPDATA = Join-Path $profileRoot 'AppData\Roaming'
    $env:LOCALAPPDATA = Join-Path $profileRoot 'AppData\Local'
    $env:TEMP = Join-Path $env:LOCALAPPDATA 'Temp'
    $env:TMP = $env:TEMP
    New-Item -ItemType Directory -Path $env:APPDATA, $env:LOCALAPPDATA, $env:TEMP -Force | Out-Null
    if ($BrowserOnly) {
        $env:NIGHTOWL_TEST_BROWSER_E2E = '1'
        # Keep browser visual contracts in this isolated comparison job. The
        # real ConPTY/terminal browser contract runs in the dedicated full
        # Windows E2E job, so this job does not execute it a second time.
        $softwareCenterWork = Join-Path $work 'software-center-artifacts'
        $env:NIGHTOWL_E2E_ARTIFACT_DIR = $softwareCenterWork
        $softwareCenterArguments = @('manage.py', 'test',
            'dashboard.test_software_center.SoftwareCenterVisualTests.test_software_center_real_data_drawer_responsive_layout_and_screenshots',
            '--testrunner', 'agents.ci_runner.WindowsBrowserE2ERunner', '--noinput', '--verbosity', '2')
        $softwareCenterProcess = Start-Process -FilePath $python -ArgumentList $softwareCenterArguments -Credential $credential -LoadUserProfile `
            -WorkingDirectory $env:GITHUB_WORKSPACE -RedirectStandardOutput $out -RedirectStandardError $err -Wait -PassThru
        Get-Content $out
        Get-Content $err
        if ($softwareCenterProcess.ExitCode -ne 0) { throw "Software center browser E2E failed with exit code $($softwareCenterProcess.ExitCode)" }
        $softwareCenterImages = Join-Path $softwareCenterWork 'nightowl-software-center'
        $softwareCenterTarget = Join-Path $env:RUNNER_TEMP 'nightowl-software-center'
        New-Item -ItemType Directory -Path $softwareCenterTarget -Force | Out-Null
        $screenshots = @(Get-ChildItem -LiteralPath $softwareCenterImages -Filter '*.png' -File -ErrorAction Stop)
        if ($screenshots.Count -ne 14) { throw 'Software Center browser E2E did not produce all fourteen desktop/mobile screenshots' }
        Copy-Item -LiteralPath $screenshots.FullName -Destination $softwareCenterTarget -Force

        # Keep printer operation UI coverage independent of the later ConPTY
        # smoke. This fixture intercepts the API and proves no AgentJob is sent.
        $printerOperationsWork = Join-Path $work 'printer-operations-artifacts'
        $env:NIGHTOWL_E2E_ARTIFACT_DIR = $printerOperationsWork
        $printerOperationsArguments = @('manage.py', 'test',
            'agents.test_printer_operations.PrinterOperationBrowserTests.test_endpoint_printer_operation_confirmation_and_mobile_layout',
            '--testrunner', 'agents.ci_runner.WindowsBrowserE2ERunner', '--noinput', '--verbosity', '2')
        $printerOperationsProcess = Start-Process -FilePath $python -ArgumentList $printerOperationsArguments -Credential $credential -LoadUserProfile `
            -WorkingDirectory $env:GITHUB_WORKSPACE -RedirectStandardOutput $out -RedirectStandardError $err -Wait -PassThru
        Get-Content $out
        Get-Content $err
        if ($printerOperationsProcess.ExitCode -ne 0) { throw "Printer operations browser E2E failed with exit code $($printerOperationsProcess.ExitCode)" }
        $printerOperationsImages = Join-Path $printerOperationsWork 'nightowl-printer-operations'
        $printerOperationsTarget = Join-Path $env:RUNNER_TEMP 'nightowl-printer-operations'
        New-Item -ItemType Directory -Path $printerOperationsTarget -Force | Out-Null
        $printerOperationsImagesFound = @(Get-ChildItem -LiteralPath $printerOperationsImages -Filter '*.png' -File -ErrorAction Stop)
        if ($printerOperationsImagesFound.Count -ne 2) { throw 'Printer operations browser E2E did not produce both desktop/mobile screenshots' }
        Copy-Item -LiteralPath $printerOperationsImagesFound.FullName -Destination $printerOperationsTarget -Force

        # The installed-software endpoint UI uses synthetic inventory and must
        # not create an AgentJob while the Codex1 operation contract is pending.
        $installedSoftwareWork = Join-Path $work 'installed-software-artifacts'
        $env:NIGHTOWL_E2E_ARTIFACT_DIR = $installedSoftwareWork
        $installedSoftwareArguments = @('manage.py', 'test',
            'dashboard.test_endpoint_installed_software.EndpointInstalledSoftwareBrowserTests.test_inventory_search_details_and_mobile_layout_without_dispatch',
            '--testrunner', 'agents.ci_runner.WindowsBrowserE2ERunner', '--noinput', '--verbosity', '2')
        $installedSoftwareProcess = Start-Process -FilePath $python -ArgumentList $installedSoftwareArguments -Credential $credential -LoadUserProfile `
            -WorkingDirectory $env:GITHUB_WORKSPACE -RedirectStandardOutput $out -RedirectStandardError $err -Wait -PassThru
        Get-Content $out
        Get-Content $err
        if ($installedSoftwareProcess.ExitCode -ne 0) { throw "Installed software browser E2E failed with exit code $($installedSoftwareProcess.ExitCode)" }
        $installedSoftwareImages = Join-Path $installedSoftwareWork 'endpoint-installed-software'
        $installedSoftwareTarget = Join-Path $env:RUNNER_TEMP 'nightowl-endpoint-installed-software'
        New-Item -ItemType Directory -Path $installedSoftwareTarget -Force | Out-Null
        $installedSoftwareImagesFound = @(Get-ChildItem -LiteralPath $installedSoftwareImages -Filter '*.png' -File -ErrorAction Stop)
        if ($installedSoftwareImagesFound.Count -ne 3) { throw 'Installed software browser E2E did not produce all desktop/mobile screenshots' }
        Copy-Item -LiteralPath $installedSoftwareImagesFound.FullName -Destination $installedSoftwareTarget -Force

        $e2eExitCode = 0
    } else {
        $arguments = @('manage.py', 'test', 'agents', '--tag', 'windows_e2e', '--testrunner',
            'agents.ci_runner.WindowsE2ERunner', '--noinput', '--verbosity', '2')
    }
    if (-not $BrowserOnly) {
        $process = Start-Process -FilePath $python -ArgumentList $arguments -Credential $credential -LoadUserProfile `
            -WorkingDirectory $env:GITHUB_WORKSPACE -RedirectStandardOutput $out -RedirectStandardError $err -Wait -PassThru
        Get-Content $out
        Get-Content $err
        $e2eExitCode = $process.ExitCode
    }
    if (-not $BrowserOnly -and $e2eExitCode -eq 0) {
        # Administrative CreateProcessAsUser must be exercised from the same
        # LocalSystem context as the installed agent, against this loopback relay.
        $systemTaskName = 'NightOwl-AdminTerminal-E2E-' + [guid]::NewGuid().ToString('N')
        $systemRoot = [IO.Path]::GetFullPath((Join-Path $env:RUNNER_TEMP $systemTaskName))
        if ([IO.Path]::GetDirectoryName($systemRoot) -ine [IO.Path]::GetFullPath($env:RUNNER_TEMP).TrimEnd('\')) { throw 'Invalid SYSTEM E2E workspace' }
        New-Item -ItemType Directory -Path $systemRoot | Out-Null
        $runnerSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        & icacls.exe $systemRoot /inheritance:r /grant:r "*$($runnerSid):(OI)(CI)(F)" '*S-1-5-18:(OI)(CI)(F)' | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Could not protect temporary SYSTEM E2E workspace' }
        $settingsPath = Join-Path $systemRoot 'settings.json'
        $wrapperPath = Join-Path $systemRoot 'run.ps1'
        $systemLog = Join-Path $systemRoot 'test.log'
        $systemResult = Join-Path $systemRoot 'result.txt'
        $settings = @{
            python = $python
            dotnet = $dotnet
            workspace = $env:GITHUB_WORKSPACE
            log = $systemLog
            result = $systemResult
            admin_user = $adminUser
            admin_password = $plainAdminPassword
            admin_sid = $adminAccount.SID.Value
            standard_user = $user
            standard_password = $plainPassword
        } | ConvertTo-Json -Compress
        [IO.File]::WriteAllText($settingsPath, $settings)
        & icacls.exe $settingsPath /inheritance:r /grant:r "*$($runnerSid):(F)" '*S-1-5-18:(F)' | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Could not protect temporary SYSTEM E2E settings' }
        $wrapper = @'
$ErrorActionPreference = 'Stop'
$settings = Get-Content -LiteralPath '__SETTINGS_PATH__' -Raw | ConvertFrom-Json
$env:DJANGO_SETTINGS_MODULE = 'config.settings_test_browser'
$env:DJANGO_DEBUG = 'True'
$env:DJANGO_SECRET_KEY = 'synthetic-enrollment-ci-key-not-production'
$env:NIGHTOWL_TEST_ADMIN_USER = $settings.admin_user
$env:NIGHTOWL_TEST_ADMIN_PASSWORD = $settings.admin_password
$env:NIGHTOWL_TEST_ADMIN_SID = $settings.admin_sid
$env:NIGHTOWL_TEST_STANDARD_USER = $settings.standard_user
$env:NIGHTOWL_TEST_STANDARD_PASSWORD = $settings.standard_password
$env:NIGHTOWL_TEST_DOTNET = $settings.dotnet
try {
    Set-Location -LiteralPath $settings.workspace
    [IO.File]::WriteAllText($settings.log, 'SYSTEM_WRAPPER_STARTED')
    $stdoutPath = $settings.log + '.stdout'
    $stderrPath = $settings.log + '.stderr'
    $process = Start-Process -FilePath $settings.python -ArgumentList @(
        'manage.py', 'test', 'agents.test_terminal_admin_auth.AdminAuthIntegrationTests.test_real_agent_admin_auth_handshake_and_conpty',
        '--noinput', '--verbosity', '2') -WorkingDirectory $settings.workspace -RedirectStandardOutput $stdoutPath `
        -RedirectStandardError $stderrPath -Wait -PassThru
    $exitCode = $process.ExitCode
    $output = if (Test-Path -LiteralPath $stdoutPath) { [IO.File]::ReadAllText($stdoutPath) } else { '' }
    $errorOutput = if (Test-Path -LiteralPath $stderrPath) { [IO.File]::ReadAllText($stderrPath) } else { '' }
    [IO.File]::WriteAllText($settings.log, "$output`r`n$errorOutput`r`nSYSTEM_DJANGO_EXIT=$exitCode")
    [IO.File]::WriteAllText($settings.result, [string]$exitCode)
    exit $exitCode
} catch {
    $failure = "SYSTEM_WRAPPER_FAILURE:$($_.Exception.GetType().Name):0x{0:X8}" -f $_.Exception.HResult
    try { [IO.File]::AppendAllText($settings.log, "`r`n$failure") } catch { }
    try { [IO.File]::WriteAllText($settings.result, $failure) } catch { }
    exit 1
}
'@
        $wrapper = $wrapper.Replace('__SETTINGS_PATH__', $settingsPath.Replace("'", "''"))
        [IO.File]::WriteAllText($wrapperPath, $wrapper)
        & icacls.exe $wrapperPath /inheritance:r /grant:r "*$($runnerSid):(F)" '*S-1-5-18:(F)' | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Could not protect temporary SYSTEM E2E runner' }
        $powershell = (Get-Command powershell.exe -CommandType Application | Select-Object -First 1).Source
        $action = New-ScheduledTaskAction -Execute $powershell -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$wrapperPath`"" -WorkingDirectory $env:GITHUB_WORKSPACE
        $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
        try {
            Register-ScheduledTask -TaskName $systemTaskName -Action $action -Principal $principal -Force | Out-Null
            Start-ScheduledTask -TaskName $systemTaskName
            $deadline = (Get-Date).AddMinutes(5)
            do {
                Start-Sleep -Seconds 1
                $systemState = (Get-ScheduledTask -TaskName $systemTaskName).State
                if ((Get-Date) -gt $deadline) { Stop-ScheduledTask -TaskName $systemTaskName -ErrorAction SilentlyContinue; throw 'SYSTEM admin terminal E2E timed out' }
            } while ($systemState -eq 'Running')
            $systemInfo = Get-ScheduledTaskInfo -TaskName $systemTaskName
            if ($systemInfo.LastTaskResult -ne 0 -or -not (Test-Path -LiteralPath $systemResult) -or
                (Get-Content -LiteralPath $systemResult -Raw).Trim() -ne '0') {
                $systemResultValue = if (Test-Path -LiteralPath $systemResult) { (Get-Content -LiteralPath $systemResult -Raw).Trim() } else { 'NO_RESULT' }
                Write-Output "SYSTEM admin E2E result: $systemResultValue"
                if (Test-Path -LiteralPath $systemLog) { Get-Content -LiteralPath $systemLog }
                throw "SYSTEM admin terminal E2E failed (task result $($systemInfo.LastTaskResult); $systemResultValue)"
            }
            Get-Content -LiteralPath $systemLog
        } finally {
            try {
                if ((Get-ScheduledTask -TaskName $systemTaskName -ErrorAction Stop).State -eq 'Running') {
                    Stop-ScheduledTask -TaskName $systemTaskName -ErrorAction SilentlyContinue
                }
            } catch { }
            Unregister-ScheduledTask -TaskName $systemTaskName -Confirm:$false -ErrorAction SilentlyContinue
            $resolvedTemp = [IO.Path]::GetFullPath($env:RUNNER_TEMP).TrimEnd('\')
            if ([IO.Path]::GetDirectoryName($systemRoot) -ine $resolvedTemp -or
                (((Get-Item -LiteralPath $systemRoot -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)) { throw 'SYSTEM E2E cleanup target changed' }
            Remove-Item -LiteralPath $systemRoot -Recurse -Force -ErrorAction Continue
            $systemRoot = $null
        }
    }
    if ($BrowserOnly -and $e2eExitCode -eq 0) {
        $env:NIGHTOWL_E2E_ARTIFACT_DIR = Join-Path $work 'noc-artifacts'
        $nocArguments = @('manage.py', 'test', 'dashboard.test_noc_operations.NocVisualTests',
            '--testrunner', 'agents.ci_runner.WindowsBrowserE2ERunner', '--noinput', '--verbosity', '2')
        $nocProcess = Start-Process -FilePath $python -ArgumentList $nocArguments -Credential $credential -LoadUserProfile `
            -WorkingDirectory $env:GITHUB_WORKSPACE -RedirectStandardOutput $out -RedirectStandardError $err -Wait -PassThru
        Get-Content $out
        Get-Content $err
        if ($nocProcess.ExitCode -ne 0) { throw 'NOC visual browser test failed' }
        $nocImages = Join-Path $env:NIGHTOWL_E2E_ARTIFACT_DIR 'nightowl-noc'
        $nocTarget = Join-Path $env:RUNNER_TEMP 'nightowl-noc'
        New-Item -ItemType Directory -Path $nocTarget -Force | Out-Null
        $nocScreenshots = @(Get-ChildItem -LiteralPath $nocImages -Filter '*.png' -File -ErrorAction Stop)
        if ($nocScreenshots.Count -ne 2) { throw 'NOC desktop and mobile screenshots are required' }
        Copy-Item -LiteralPath $nocScreenshots.FullName -Destination $nocTarget -Force

        # Exercise the central execution-policy UI in its own isolated Django
        # test database and synthetic endpoint records, using the same pinned
        # Chrome and standard Windows test identity as the terminal smoke.
        $automationArguments = @('manage.py', 'test',
            'agents.test_automation.AutomationBrowserTests.test_real_ui_and_persisted_automations',
            '--testrunner', 'agents.ci_runner.WindowsBrowserE2ERunner', '--noinput', '--verbosity', '2')
        $automationProcess = Start-Process -FilePath $python -ArgumentList $automationArguments -Credential $credential -LoadUserProfile `
            -WorkingDirectory $env:GITHUB_WORKSPACE -RedirectStandardOutput $out -RedirectStandardError $err -Wait -PassThru
        Get-Content $out
        Get-Content $err
        if ($automationProcess.ExitCode -ne 0) { throw "Execution policies browser E2E failed with exit code $($automationProcess.ExitCode)" }

        $env:NIGHTOWL_E2E_ARTIFACT_DIR = Join-Path $work 'terminal-admin-artifacts'
        $terminalAdminArguments = @('manage.py', 'test',
            'agents.test_terminal_admin_auth.AdminAuthVisualBrowserTests.test_admin_terminal_responsive_visual',
            '--testrunner', 'agents.ci_runner.WindowsBrowserE2ERunner', '--noinput', '--verbosity', '2')
        $terminalAdminProcess = Start-Process -FilePath $python -ArgumentList $terminalAdminArguments -Credential $credential -LoadUserProfile `
            -WorkingDirectory $env:GITHUB_WORKSPACE -RedirectStandardOutput $out -RedirectStandardError $err -Wait -PassThru
        Get-Content $out
        Get-Content $err
        if ($terminalAdminProcess.ExitCode -ne 0) { throw "Terminal admin visual browser test failed with exit code $($terminalAdminProcess.ExitCode)" }
        $terminalAdminImages = Join-Path $env:NIGHTOWL_E2E_ARTIFACT_DIR 'nightowl-terminal-admin'
        $terminalAdminTarget = Join-Path $env:RUNNER_TEMP 'nightowl-terminal-admin'
        New-Item -ItemType Directory -Path $terminalAdminTarget -Force | Out-Null
        $images = @(Get-ChildItem -LiteralPath $terminalAdminImages -Filter '*.png' -File -ErrorAction Stop)
        $requiredTerminalImages = @(
            'terminal-admin-credentials-desktop.png', 'terminal-admin-credentials-mobile.png',
            'terminal-admin-workspace-desktop.png', 'terminal-admin-workspace-mobile.png'
        )
        $actualTerminalImages = @($images | ForEach-Object Name | Sort-Object)
        if ($images.Count -ne $requiredTerminalImages.Count -or
            (Compare-Object ($requiredTerminalImages | Sort-Object) $actualTerminalImages)) {
            throw 'Terminal admin browser test did not produce all four credential/workspace viewport screenshots'
        }
        Copy-Item -LiteralPath $images.FullName -Destination $terminalAdminTarget -Force
        $env:NIGHTOWL_E2E_ARTIFACT_DIR = Join-Path $work 'service-manager-artifacts'

        # Endpoint policy actions run in a separate synthetic database and must
        # prove the browser submits a single-endpoint invocation, not a fleet run.
        $endpointPolicyArguments = @('manage.py', 'test',
            'agents.test_automation.AutomationBrowserTests.test_endpoint_policy_run_is_scoped_and_confirmed_in_real_ui',
            '--testrunner', 'agents.ci_runner.WindowsBrowserE2ERunner', '--noinput', '--verbosity', '2')
        $endpointPolicyProcess = Start-Process -FilePath $python -ArgumentList $endpointPolicyArguments -Credential $credential -LoadUserProfile `
            -WorkingDirectory $env:GITHUB_WORKSPACE -RedirectStandardOutput $out -RedirectStandardError $err -Wait -PassThru
        Get-Content $out
        Get-Content $err
        if ($endpointPolicyProcess.ExitCode -ne 0) { throw "Endpoint policy browser E2E failed with exit code $($endpointPolicyProcess.ExitCode)" }

        # The service manager browser test uses only synthetic endpoint data and
        # intercepts its read-only job API; it never creates a backend job.
        $artifactWork = Join-Path $work 'service-manager-artifacts'
        $env:NIGHTOWL_E2E_ARTIFACT_DIR = $artifactWork
        $serviceManagerArguments = @('manage.py', 'test',
            'agents.test_service_manager.ServiceManagerBrowserTests.test_real_endpoint_service_manager_ui',
            '--testrunner', 'agents.ci_runner.WindowsBrowserE2ERunner', '--noinput', '--verbosity', '2')
        $serviceManagerProcess = Start-Process -FilePath $python -ArgumentList $serviceManagerArguments -Credential $credential -LoadUserProfile `
            -WorkingDirectory $env:GITHUB_WORKSPACE -RedirectStandardOutput $out -RedirectStandardError $err -Wait -PassThru
        Get-Content $out
        Get-Content $err
        $artifactUpload = Join-Path $env:RUNNER_TEMP 'nightowl-service-manager'
        $serviceManagerImages = Join-Path $artifactWork 'nightowl-service-manager'
        New-Item -ItemType Directory -Path $artifactUpload -Force | Out-Null
        if ($serviceManagerProcess.ExitCode -eq 0) {
            $images = @(Get-ChildItem -LiteralPath $serviceManagerImages -Filter '*.png' -File -ErrorAction Stop)
            if ($images.Count -ne 2) { throw 'Service manager browser E2E did not produce both expected screenshots' }
            Copy-Item -LiteralPath $images.FullName -Destination $artifactUpload -Force
        }
        Remove-Item Env:NIGHTOWL_E2E_ARTIFACT_DIR -ErrorAction SilentlyContinue
        if ($serviceManagerProcess.ExitCode -ne 0) { throw "Service manager browser E2E failed with exit code $($serviceManagerProcess.ExitCode)" }

        # Printer inventory uses only a synthetic, read-only browser fixture.
        # Its refresh API is intercepted by the browser test and creates no AgentJob.
        $printerInventoryWork = Join-Path $work 'printer-inventory-artifacts'
        $env:NIGHTOWL_E2E_ARTIFACT_DIR = $printerInventoryWork
        $printerInventoryArguments = @('manage.py', 'test',
            'agents.test_printer_inventory.PrinterInventoryBrowserTests.test_endpoint_printer_inventory_responsive_real_ui',
            '--testrunner', 'agents.ci_runner.WindowsBrowserE2ERunner', '--noinput', '--verbosity', '2')
        $printerInventoryProcess = Start-Process -FilePath $python -ArgumentList $printerInventoryArguments -Credential $credential -LoadUserProfile `
            -WorkingDirectory $env:GITHUB_WORKSPACE -RedirectStandardOutput $out -RedirectStandardError $err -Wait -PassThru
        Get-Content $out
        Get-Content $err
        $printerInventoryImages = Join-Path $printerInventoryWork 'nightowl-printer-inventory'
        $printerInventoryTarget = Join-Path $env:RUNNER_TEMP 'nightowl-printer-inventory'
        New-Item -ItemType Directory -Path $printerInventoryTarget -Force | Out-Null
        if ($printerInventoryProcess.ExitCode -eq 0) {
            $images = @(Get-ChildItem -LiteralPath $printerInventoryImages -Filter '*.png' -File -ErrorAction Stop)
            if ($images.Count -ne 2) { throw 'Printer inventory browser E2E did not produce both expected viewport screenshots' }
            Copy-Item -LiteralPath $images.FullName -Destination $printerInventoryTarget -Force
        }
        Remove-Item Env:NIGHTOWL_E2E_ARTIFACT_DIR -ErrorAction SilentlyContinue
        if ($printerInventoryProcess.ExitCode -ne 0) { throw "Printer inventory browser E2E failed with exit code $($printerInventoryProcess.ExitCode)" }

        # Asset records are exercised against a real Django live server and
        # isolated synthetic database; no real endpoint or agent is contacted.
        $assetRecordsArguments = @('manage.py', 'test',
            'agents.test_asset_registry_browser.AssetRegistryBrowserTests.test_endpoint_records_create_and_manual_history_in_real_browser',
            '--testrunner', 'agents.ci_runner.WindowsBrowserE2ERunner', '--noinput', '--verbosity', '2')
        $assetRecordsProcess = Start-Process -FilePath $python -ArgumentList $assetRecordsArguments -Credential $credential -LoadUserProfile `
            -WorkingDirectory $env:GITHUB_WORKSPACE -RedirectStandardOutput $out -RedirectStandardError $err -Wait -PassThru
        Get-Content $out
        Get-Content $err
        if ($assetRecordsProcess.ExitCode -ne 0) { throw "Asset records browser E2E failed with exit code $($assetRecordsProcess.ExitCode)" }
    }

    # The independent probe runs AFTER the full E2E, even on failure: it cannot
    # warm Chrome before the smoke or turn an E2E failure into success.
    $node = (Get-Command node -CommandType Application | Select-Object -First 1).Source
    $probeArgs = @('tests/frontend/test_chrome_cdp_isolated.cjs')
    $negative = Start-Process -FilePath $node -ArgumentList ($probeArgs + '--missing-executable') -Credential $credential -LoadUserProfile `
        -WorkingDirectory $env:GITHUB_WORKSPACE -RedirectStandardOutput $out -RedirectStandardError $err -Wait -PassThru
    $negativeLines = @(Get-Content $out)
    $negativeLines
    $negativeData = @($negativeLines | Where-Object { $_ -like 'CHROME_CDP_ISOLATED=*' })
    $negativeValid = $false
    if ($negativeData.Count -eq 1) {
        $negativeResult = $negativeData[0].Substring('CHROME_CDP_ISOLATED='.Length) | ConvertFrom-Json
        $negativeValid = $negative.ExitCode -ne 0 -and $negativeResult.error -eq 'chrome_not_found' -and
            $negativeResult.process_exited -and $negativeResult.profile_removed -and $negativeResult.remaining_profile_processes -eq 0
    }
    $configuredChrome = $env:NIGHTOWL_TEST_CHROME
    try {
        Remove-Item Env:NIGHTOWL_TEST_CHROME -ErrorAction SilentlyContinue
        $unconfigured = Start-Process -FilePath $node -ArgumentList $probeArgs -Credential $credential -LoadUserProfile `
            -WorkingDirectory $env:GITHUB_WORKSPACE -RedirectStandardOutput $out -RedirectStandardError $err -Wait -PassThru
        $unconfiguredLines = @(Get-Content $out)
        $unconfiguredLines
        $unconfiguredData = @($unconfiguredLines | Where-Object { $_ -like 'CHROME_CDP_ISOLATED=*' })
        if ($unconfiguredData.Count -ne 1) { throw 'Missing configuration control did not return a result' }
        $unconfiguredResult = $unconfiguredData[0].Substring('CHROME_CDP_ISOLATED='.Length) | ConvertFrom-Json
        if ($unconfigured.ExitCode -eq 0 -or $unconfiguredResult.error -ne 'chrome_not_configured' -or
            -not $unconfiguredResult.process_exited -or -not $unconfiguredResult.profile_removed -or
            $unconfiguredResult.remaining_profile_processes -ne 0) { throw 'Missing Chrome configuration was not rejected cleanly' }
    } finally { $env:NIGHTOWL_TEST_CHROME = $configuredChrome }
    $probe = Start-Process -FilePath $node -ArgumentList $probeArgs -Credential $credential -LoadUserProfile `
        -WorkingDirectory $env:GITHUB_WORKSPACE -RedirectStandardOutput $out -RedirectStandardError $err -Wait -PassThru
    Get-Content $out
    Get-Content $err
    if (-not $negativeValid) { throw 'Chrome CDP negative control did not reject the missing executable cleanly' }
    if ($probe.ExitCode -ne 0) { throw "Isolated Chrome CDP probe failed with exit code $($probe.ExitCode)" }
    if ($e2eExitCode -ne 0) { throw "Windows E2E failed with exit code $e2eExitCode" }
}
finally {
    Remove-Item Env:NIGHTOWL_TEST_STANDARD_USER,Env:NIGHTOWL_TEST_STANDARD_PASSWORD,Env:NIGHTOWL_TEST_ADMIN_USER,Env:NIGHTOWL_TEST_ADMIN_PASSWORD,Env:NIGHTOWL_TEST_ADMIN_SID -ErrorAction SilentlyContinue
    if ($adminCreated) { Remove-LocalUser -Name $adminUser -ErrorAction Continue }
    if ($systemRoot -and (Test-Path -LiteralPath $systemRoot)) {
        $resolvedTemp = [IO.Path]::GetFullPath($env:RUNNER_TEMP).TrimEnd('\')
        if ([IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($systemRoot)) -ine $resolvedTemp -or
            (((Get-Item -LiteralPath $systemRoot -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)) { throw 'SYSTEM E2E cleanup target changed' }
        Remove-Item -LiteralPath $systemRoot -Recurse -Force -ErrorAction Continue
    }
    if ($created) {
        # Only processes owned by the uniquely created test identity are eligible.
        $testSid = $account.SID.Value
        $stopped = 0
        foreach ($candidate in @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)) {
            try {
                $owner = Invoke-CimMethod -InputObject $candidate -MethodName GetOwnerSid -ErrorAction Stop
                if ($owner.ReturnValue -eq 0 -and $owner.Sid -eq $testSid) {
                    Stop-Process -Id $candidate.ProcessId -Force -ErrorAction Stop
                    Wait-Process -Id $candidate.ProcessId -Timeout 5 -ErrorAction SilentlyContinue
                    $stopped++
                }
            } catch { }
        }
        Write-Output ("CI_TEST_IDENTITY_CLEANUP=" + (@{ stopped = $stopped } | ConvertTo-Json -Compress))
        if ($profileRoot) {
            $record = Get-CimInstance Win32_UserProfile -Filter "SID='$testSid'" -ErrorAction Stop
            if ($null -ne $record) {
                if ([IO.Path]::GetFullPath($record.LocalPath).TrimEnd('\') -ine $profileRoot) { throw 'Temporary profile changed before cleanup' }
                $record | Remove-CimInstance -ErrorAction Stop
            }
        }
    }
    if ($created) { Remove-LocalUser -Name $user -ErrorAction Continue }
    if (Test-Path -LiteralPath $work) {
        $workItem = Get-Item -LiteralPath $work -Force
        if (($workItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw 'Test workspace is a reparse point' }
        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction Continue
    }
}
