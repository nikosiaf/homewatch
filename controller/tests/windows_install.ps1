# Runs the two commands of the Add PC page on this machine, unchanged, and checks what they leave behind.
# It installs a service, a firewall rule and a scheduled task: for a throwaway machine (.github/workflows/test.yml).
param([switch]$Evidence)

$ErrorActionPreference = 'Stop'
$PSStyle.OutputRendering = 'PlainText'
$dir = Join-Path $env:ProgramFiles 'homeWatch'
$work = Join-Path ([IO.Path]::GetTempPath()) 'homewatch-test'
$controller = Split-Path $PSScriptRoot
$taskLog = 'Microsoft-Windows-TaskScheduler/Operational'
$admins, $system = 'S-1-5-32-544', 'S-1-5-18'

if ($Evidence) {
    $ErrorActionPreference = $global:ErrorActionPreference = 'Continue'  # a module's functions see the global one
    '--- service'
    Get-CimInstance Win32_Service -Filter "Name='windows_exporter' OR Name='wuauserv'" | Format-List Name, State, StartMode, StartName, ExitCode, PathName
    '--- Application log'
    Get-WinEvent -FilterHashtable @{ LogName = 'Application'; ProviderName = 'windows_exporter', 'MsiInstaller' } -MaxEvents 40 | Format-List TimeCreated, ProviderName, LevelDisplayName, Message
    '--- service control manager'
    Get-WinEvent -FilterHashtable @{ LogName = 'System'; ProviderName = 'Service Control Manager'; Level = 1, 2, 3 } -MaxEvents 10 | Format-List TimeCreated, Message
    '--- folder rights'
    icacls.exe $dir /t
    '--- firewall'
    Get-NetFirewallRule -DisplayName '*windows_exporter*' | Format-List DisplayName, Enabled, Direction, Action, Profile
    '--- task'
    Get-ScheduledTask -TaskName 'homeWatch' | Get-ScheduledTaskInfo | Format-List
    Get-WinEvent -LogName $taskLog -MaxEvents 200 | Where-Object Message -like '*\homeWatch*' | Format-List TimeCreated, Id, Message
    Get-ChildItem (Join-Path $env:ProgramFiles 'windows_exporter\textfile_inputs') | Format-Table FullName, Length, LastWriteTime
    exit 0
}

function Check([string]$what, $got, $want) {
    if ("$got" -cne "$want") { throw "$what is '$got', not '$want'" }
    "ok: $what is '$got'"
}

function Helper { python -m tests.windows_install @args; if ($LASTEXITCODE) { throw "$($args[0]): see above" } }

# As a file, because nothing can paste here; pasted text knows no execution policy, so none may apply to the file.
function Run([string]$shell, [string]$name) {
    Write-Host "--- $name in $shell"
    & $shell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $work "$name.ps1") | Tee-Object -Variable out | Out-Host
    if ($LASTEXITCODE) { throw "The $name command failed in $shell" }
    if ("$out" -notmatch 'Done\.') { throw "The $name command did not end with Done" }
    if ("$out" -match '([0-9A-F]{2}:){31}[0-9A-F]{2}') { $Matches[0] }
}

function Test-Folder {
    Check 'inheritance switched off' (Get-Acl $dir).AreAccessRulesProtected $true
    foreach ($item in @(Get-Item $dir) + @(Get-ChildItem $dir -Recurse -Force)) {
        $rules = (Get-Acl -LiteralPath $item.FullName).GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])
        $who = $rules | ForEach-Object { "$($_.AccessControlType) $($_.IdentityReference) $($_.FileSystemRights)" } | Sort-Object
        Check "access to $($item.Name)" ($who -join ', ') "Allow $system FullControl, Allow $admins FullControl"
    }
}

