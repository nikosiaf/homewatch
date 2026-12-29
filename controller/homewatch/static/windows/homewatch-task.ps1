# homeWatch's task on a Windows PC: every 15 minutes it writes what windows_exporter has no metric for into one
# text file, which the exporter then serves. It only reads: no setting is changed and nothing is sent anywhere.
# It runs as SYSTEM, because Windows shows the TPM, the disks' wear and the Security log to administrators only.
# Works with Windows PowerShell 5.1. Plain ASCII only: 5.1 reads this file in the PC's own code page.

$ErrorActionPreference = 'Stop'
$dir = Join-Path $env:ProgramFiles 'windows_exporter\textfile_inputs'
$invariant = [Globalization.CultureInfo]::InvariantCulture
$lines = [Collections.Generic.List[string]]::new()
$seen = @{}
$now = Get-Date
$day = $now.AddHours(-24)

function Add([string]$name, $value, [Collections.IDictionary]$labels = @{}) {
    if ($null -eq $value) { return }  # not reported: no line, rather than a wrong 0
    $text = foreach ($k in $labels.Keys | Sort-Object) {
        $v = ([string]$labels[$k]) -replace '[\r\n]+', ' ' -replace '\\', '\\' -replace '"', '\"'
        '{0}="{1}"' -f $k, $v
    }
    $series = $name
    if ($text) { $series += '{' + ($text -join ',') + '}' }
    if ($seen.ContainsKey($series)) { return }  # the same line twice would make the exporter drop the whole file
    $seen[$series] = $true
    $lines.Add($series + ' ' + ([double]$value).ToString('R', $invariant))
}

function Seconds([datetime]$t) { ([DateTimeOffset]$t).ToUnixTimeSeconds() }

# Each part on its own: when one can't be read, the others still are.
function Section([string]$name, [scriptblock]$body) {
    $ok = 1
    try { & $body } catch { $ok = 0 }
    Add 'homewatch_task_section_success' $ok @{ section = $name }
}

function Events([hashtable]$filter) {
    try { @(Get-WinEvent -FilterHashtable $filter) }
    catch { if ($_.FullyQualifiedErrorId -notlike 'NoMatchingEventsFound*') { throw } }
}

function Registry([string]$path, [string]$name) {
    $key = Get-ItemProperty -LiteralPath $path -ErrorAction SilentlyContinue
    if ($key -and $key.PSObject.Properties[$name]) { $key.$name }
}

Section 'defender' {
    $d = Get-MpComputerStatus
    Add 'homewatch_defender_realtime_enabled' $d.RealTimeProtectionEnabled
    Add 'homewatch_defender_running_mode_info' 1 @{ mode = $d.AMRunningMode }
    if ($d.AntivirusSignatureLastUpdated) {
        Add 'homewatch_defender_signature_timestamp_seconds' (Seconds $d.AntivirusSignatureLastUpdated)
    }
    $active = @(Get-MpThreat | Where-Object { $_.IsActive }).Count
    $found = @(Get-MpThreatDetection | Where-Object { $_.InitialDetectionTime -gt $day }).Count
    Add 'homewatch_defender_threats' $active @{ state = 'active' }
    Add 'homewatch_defender_threats' $found @{ state = 'detected_24h' }
}

Section 'firewall' {
    foreach ($p in Get-NetFirewallProfile -PolicyStore ActiveStore) {
        Add 'homewatch_firewall_profile_enabled' ([string]$p.Enabled -eq 'True') @{ profile = $p.Name }
    }
}

Section 'hardware_events' {
    $whea = @(Events @{ LogName = 'System'; ProviderName = 'Microsoft-Windows-WHEA-Logger'; Level = 1, 2, 3; StartTime = $day })
    $power = @(Events @{ LogName = 'System'; ProviderName = 'Microsoft-Windows-Kernel-Power'; Id = 41; StartTime = $day })
    Add 'homewatch_whea_errors_24h' $whea.Count
    Add 'homewatch_unexpected_shutdowns_24h' $power.Count
}

