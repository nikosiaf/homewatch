"""Windows module: reading windows_exporter's metrics, the servicing table and Patch Tuesday."""

import os
from datetime import date

import pytest

from homewatch.modules.windows import servicing
from homewatch.modules.windows.parse import metrics, reading

FIXTURE = open(os.path.join(os.path.dirname(__file__), "fixtures", "windows_exporter.prom"), encoding="utf-8").read()


def test_metric_lines_with_escapes_and_junk():
    m = metrics('# HELP x y\nx{a="C:\\\\Dir",b="say \\"hi\\", {ok}"} 1.5e3\ny 2 1700000000000\nbroken{ 1\nz NaN\n')
    assert m["x"] == [({"a": "C:\\Dir", "b": 'say "hi", {ok}'}, 1500.0)]
    assert m["y"] == [({}, 2.0)]  # a timestamp after the value is not the value
    assert "broken" not in m and "z" not in m


def test_reading_machine_and_os():
    f = reading(FIXTURE, [])
    assert f["os"] == {"product": "Windows 11 Pro", "version": "10.0.26200", "build": "26200", "revision": "10253",
                       "install_type": "Client", "host": "DESK-PC", "domain": "", "installed": 1.76e9}
    assert f["boot"] == 1.7999e9
    assert f["hw"]["system_vendor"] == 'Example "Systems"' and f["hw"]["bios_version"] == "1.07"
    assert f["hw"]["product_sku"] == "" and f["hw"]["product_family"] == "" and f["hw"]["board_version"] == ""
    assert f["hw"]["product_serial"] == "PC-SERIAL-EXAMPLE"
    assert f["cpu"] == {"name": "Example CPU 8-Core Processor", "cores": 8, "threads": 16}
    assert f["ram"] == 3.2e10 and f["ram_free"] == 8e9
    assert f["drives"] == [{"id": "PHYSICALDRIVE0", "model": "Example SSD 1TB", "size": 1.000202273e12, "status": "OK"}]
    assert f["license"] == "genuine"


def test_reading_takes_fixed_drives_with_a_letter_only():
    # recovery partitions are nearly full by design and a DVD always is
    assert reading(FIXTURE, [])["volumes"] == [{"volume": "C:", "size": 1e12, "free": 4e11, "bitlocker": "on"}]


def test_reading_updates_without_the_optional_ones():
    u = reading(FIXTURE, [])["updates"]
    assert [p["category"] for p in u["pending"]] == ["Definition Updates"]
    assert u["pending"][0]["published"] == 1.79999e9 and u["installed"] == 1.7995e9


def test_updates_are_unknown_before_the_first_search_or_when_it_fails():
    none = "\n".join(x for x in FIXTURE.splitlines() if not x.startswith("windows_update_"))
    assert reading(none, [])["updates"] is None
    failed = FIXTURE.replace('collector_success{collector="update"} 1', 'collector_success{collector="update"} 0')
    assert reading(failed, [])["updates"] is None
    assert reading(failed, [])["collectors"]["update"] is False


def test_services_match_by_name_display_name_or_their_start():
    s = reading(FIXTURE, ["HASS.Agent", "spooler", "Print Spooler", "nope"])["services"]
    assert s == {"HASS.Agent": "running", "spooler": "stopped", "Print Spooler": "stopped", "nope": ""}


def test_reading_the_homewatch_task():
    t = reading(FIXTURE, [])["task"]
    assert t["ts"] == 1799999700 and t["realtime"] == 1 and t["mode"] == "Normal"
    assert t["firewall"] == {"Domain": 1, "Private": 1, "Public": 1}
    assert t["crashes"] == {"example.exe": 1} and t["reboot"] == []
    assert t["disks"][0] == {"disk": "0", "model": "Example SSD 1TB", "wear": 3, "temp": 41, "uncorrected": 0, "hours": 2100}
    assert t["disks"][1]["temp"] is None and t["disks"][1]["wear"] is None  # 0 °C means "not reported"
    assert reading("windows_system_boot_time_timestamp 5\n", [])["task"] is None


def test_an_empty_reading_knows_nothing():
    f = reading("", [])
    assert f["os"] == {} and f["volumes"] == [] and f["updates"] is None and f["license"] == "" and f["collectors"] == {}


@pytest.mark.parametrize("build, product, name, end", [
    ("26100", "Windows 11 Pro", "24H2", date(2026, 10, 13)),
    ("26100", "Windows 11 Home", "24H2", date(2026, 10, 13)),
    ("26100", "Windows 11 Pro Education", "24H2", date(2026, 10, 13)),
    ("26100", "Windows 11 Enterprise", "24H2", date(2027, 10, 12)),
    ("26100", "Windows 11 Education", "24H2", date(2027, 10, 12)),
    ("26100", "Windows 11 Enterprise LTSC 2024", "24H2", date(2029, 10, 9)),
    ("26100", "Windows 11 IoT Enterprise LTSC 2024", "24H2", date(2034, 10, 10)),
    ("22631", "Windows 11 Pro", "23H2", date(2025, 11, 11)),
    ("26300", "Windows 11 Pro", "26H2", date(2028, 10, 10)),
    ("26300", "Windows 11 Something new", "26H2", None),
    ("99999", "Windows 11 Pro", "", None),
    ("", "", "", None),
])
def test_servicing_table(build, product, name, end):
    assert servicing.release(build, product) == (name, end)


def test_the_servicing_table_is_not_out_of_date():
    """A reminder: Microsoft releases a Windows 11 version every year. When this fails, add the new one from the
    pages named in servicing.py."""
    newest = max(r.released for r in servicing.RELEASES.values())
    assert (date.today() - newest).days < 13 * 30.5, "refresh servicing.RELEASES from Microsoft's release information"


def test_patch_tuesday():
    assert servicing.patch_tuesday(2026, 12) == date(2026, 12, 8)
    assert servicing.patch_tuesday(2027, 6) == date(2027, 6, 8)  # the 1st is a Tuesday
    assert servicing.next_patch_tuesday(date(2026, 12, 8)) == date(2026, 12, 8)
    assert servicing.next_patch_tuesday(date(2026, 12, 9)) == date(2027, 1, 12)
    assert not servicing.just_released(date(2026, 12, 7))
    assert servicing.just_released(date(2026, 12, 8)) and servicing.just_released(date(2026, 12, 11))
    assert not servicing.just_released(date(2026, 12, 12))
