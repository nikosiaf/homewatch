"""Windows module: the commands the Add PC page generates, and the script the 15-minute task runs."""

import hashlib
import os
import re

import bcrypt
import pytest

from homewatch.modules.windows import commands

GOOD = {"username": "homewatch", "password": "correct horse battery", "port": 9182, "hw_ip": "192.168.1.10",
        "hw_url": "https://homewatch.example:5443"}


def text(**over):
    blocks, err = commands.build(**(GOOD | over))
    assert not err, err
    return blocks


def test_install_command_has_the_documented_properties():
    b = text()["install"]
    want = "os,system,cpu,cpu_info,memory,logical_disk,diskdrive,dmi,license,service,update,textfile"
    assert f'ENABLED_COLLECTORS="{want}"' in b
    assert "ADDLOCAL=FirewallException" in b and 'REMOTE_ADDR="192.168.1.10"' in b and 'LISTEN_PORT="9182"' in b
    assert 'SERVICE_ACCOUNT="NT SERVICE\\windows_exporter"' in b
    assert "S-1-5-32-558" in b and "Restart-Service windows_exporter" in b
    assert "enabled: metrics,bitlocker_status" in b  # not on by default in the exporter


def test_downloads_are_checked_against_a_pinned_hash_before_they_run():
    b = text()["install"]
    assert "github.com/prometheus-community/windows_exporter/releases/download/v0.32.2/" in b
    assert "03978be4ba62fcc3577e8c30e7dedc6f97fdae0dc2d65cd09aba5b1db8b26719" in b
    assert b.index("Get-FileHash") < b.index("Start-Process msiexec.exe")
    t = text()["task"]
    with open(commands.TASK_FILE, "rb") as f:
        assert hashlib.sha256(f.read()).hexdigest() in t
    assert t.index("SetAccessControl") < t.index("curl.exe") < t.index("Get-FileHash") < t.index("Register-ScheduledTask")


def test_the_exporter_never_runs_without_its_password_and_certificate():
    b = text()["install"]
    assert b.index("web-config.yml") < b.index("Start-Process msiexec.exe")


def test_only_the_hash_of_the_password_is_in_the_commands():
    b = text()["install"]
    assert "correct horse battery" not in b
    hashed = re.search(r"'(\$2[aby]\$\d\d\$[./A-Za-z0-9]{53})'", b)[1]
    assert bcrypt.checkpw(b"correct horse battery", hashed.encode())


@pytest.mark.parametrize("over, word", [
    ({"username": "x'; Remove-Item C:\\ -Recurse #"}, "User name"),
    ({"username": ""}, "User name"),
    ({"username": "a\n'@"}, "User name"),
    ({"password": ""}, "password"),
    ({"password": "short"}, "password"),
    ({"password": "x" * 73}, "password"),
    ({"password": "ά" * 40}, "password"),  # 80 bytes: bcrypt would only take 72
    ({"port": 0}, "Port"),
    ({"port": 70000}, "Port"),
    ({"hw_ip": "192.168.1.10\" & calc"}, "address"),
    ({"hw_ip": "0.0.0.0"}, "address"),
    ({"hw_ip": ""}, "address"),
    ({"hw_url": "http://homewatch.example"}, "https"),
    ({"hw_url": "https://homewatch.example/'; calc; '"}, "https"),
    ({"hw_url": "https://home'watch"}, "https"),
    ({"hw_url": "https://user:pw@homewatch.example"}, "https"),
    ({"hw_url": "https://homewatch.example:99999"}, "https"),
    ({"hw_url": ""}, "https"),
])
def test_values_that_do_not_belong_in_a_command_are_refused(over, word):
    blocks, err = commands.build(**(GOOD | over))
    assert blocks == {} and word in err


def test_the_commands_hold_no_address_but_the_ones_given():
    found = {ip for b in text().values() for ip in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", b)}
    assert found == {"192.168.1.10"}


def test_the_install_command_stops_on_other_processors_before_changing_anything():
    b = text()["install"]
    assert b.index("-ne 'AMD64') { throw") < b.index("New-Item") and "arm64" not in b


def test_running_the_install_command_again_replaces_the_installed_exporter():
    """msiexec /i over the same version keeps the old port, firewall rule and collectors."""
    b = text()["install"]
    assert b.index("Get-FileHash") < b.index("'/x', $_.PSChildName") < b.index("'/i', ")


def test_each_block_is_one_statement():
    """Pasted line by line into a console, a later line would run even after an earlier one failed."""
    for name in ("install", "task"):
        b = text()[name].strip()
        assert b.startswith("& {") and b.endswith("}") and "$ErrorActionPreference = 'Stop'" in b, name


def test_the_task_script_is_plain_ascii():
    """Windows PowerShell 5.1 reads a script without a byte order mark in the PC's own code page."""
    assert open(commands.TASK_FILE, "rb").read().isascii()


def test_the_public_script_holds_nothing_secret_and_is_served_as_is(cfg):
    from fastapi.testclient import TestClient

    from homewatch.runtime import Runtime
    from homewatch.web import create_app

    with TestClient(create_app(Runtime.create(cfg), start_loops=False), base_url="https://testserver") as c:
        r = c.get(commands.TASK_PATH)
    assert r.status_code == 200 and r.content == open(commands.TASK_FILE, "rb").read()
    assert os.path.basename(commands.TASK_FILE) == "homewatch-task.ps1"


def rights(block):
    """The folder's access rules: {account's SID: right}."""
    return dict(re.findall(r"@\('(S-[\d-]+)', '(\w+)'\)", block))


def test_the_service_sid_is_never_looked_up_before_the_service_exists():
    """On a new PC Windows cannot map the SID or the name to an account until the installer has made the service.
    icacls and an NTAccount both ask for that; a rule made from a SecurityIdentifier does not."""
    # a well-known one: NT SERVICE\TrustedInstaller
    assert commands.service_sid("TrustedInstaller") == "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
    b = text()["install"]
    before = b[:b.index("'/i', ")]
    assert commands.service_sid("windows_exporter") in before  # the exporter reads its files at its first start
    for lookup in ("icacls", "NT SERVICE", "NTAccount", "Translate", "Set-Acl"):
        assert lookup not in before, lookup
    assert "FileSystemAccessRule]::new([Security.Principal.SecurityIdentifier]::new($grant[0])," in before


@pytest.mark.parametrize("name", ["install", "task"])
def test_both_commands_give_the_folder_the_same_rights(name):
    """Each replaces the whole list, so the order they run in does not matter."""
    b = text()[name]
    assert rights(b) == {"S-1-5-32-544": "FullControl", "S-1-5-18": "FullControl",
                         commands.service_sid("windows_exporter"): "ReadAndExecute"}
    assert "SetAccessRuleProtection($true, $false)" in b


@pytest.mark.parametrize("name", ["install", "task"])
def test_a_folder_that_cannot_be_protected_says_why(name):
    assert 'throw "Could not protect the homeWatch folder: $($_.Exception.Message)"' in text()[name]