Section 'crashes' {
    # the Event Viewer calls this source "BugCheck"; its provider has a longer name
    $stops = @(Events @{ LogName = 'System'; Id = 1001; StartTime = $day } |
        Where-Object { $_.ProviderName -in 'BugCheck', 'Microsoft-Windows-WER-SystemErrorReporting' })
    Add 'homewatch_blue_screens_24h' $stops.Count
    $apps = @(Events @{ LogName = 'Application'; Id = 1000; StartTime = $day } |
        Where-Object { $_.ProviderName -eq 'Application Error' -and $_.Properties.Count } |
        Group-Object { [string]$_.Properties[0].Value } | Sort-Object Count -Descending | Select-Object -First 20)
    foreach ($a in $apps) { Add 'homewatch_app_crashes_24h' $a.Count @{ app = $a.Name } }
}

Section 'devices' {
    foreach ($d in Get-CimInstance Win32_PnPEntity -Filter 'ConfigManagerErrorCode <> 0' | Select-Object -First 50) {
        $name = if ($d.Name) { $d.Name } else { 'Unknown device' }
        Add 'homewatch_device_problem' 1 @{ device = $name; code = $d.ConfigManagerErrorCode }
    }
}

Section 'disks' {
    foreach ($d in Get-PhysicalDisk) {
        $c = $d | Get-StorageReliabilityCounter -ErrorAction SilentlyContinue
        if (-not $c) { continue }  # USB sticks and some controllers report nothing
        $labels = @{ disk = $d.DeviceId; model = $d.FriendlyName }
        Add 'homewatch_disk_wear_percent' $c.Wear $labels
        Add 'homewatch_disk_temperature_celsius' $c.Temperature $labels
        Add 'homewatch_disk_read_errors_uncorrected' $c.ReadErrorsUncorrected $labels
        Add 'homewatch_disk_power_on_hours' $c.PowerOnHours $labels
    }
}

Section 'secure_boot' {
    $on = try { Confirm-SecureBootUEFI } catch [PlatformNotSupportedException] { $false }  # started in BIOS mode
    Add 'homewatch_secure_boot_enabled' $on
}

Section 'tpm' {
    $t = Get-Tpm
    Add 'homewatch_tpm_present' $t.TpmPresent
    Add 'homewatch_tpm_ready' $t.TpmReady
}

Section 'smb1' { Add 'homewatch_smb1_enabled' (Get-SmbServerConfiguration).EnableSMB1Protocol }

Section 'settings' {
    $deny = Registry 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server' 'fDenyTSConnections'
    if ($null -ne $deny) { Add 'homewatch_remote_desktop_enabled' ($deny -eq 0) }
    $lua = Registry 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' 'EnableLUA'
    if ($null -ne $lua) { Add 'homewatch_uac_enabled' ($lua -ne 0) }
}

Section 'logins' {
    $failed = @(Events @{ LogName = 'Security'; Id = 4625; StartTime = $now.AddMinutes(-15) })
    Add 'homewatch_failed_logins_15m' $failed.Count
}

Section 'reboot' {
    $cv = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion'
    $names = 'HKLM:\SYSTEM\CurrentControlSet\Control\ComputerName'
    $renamed = (Registry "$names\ActiveComputerName" 'ComputerName') -ne (Registry "$names\ComputerName" 'ComputerName')
    Add 'homewatch_reboot_required' (Test-Path "$cv\Component Based Servicing\RebootPending") @{ reason = 'component_servicing' }
    Add 'homewatch_reboot_required' (Test-Path "$cv\WindowsUpdate\Auto Update\RebootRequired") @{ reason = 'windows_update' }
    Add 'homewatch_reboot_required' $renamed @{ reason = 'computer_rename' }
}

Add 'homewatch_task_timestamp_seconds' (Seconds $now)

# Written beside it and then renamed, so the exporter never reads half a file. The last line must end too.
$new = Join-Path $dir 'homewatch.new'
[IO.File]::WriteAllText($new, ($lines -join "`n") + "`n", [Text.UTF8Encoding]::new($false))
Move-Item -LiteralPath $new -Destination (Join-Path $dir 'homewatch.prom') -Force