function Test-Exporter([string]$fingerprint) {
    $started = (Get-CimInstance Win32_Service -Filter "Name='windows_exporter'").ProcessId
    Helper read $fingerprint
    # still the same process after all collectors ran: one that can't start ends the whole exporter
    $service = Get-CimInstance Win32_Service -Filter "Name='windows_exporter'"
    Check 'process' $service.ProcessId $started
    Check 'service' "$($service.State) $($service.StartMode) $($service.StartName)" 'Running Auto LocalSystem'
    Test-Folder
    $rule = @(Get-NetFirewallRule -DisplayName '*windows_exporter*')
    Check 'number of firewall rules' $rule.Count 1
    Check 'firewall rule' "$($rule.Enabled) $($rule.Direction) $($rule.Action) $($rule.Profile)" 'True Inbound Allow Any'
    $port = $rule | Get-NetFirewallPortFilter
    Check 'open port' "$($port.Protocol) $($port.LocalPort)" 'TCP 9182'
    Check 'allowed address' ($rule | Get-NetFirewallAddressFilter).RemoteAddress '192.0.2.10'
}

function Test-Task([string]$fingerprint, [DateTimeOffset]$began) {
    Test-Folder
    Helper read $fingerprint $began.ToUnixTimeSeconds()
    $task = Get-ScheduledTask -TaskName 'homeWatch'
    for ($i = 0; $i -lt 30 -and (Get-ScheduledTask -TaskName 'homeWatch').State -eq 'Running'; $i++) { Start-Sleep 1 }
    Check 'result of the task' ($task | Get-ScheduledTaskInfo).LastTaskResult 0
    # event 100: an instance started, and for which account
    $as = Get-WinEvent -FilterHashtable @{ LogName = $taskLog; Id = 100; StartTime = $began.LocalDateTime } | ForEach-Object {
        $data = @{}
        ([xml]$_.ToXml()).Event.EventData.Data | ForEach-Object { $data[$_.Name] = $_.'#text' }
        if ($data.TaskName -eq '\homeWatch') { $data.UserContext }
    } | Sort-Object -Unique
    Check 'account the task ran as' $as 'NT AUTHORITY\SYSTEM'
}

$env:PYTHONPATH = $controller
$env:PYTHONUTF8 = '1'
New-Item -ItemType Directory -Path $work -Force | Out-Null
Helper make $work

# How a GitHub machine differs from a PC. The commands themselves stay as they are.
# - It is Windows Server, a virtual machine without a TPM, with Defender's real-time protection off: homeWatch must
#   be able to read these, but which values it reads is not checked.
# - Its Windows Update service may be disabled, which ends the exporter: the update collector must be able to start it.
"Windows Update was $((Get-Service wuauserv).StartType)"
Set-Service wuauserv -StartupType Manual
# - There is no homeWatch: its name leads to this machine, where the helper serves the project's files.
Add-Content "$env:SystemRoot\System32\drivers\etc\hosts" "`r`n127.0.0.1 homewatch.example"
# - The task scheduler's history, which names the account a task ran as, is off by default.
wevtutil.exe set-log $taskLog /enabled:true
if ($LASTEXITCODE) { throw 'Could not switch on the history of the task scheduler' }

if (Test-Path $dir) { throw 'Not a fresh machine' }
$first = Run powershell install
Test-Exporter $first
$again = Run powershell install
Check 'certificate after a second run' $again $first
Test-Exporter $again

# PowerShell 7 gets a fresh machine too, so that it also makes the certificate
$product = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*' | Where-Object DisplayName -like 'windows_exporter*'
$gone = Start-Process msiexec.exe -Wait -PassThru -ArgumentList '/x', $product.PSChildName, '/qn', '/norestart'
Check 'uninstall' $gone.ExitCode 0
Remove-Item $dir -Recurse -Force
$new = Run pwsh install
if ($new -eq $first) { throw 'The certificate was not made again' }
Test-Exporter $new

$web = Start-Process python -ArgumentList '-m', 'tests.windows_install', 'serve', $work -PassThru -NoNewWindow
try {
    for ($i = 0; -not (Test-NetConnection homewatch.example -Port 5443 -InformationLevel Quiet -WarningAction SilentlyContinue); $i++) {
        if ($i -ge 10) { throw 'The local web server does not answer' }
        Start-Sleep 1
    }
    foreach ($shell in 'powershell', 'pwsh') {
        $began = [DateTimeOffset]::Now
        Run $shell task
        Test-Task $new $began
    }
} finally { Stop-Process $web -ErrorAction SilentlyContinue }
'All checks passed.'
