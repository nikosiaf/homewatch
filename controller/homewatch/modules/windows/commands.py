"""The PowerShell commands the "Add PC" page shows, with the PC's values filled in.

Every value is checked against a narrow pattern before it is placed between single quotes, where PowerShell
expands nothing. The password itself never appears: the PC only gets its bcrypt hash.
MSI properties and config file: windows_exporter v0.32.2, README.md and installer/main.wxs.
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
from urllib.parse import urlsplit

import bcrypt

VERSION = "0.32.2"
RELEASE = f"https://github.com/prometheus-community/windows_exporter/releases/download/v{VERSION}"
# SHA-256 of the release's amd64 installer (from its sha256sums.txt)
MSI_SHA256 = "03978be4ba62fcc3577e8c30e7dedc6f97fdae0dc2d65cd09aba5b1db8b26719"
COLLECTORS = "os,system,cpu,cpu_info,memory,logical_disk,diskdrive,dmi,license,service,update,textfile"
TASK_PATH = "/static/windows/homewatch-task.ps1"
TASK_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                         "static", "windows", "homewatch-task.ps1")
# For a PC that doesn't answer: is the exporter running, and its last error. Needs no administrator.
CHECK = ("(Get-Service windows_exporter).Status; Get-WinEvent -FilterHashtable @{LogName='Application'; "
         "ProviderName='windows_exporter'; Level=2} -MaxEvents 1 | ForEach-Object { \"$($_.TimeCreated) $($_.Message)\" }")
_USER = re.compile(r"[A-Za-z0-9._-]{1,64}")
_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")


def task_sha256() -> str:
    with open(TASK_FILE, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def check_login(username: str, password: str) -> str:
    if not _USER.fullmatch(username):
        return "User name: letters, digits, dot, dash and underscore only"
    if len(password) < 12 or len(password.encode()) > 72 or not password.isprintable():
        return "The password needs at least 12 characters and at most 72 bytes"  # bcrypt takes no more
    return ""


def check_url(url: str) -> str:
    """homeWatch's own address as https://host[:port], or ""."""
    try:
        u = urlsplit(url.strip())
        port = u.port
    except ValueError:
        return ""
    if u.scheme != "https" or u.path not in ("", "/") or u.query or u.fragment or "@" in u.netloc \
            or not _HOST.fullmatch(u.hostname or ""):
        return ""
    return f"https://{u.hostname}" + (f":{port}" if port else "")


def check_ip(ip: str) -> str:
    try:
        a = ipaddress.ip_address(ip.strip())
    except ValueError:
        return ""
    return "" if a.is_unspecified or a.is_loopback or a.is_multicast or getattr(a, "scope_id", None) else str(a)


def build(username: str, password: str, port: int, hw_ip: str, hw_url: str) -> tuple[dict[str, str], str]:
    """({"install", "task"}, "") or ({}, what is wrong)."""
    if err := check_login(username, password):
        return {}, err
    if not (isinstance(port, int) and 1 <= port <= 65535):
        return {}, "Port: 1 to 65535"
    if not (ip := check_ip(hw_ip)):
        return {}, "homeWatch's address must be an IP address, the one the PC sees it connect from"
    if not (url := check_url(hw_url)):
        return {}, "homeWatch's page address must look like https://homewatch.lan:5443"
    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt(10)).decode()
    return {"install": _install(username, hashed, port, ip), "task": _task(url)}, ""


_START = """& {
  $ErrorActionPreference = 'Stop'
  $me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
  if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { throw 'Run this in a PowerShell window opened as administrator.' }
  if (-not [Environment]::Is64BitProcess) { throw 'Run this in the normal (64-bit) PowerShell.' }"""


