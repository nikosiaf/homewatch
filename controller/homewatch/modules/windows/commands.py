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
import struct
from urllib.parse import urlsplit

import bcrypt

VERSION = "0.32.2"
RELEASE = f"https://github.com/prometheus-community/windows_exporter/releases/download/v{VERSION}"
# SHA-256 of the release's installers (from its sha256sums.txt)
MSI = {"AMD64": ("amd64", "03978be4ba62fcc3577e8c30e7dedc6f97fdae0dc2d65cd09aba5b1db8b26719"),
       "ARM64": ("arm64", "7e1de639ffb23023c7a5b03c2f4f7d35ae16d2befd1890786f8bb7d7a05dd16b")}
COLLECTORS = "os,system,cpu,cpu_info,memory,logical_disk,diskdrive,dmi,license,service,update,textfile"
TASK_PATH = "/static/windows/homewatch-task.ps1"
TASK_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                         "static", "windows", "homewatch-task.ps1")
PERFORMANCE_USERS = "S-1-5-32-558"  # the group's name differs per Windows language
_USER = re.compile(r"[A-Za-z0-9._-]{1,64}")
_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")


def service_sid(name: str) -> str:
    """The SID of a service's own account. Windows derives it from the name, so rights can be given to it before
    the service exists (what "sc.exe showsid" prints)."""
    d = hashlib.sha1(name.upper().encode("utf-16-le"), usedforsecurity=False).digest()
    return "S-1-5-80-" + "-".join(str(n) for n in struct.unpack("<5I", d))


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
    """({"install", "task", "task_by_hand", "localsystem", "remove"}, "") or ({}, what is wrong)."""
    if err := check_login(username, password):
        return {}, err
    if not (isinstance(port, int) and 1 <= port <= 65535):
        return {}, "Port: 1 to 65535"
    if not (ip := check_ip(hw_ip)):
        return {}, "homeWatch's address must be an IP address, the one the PC sees it connect from"
    if not (url := check_url(hw_url)):
        return {}, "homeWatch's page address must look like https://homewatch.lan:5443"
    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt(10)).decode()
    return {
        "install": _install(username, hashed, port, ip),
        "task": _task(f"""  $new = Join-Path $dir 'homewatch-task.new'
  & "$env:SystemRoot\\System32\\curl.exe" -k -fsS --proto '=https' -o $new '{url}{TASK_PATH}'
  if ($LASTEXITCODE -ne 0) {{ throw 'Could not download the script from homeWatch.' }}"""),
        "task_by_hand": _task("""  $new = Join-Path $dir 'homewatch-task.new'
  Copy-Item -LiteralPath (Join-Path $env:USERPROFILE 'Downloads\\homewatch-task.ps1') -Destination $new -Force"""),
        "localsystem": "sc.exe config windows_exporter obj= LocalSystem\nRestart-Service windows_exporter",
        "remove": _REMOVE,
    }, ""


_START = """& {
  $ErrorActionPreference = 'Stop'
  $me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
  if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { throw 'Run this in a PowerShell window opened as administrator.' }
  if (-not [Environment]::Is64BitProcess) { throw 'Run this in the normal (64-bit) PowerShell.' }"""


def _folder(extra: str = "") -> str:
    """The folder of homeWatch's files on the PC: only administrators and SYSTEM may write there."""
    return f"""  $dir = Join-Path $env:ProgramFiles 'homeWatch'
  New-Item -ItemType Directory -Path $dir -Force | Out-Null
  icacls.exe $dir /inheritance:r /grant:r '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-18:(OI)(CI)F'{extra} | Out-Null
  if ($LASTEXITCODE -ne 0) {{ throw 'Could not protect the homeWatch folder.' }}"""


def _install(username: str, hashed: str, port: int, ip: str) -> str:
    reader = f" '*{service_sid('windows_exporter')}:(OI)(CI)RX'"
    amd, arm = MSI["AMD64"], MSI["ARM64"]
    return f"""{_START}
{_folder(reader)}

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
  if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') {{ $arch = '{arm[0]}'; $sha = '{arm[1]}' }}
  else {{ $arch = '{amd[0]}'; $sha = '{amd[1]}' }}
  $msi = Join-Path $dir 'windows_exporter.msi'
  & "$env:SystemRoot\\System32\\curl.exe" -fsSL --proto '=https' -o $msi "{RELEASE}/windows_exporter-{VERSION}-$arch.msi"
  if ($LASTEXITCODE -ne 0) {{ throw 'Could not download windows_exporter.' }}
  if ((Get-FileHash -Algorithm SHA256 -LiteralPath $msi).Hash -ne $sha) {{ Remove-Item $msi; throw 'The downloaded windows_exporter is not the released file. Nothing was installed.' }}
  $run = Start-Process msiexec.exe -Wait -PassThru -ArgumentList @('/i', "`"$msi`"", '/qn', '/norestart',
    'ENABLED_COLLECTORS="{COLLECTORS}"', "CONFIG_FILE=`"$config`"",
    'LISTEN_PORT="{port}"', 'REMOTE_ADDR="{ip}"', 'ADDLOCAL=FirewallException',
    'SERVICE_ACCOUNT="NT SERVICE\\windows_exporter"')
  Remove-Item $msi
  if ($run.ExitCode -notin 0, 3010) {{ throw "The installer failed with code $($run.ExitCode)." }}

  # its own account may read the performance counters
  try {{ Add-LocalGroupMember -SID '{PERFORMANCE_USERS}' -Member 'NT SERVICE\\windows_exporter' }}
  catch {{ if ($_.FullyQualifiedErrorId -notlike 'MemberExists*') {{ throw }} }}
  Restart-Service windows_exporter

  $cert = [Security.Cryptography.X509Certificates.X509Certificate2]::new($crt)
  $print = [BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($cert.RawData)).Replace('-', ':')
  "Done. Certificate fingerprint, to compare with the one homeWatch shows: $print"
}}"""


def _task(get_script: str) -> str:
    return f"""{_START}
{_folder()}

  # the script, only when it is exactly the one this page was made for
{get_script}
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


_REMOVE = f"""{_START}
  Unregister-ScheduledTask -TaskName 'homeWatch' -Confirm:$false -ErrorAction SilentlyContinue
  $app = Get-ItemProperty 'HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\*' | Where-Object {{ $_.PSObject.Properties['DisplayName'] -and $_.DisplayName -like 'windows_exporter*' }}
  foreach ($a in $app) {{ Start-Process msiexec.exe -Wait -ArgumentList '/x', $a.PSChildName, '/qn', '/norestart' }}
  Remove-Item -LiteralPath (Join-Path $env:ProgramFiles 'homeWatch') -Recurse -Force
}}"""