def _folder() -> str:
    """The folder of homeWatch's files on the PC, for administrators and SYSTEM only: the exporter and the task both
    run as SYSTEM. Both commands set the same full list, so they can run in any order and again. Only the access
    list is written, not the owner. Windows PowerShell has SetAccessControl on the folder, PowerShell 7 beside it."""
    return """  $dir = Join-Path $env:ProgramFiles 'homeWatch'
  New-Item -ItemType Directory -Path $dir -Force | Out-Null
  try {
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    foreach ($sid in 'S-1-5-32-544', 'S-1-5-18') {
      $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new([Security.Principal.SecurityIdentifier]::new($sid), 'FullControl', 'ContainerInherit, ObjectInherit', 'None', 'Allow'))
    }
    $folder = [IO.DirectoryInfo]::new($dir)
    if ($PSVersionTable.PSVersion.Major -ge 6) { [IO.FileSystemAclExtensions]::SetAccessControl($folder, $acl) } else { $folder.SetAccessControl($acl) }
  } catch { throw "Could not protect the homeWatch folder: $($_.Exception.Message)" }"""


def _install(username: str, hashed: str, port: int, ip: str) -> str:
    """RESET_SETTINGS makes the installer use LocalSystem, its default, also when it remembers another SERVICE_ACCOUNT;
    "update" can't start without administrator rights, and the exporter then stops altogether. Its firewall rule
    covers all network profiles, for homeWatch's address only."""
    return f"""{_START}
  if ($env:PROCESSOR_ARCHITECTURE -ne 'AMD64') {{ throw 'This installs on 64-bit Intel and AMD PCs only. Nothing was installed.' }}
{_folder()}

  # the exporter's certificate, made on this PC and kept when this runs again
  $crt = Join-Path $dir 'tls.crt'; $key = Join-Path $dir 'tls.key'
  if (-not ((Test-Path $crt) -and (Test-Path $key))) {{
    $rsa = [Security.Cryptography.RSACng]::new(3072)
    $req = [Security.Cryptography.X509Certificates.CertificateRequest]::new("CN=$env:COMPUTERNAME", $rsa, [Security.Cryptography.HashAlgorithmName]::SHA256, [Security.Cryptography.RSASignaturePadding]::Pkcs1)
    $made = $req.CreateSelfSigned([DateTimeOffset]::Now.AddDays(-1), [DateTimeOffset]::Now.AddYears(10))
    $pkcs8 = $rsa.Key.Export([Security.Cryptography.CngKeyBlobFormat]::Pkcs8PrivateBlob)
    [IO.File]::WriteAllLines($key, [string[]]@('-----BEGIN PRIVATE KEY-----', [Convert]::ToBase64String($pkcs8, 'InsertLineBreaks'), '-----END PRIVATE KEY-----'))
    [IO.File]::WriteAllLines($crt, [string[]]@('-----BEGIN CERTIFICATE-----', [Convert]::ToBase64String($made.RawData, 'InsertLineBreaks'), '-----END CERTIFICATE-----'))
  }}

  # password and certificate, in place before the exporter starts for the first time
  $web = Join-Path $dir 'web-config.yml'; $config = Join-Path $dir 'config.yaml'
  [IO.File]::WriteAllLines($web, [string[]]@(
    'tls_server_config:', "  cert_file: '$crt'", "  key_file: '$key'",
    'basic_auth_users:', '  "{username}": ''{hashed}'''))
  [IO.File]::WriteAllLines($config, [string[]]@(
    'collector:', '  logical_disk:', '    enabled: metrics,bitlocker_status',
    'web:', '  config:', "    file: '$web'"))

  # windows_exporter {VERSION}, only when it is exactly the file its project released
  $msi = Join-Path $dir 'windows_exporter.msi'
  & "$env:SystemRoot\\System32\\curl.exe" -fsSL --proto '=https' -o $msi "{RELEASE}/windows_exporter-{VERSION}-amd64.msi"
  if ($LASTEXITCODE -ne 0) {{ throw 'Could not download windows_exporter.' }}
  if ((Get-FileHash -Algorithm SHA256 -LiteralPath $msi).Hash -ne '{MSI_SHA256}') {{ Remove-Item $msi; throw 'The downloaded windows_exporter is not the released file. Nothing was installed.' }}
  Get-ItemProperty 'HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\*' | Where-Object {{ $_.PSObject.Properties['DisplayName'] -and $_.DisplayName -like 'windows_exporter*' }} | ForEach-Object {{
    $old = Start-Process msiexec.exe -Wait -PassThru -ArgumentList '/x', $_.PSChildName, '/qn', '/norestart'
    if ($old.ExitCode -notin 0, 3010) {{ throw "Removing the old windows_exporter failed with code $($old.ExitCode)." }}
  }}
  $began = Get-Date
  $run = Start-Process msiexec.exe -Wait -PassThru -ArgumentList @('/i', "`"$msi`"", '/qn', '/norestart',
    'ENABLED_COLLECTORS="{COLLECTORS}"', "CONFIG_FILE=`"$config`"",
    'LISTEN_PORT="{port}"', 'REMOTE_ADDR="{ip}"', 'ADDLOCAL=FirewallException', 'RESET_SETTINGS=1')
  Remove-Item $msi
  if ($run.ExitCode -notin 0, 3010) {{ throw "The installer failed with code $($run.ExitCode)." }}

  # it must stay running and ask for the password; -k is for this PC's own certificate, in this request only
  'Waiting for windows_exporter to answer, up to a minute...'
  $until = (Get-Date).AddSeconds(60)
  do {{
    Start-Sleep -Seconds 2
    $state = (Get-Service windows_exporter -ErrorAction SilentlyContinue).Status
    $code = & "$env:SystemRoot\\System32\\curl.exe" -k -s --noproxy '*' --max-time 5 -o NUL -w '%{{http_code}}' 'https://localhost:{port}/metrics'
    $works = $state -eq 'Running' -and $code -eq '401'
  }} until ($works -or (Get-Date) -gt $until)
  if (-not $works) {{
    $last = try {{ Get-WinEvent -FilterHashtable @{{ LogName = 'Application'; ProviderName = 'windows_exporter'; Level = 2; StartTime = $began }} -MaxEvents 1 }} catch {{ $null }}
    $why = if ($last) {{ "$($last.TimeCreated) $($last.Message)" }} else {{ 'none since this install' }}
    if (-not $state) {{ $state = 'not found' }}
    throw "windows_exporter is installed but does not work. Service: $state. HTTP answer: $code (it must be 401; 000 is no answer). Its last error in the Application log: $why"
  }}

  $cert = [Security.Cryptography.X509Certificates.X509Certificate2]::new($crt)
  $print = [BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($cert.RawData)).Replace('-', ':')
  "Done. Certificate fingerprint, to compare with the one homeWatch shows: $print"
}}"""


def _task(url: str) -> str:
    return f"""{_START}
{_folder()}

  # the script, only when it is exactly the one this page was made for
  $new = Join-Path $dir 'homewatch-task.new'
  & "$env:SystemRoot\\System32\\curl.exe" -k -fsS --proto '=https' -o $new '{url}{TASK_PATH}'
  if ($LASTEXITCODE -ne 0) {{ throw 'Could not download the script from homeWatch.' }}
  if ((Get-FileHash -Algorithm SHA256 -LiteralPath $new).Hash -ne '{task_sha256()}') {{ Remove-Item $new; throw 'This is not the script homeWatch expects. Nothing was installed.' }}
  $script = Join-Path $dir 'homewatch-task.ps1'
  Move-Item -LiteralPath $new -Destination $script -Force

  # as SYSTEM, at every start and every 15 minutes
  $action = New-ScheduledTaskAction -Execute "$env:SystemRoot\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$script`""
  $every = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 15)
  $start = New-ScheduledTaskTrigger -AtStartup
  $as = New-ScheduledTaskPrincipal -UserId 'S-1-5-18' -LogonType ServiceAccount -RunLevel Highest
  $set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
  Register-ScheduledTask -TaskName 'homeWatch' -Action $action -Trigger $start, $every -Principal $as -Settings $set -Force | Out-Null
  Start-ScheduledTask -TaskName 'homeWatch'
  'Done. The first results are there in about a minute.'
}}"""
