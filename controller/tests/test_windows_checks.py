"""Windows module: every check, from a healthy PC changed one fact at a time."""

import copy
import os

import pytest

from homewatch import todo
from homewatch.modules import ERROR, OK, WARNING, Thresholds
from homewatch.modules.windows.checks import CHECKS, LIMITS, evaluate
from homewatch.modules.windows.parse import carry, reading
from homewatch.modules.windows.plugin import WindowsModule
from homewatch.runtime import Runtime

DAY = 86400
NOW = 1_800_000_000.0  # Fri 15 Jan 2027 08:00 UTC: three days after a Patch Tuesday
LATER = NOW + 2 * DAY  # Sun 17 Jan: the quiet days are over
FACTS = reading(open(os.path.join(os.path.dirname(__file__), "fixtures", "windows_exporter.prom"),
                     encoding="utf-8").read(), [])


def pc(name="desk", at=NOW, state="on", **over):
    f = copy.deepcopy(FACTS)
    f["task"]["ts"] = at - 60
    f["task"]["signatures"] = at - 3600
    f["updates"]["installed"] = at - 5 * DAY
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(f.get(k), dict):
            f[k] = f[k] | v
        else:
            f[k] = v
    return {"name": name, "state": state, "error": "", "facts": f, "read_ts": at, "since": at, "down": {}}


def run(*pcs, now=NOW, limits=LIMITS, **th):
    th = {d.id: Thresholds(d.warn, d.error) for d in CHECKS} | th
    return {r.key.split(".")[1]: r for r in evaluate(list(pcs), th, now, limits)}


def security_update(age_days, at=NOW, **kw):
    return {"title": "2026-12 Cumulative Update (KB0000003) (26200.10248)", "category": "Security Updates", "severity": "",
            "published": at - age_days * DAY} | kw


def test_a_healthy_pc_is_all_ok():
    res = run(pc())
    assert {k: r.status for k, r in res.items()} == {d.id: OK for d in CHECKS if d.id != "api"}
    assert not any(r.unknown for r in res.values())
    assert res["hardware"].value == 60 and "C: 60 %" in res["hardware"].detail


# ---- reading ----------------------------------------------------------------------------------------------------
def test_a_pc_that_is_off_is_no_problem_and_keeps_its_last_result():
    res = run(pc(state="off", at=NOW - 3 * DAY), now=NOW)
    assert all(r.status == OK for r in res.values())
    bad = run(pc(state="off", at=NOW - 3 * DAY, task={"realtime": 0}), now=NOW)["security"]
    assert bad.status == ERROR and "desk (off now)" in bad.detail


def test_a_pc_that_is_on_but_unreadable_is_an_error():
    p = pc() | {"state": "error", "error": "user name or password rejected"}
    r = run(p, pc("lab"))["each"]
    assert r.status == ERROR and r.detail == "Can't read desk: user name or password rejected"


def test_a_failing_collector_is_named():
    r = run(pc(collectors={"update": False, "dmi": False}))["each"]
    assert r.status == WARNING and "desk: no data from dmi, update" in r.detail


def test_a_missing_or_old_task_is_named_but_not_right_after_a_start():
    assert "task" in run(pc(task=None))["each"].detail and run(pc(task=None))["each"].status == WARNING
    old = pc(task={"ts": NOW - 2 * 3600})
    assert run(old)["each"].status == WARNING
    old["facts"]["boot"] = NOW - 600  # just started: the task hasn't run yet
    assert run(old)["each"].status == OK


def test_an_old_task_is_no_problem_within_an_hour_of_being_away():
    old = pc(task={"ts": NOW - 9 * 3600})
    for back, status in ((NOW, OK), (NOW - 3599, OK), (NOW - 3600, WARNING), (None, WARNING)):
        assert run(old | {"back": back})["each"].status == status
    assert run(pc(collectors={"update": False}) | {"back": NOW - 1800})["each"].status == WARNING  # only the task waits longer


def test_nothing_read_yet_is_unknown_not_fine():
    p = pc() | {"facts": None, "read_ts": None, "state": "off"}
    res = run(p)
    assert all(res[k].status == OK and res[k].unknown for k in ("updates", "hardware", "security", "support", "stability"))


# ---- updates ----------------------------------------------------------------------------------------------------
def test_security_update_waiting_a_week():
    late = pc(at=LATER, updates={"pending": [security_update(8, LATER)]})
    r = run(late, now=LATER)["updates"]
    assert r.status == WARNING and "1 security update waiting 8 days" in r.detail
    assert "next updates 9 Feb 2027" in r.detail
    fresh = pc(at=LATER, updates={"pending": [security_update(6, LATER)]})
    assert run(fresh, now=LATER)["updates"].status == OK


def test_the_quiet_days_raise_nothing_new_and_leave_an_open_to_do_as_it_is(cfg):
    rt = Runtime.create(cfg)
    th = {d.id: Thresholds(d.warn, d.error) for d in CHECKS}

    def listed(at, **over):
        r = todo.apply(rt.db, cfg.site, WindowsModule(), th, [run(pc(at=at, **over), now=at)["updates"]], at)[0]
        return r, [t["item"] for t in todo.open_items(rt.db, cfg.site)]

    late = {"updates": {"pending": [security_update(38)], "installed": NOW - 40 * DAY}}
    r, items = listed(NOW, **late)
    assert r.status == OK and "Patch Tuesday" in r.detail and items == []
    _, items = listed(LATER, **late)
    assert "nothing installed" in items[0]
    r, items = listed(NOW + 28 * DAY, **late)  # Fri 12 Feb, three days after the next Patch Tuesday
    assert r.status == WARNING and "not read" not in r.detail and "nothing installed" in items[0]
    r, items = listed(NOW + 28 * DAY, updates={"pending": [], "installed": NOW + 27 * DAY})
    assert r.status == OK and items == []


@pytest.mark.parametrize("update, counts", [
    ({"category": "Critical Updates"}, True),
    ({"category": "Updates", "severity": "Important", "title": "x"}, True),
    # Windows names the categories in its own language: the monthly update is known by the build in its title
    ({"category": "Ενημερώσεις ασφαλείας"}, True),
    ({"category": "Definition Updates", "title": "Security Intelligence Update KB0000001"}, False),
    ({"category": "Drivers", "title": "Example driver 1.2"}, False),
])
def test_which_updates_count(update, counts):
    r = run(pc(at=LATER, updates={"pending": [security_update(20, LATER, **update)]}), now=LATER)["updates"]
    assert (r.status == WARNING) == counts


def test_reboot_needed_shows_at_once_also_after_a_patch_tuesday():
    r = run(pc(task={"reboot": ["windows_update"]}))["updates"]
    assert r.status == WARNING and "desk: reboot needed" in r.detail


def test_a_reboot_in_the_quiet_days_does_not_start_the_clocks(cfg):
    rt = Runtime.create(cfg)
    th = {d.id: Thresholds(d.warn, d.error) for d in CHECKS}

    def item(at):
        desk = pc(at=at, task={"reboot": ["windows_update"]})
        lab = pc("lab", at=at, updates={"pending": [security_update(38, at)], "installed": at - 40 * DAY})
        todo.apply(rt.db, cfg.site, WindowsModule(), th, [run(desk, lab, now=at)["updates"]], at)
        (row,) = todo.open_items(rt.db, cfg.site)
        return row["item"]

    for at in (NOW, NOW + 3600):
        assert "desk: reboot needed" in item(at) and "lab" not in item(at)
    assert "lab: 1 security update" in item(LATER) and "nothing installed" in item(LATER)
    assert "lab: 1 security update" in item(NOW + 28 * DAY)  # open since before these quiet days


def test_unread_updates_are_unknown():
    r = run(pc(updates=None))["updates"]
    assert r.status == OK and r.unknown and "desk" in r.detail


def test_a_pc_never_read_for_updates_does_not_keep_anothers_to_do_open():
    r = run(pc(), pc("lab", updates=None))["updates"]
    assert r.status == OK and not r.unknown and "not read: lab" in r.detail


def test_a_running_first_update_search_is_no_problem_right_after_a_start():
    p = pc(collectors={"update": False}, boot=NOW - 600)
    assert run(p)["each"].status == OK
    p["facts"]["boot"] = NOW - 7200
    assert run(p)["each"].status == WARNING


def test_clocks_of_a_pc_that_is_off_stand_still():
    p = pc(at=LATER, state="off", updates={"pending": [security_update(2, LATER)]})
    assert run(p, now=LATER + 60 * DAY)["updates"].status == OK


def test_a_pc_read_in_the_quiet_days_and_then_off_does_not_stay_calm():
    p = pc(state="off", updates={"pending": [security_update(38)]})
    assert run(p, now=LATER)["updates"].status == WARNING


# ---- hardware ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("over, status, word", [
    ({"drives": [{"id": "0", "model": "Example SSD", "size": 1, "status": "Pred Fail"}]}, ERROR, "Example SSD: Pred Fail"),
    ({"drives": [{"id": "0", "model": "", "size": 1, "status": "Degraded"}]}, ERROR, "disk 0: Degraded"),
    ({"drives": [{"id": "0", "model": "", "size": 1, "status": "Unknown"}]}, OK, ""),
    ({"task": {"whea": 2}}, WARNING, "2 hardware errors"),
    ({"task": {"power": 1}}, WARNING, "1 unexpected shutdown"),
    ({"volumes": [{"volume": "C:", "size": 100, "free": 14, "bitlocker": "on"}]}, WARNING, "C: 86 % full"),
    ({"volumes": [{"volume": "C:", "size": 100, "free": 4, "bitlocker": "on"}]}, ERROR, "C: 96 % full"),
    ({"task": {"disks": [{"disk": "0", "model": "S", "wear": 80, "temp": None}]}}, WARNING, "S: 80 % worn"),
    ({"task": {"disks": [{"disk": "0", "model": "S", "wear": 95, "temp": None}]}}, ERROR, "S: 95 % worn"),
    ({"task": {"disks": [{"disk": "0", "model": "S", "wear": 1, "temp": 60}]}}, WARNING, "S: 60 °C"),
    ({"task": {"disks": [{"disk": "0", "model": "S", "wear": None, "temp": None}]}}, OK, ""),
])
def test_hardware(over, status, word):
    r = run(pc(**over))["hardware"]
    assert r.status == status and word in r.detail


def test_events_of_the_last_day_are_over_a_day_later():
    """A PC switched off after a blue screen: the 24 hours pass, while a failing disk stays a failing disk."""
    p = pc(state="off", at=NOW - 2 * DAY, task={"bsod": 1, "whea": 1, "logins": 50, "crashes": {"a.exe": 9}})
    res = run(p, now=NOW)
    assert [res[k].status for k in ("stability", "hardware", "security")] == [OK, OK, OK]


def test_the_day_counts_from_when_the_task_wrote_not_from_the_reading():
    p = pc(task={"bsod": 1, "ts": NOW - 5 * DAY})
    assert run(p)["stability"].status == OK


def test_a_count_kept_from_a_failed_part_of_the_task_still_ages():
    was = pc(task={"whea": 2})["facts"]
    for later, status in ((3600, WARNING), (2 * DAY, OK)):
        new = pc(at=NOW + later, task={"whea": None, "power": None, "failed": ["hardware_events"]})
        new["facts"] = carry(was, new["facts"])
        assert run(new, now=NOW + later)["hardware"].status == status


# ---- security ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("over, status, word", [
    ({"task": {"realtime": 0}}, ERROR, "real-time protection is off"),
    ({"task": {"realtime": 0, "mode": "Passive"}}, ERROR, "(Defender: Passive)"),
    ({"task": {"threats_active": 1}}, ERROR, "threat found"),
    ({"task": {"threats_new": 2}}, ERROR, "2 threats found"),
    ({"task": {"signatures": NOW - 4 * DAY}}, WARNING, "signatures 4 days old"),
    ({"task": {"firewall": {"Public": 0, "Private": 1}}}, WARNING, "firewall off (Public)"),
    ({"license": "invalid_license"}, WARNING, "Windows not activated"),
    ({"license": ""}, OK, ""),
    ({"task": {"secure_boot": 0}}, WARNING, "Secure Boot off"),
    ({"task": {"tpm_present": 0, "tpm_ready": 0}}, WARNING, "no TPM"),
    ({"task": {"tpm_ready": 0}}, WARNING, "TPM not ready"),
    ({"task": {"smb1": 1}}, WARNING, "SMBv1 on"),
    ({"task": {"uac": 0}}, WARNING, "UAC off"),
    ({"task": {"logins": 10}}, WARNING, "10 failed logins"),
    ({"task": {"logins": 9}}, OK, ""),
    ({"task": {"rdp": 1}}, OK, ""),  # shown on the card, no alarm
])
def test_security(over, status, word):
    r = run(pc(**over))["security"]
    assert r.status == status and word in r.detail


@pytest.mark.parametrize("volume, state, status", [("C:", "off", WARNING), ("C:", "suspended", WARNING), ("C:", "on", OK),
                                                   ("C:", "encrypting", OK), ("C:", "unknown", OK), ("D:", "off", OK)])
def test_bitlocker_on_the_system_drive(volume, state, status):
    r = run(pc(volumes=[{"volume": volume, "size": 100, "free": 90, "bitlocker": state}]))["security"]
    assert r.status == status


def test_what_was_not_read_is_said_not_guessed():
    r = run(pc(task=None))["security"]
    assert r.status == OK and "not read: desk" in r.detail


# ---- support ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("build, days_before_end, status", [("26200", 61, OK), ("26200", 60, WARNING), ("26200", 0, WARNING),
                                                            ("26200", -1, ERROR), ("99999", -1, OK), ("19045", -1, OK)])
def test_end_of_support(build, days_before_end, status):
    from datetime import datetime, timezone
    end = datetime(2027, 10, 12, 12, tzinfo=timezone.utc).timestamp()
    now = end - days_before_end * DAY
    r = run(pc(at=now, os={"build": build}), now=now)["support"]
    assert r.status == status
    if build == "99999":
        assert "release unknown" in r.detail
    elif status:
        assert "25H2" in r.detail and "12 Oct 2027" in r.detail


# ---- stability --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("task, status, word", [
    ({"bsod": 1}, ERROR, "1 blue screen"),
    ({"crashes": {"a.exe": 3, "b.exe": 2}}, WARNING, "a.exe crashed 3 times"),
    ({"crashes": {"a.exe": 2}}, OK, ""),
    ({"devices": [{"name": "Example Adapter", "code": "28"}]}, WARNING, "Example Adapter (code 28)"),
    ({"devices": [{"name": "Example Adapter", "code": "22"}]}, OK, ""),  # switched off by the user on purpose
])
def test_stability(task, status, word):
    r = run(pc(task=task))["stability"]
    assert r.status == status and word in r.detail


# ---- services and seen --------------------------------------------------------------------------------------------
def test_a_service_stopped_over_five_minutes():
    p = pc(services={"Example": "stopped"})
    p["down"] = {"Example": NOW - 299}
    r = run(p)["services"]
    assert r.status == OK and r.detail == "not running, for less than 5 minutes: desk Example"
    p["down"] = {"Example": NOW - 300}
    r = run(p)["services"]
    assert r.status == WARNING and "desk: Example stopped" in r.detail
    assert run(p | {"state": "off"})["services"].status == OK  # only while the PC is on


def test_running_services_are_counted():
    assert run(pc(services={"a": "running", "b": "running"}))["services"].detail == "2 services running"
    assert "no services" in run(pc())["services"].detail


def test_a_service_the_pc_does_not_list():
    p = pc(services={"Exmaple": ""})
    p["down"] = {"Exmaple": NOW - 900}
    assert "Exmaple not found" in run(p)["services"].detail


def test_not_seen_for_two_weeks():
    p = pc(state="off", at=NOW - 13 * DAY)
    assert run(p)["seen"].status == OK
    p = pc(state="off", at=NOW - 15 * DAY)
    r = run(p, pc("lab"))["seen"]
    assert r.status == WARNING and "desk not seen for 15 days" in r.detail and "lab" not in r.detail
    never = pc() | {"facts": None, "read_ts": None, "since": NOW - 15 * DAY, "state": "off"}
    assert run(never)["seen"].status == WARNING


def test_the_worst_comes_first():
    r = run(pc("a", task={"smb1": 1}), pc("b", task={"realtime": 0}))["security"]
    assert r.status == ERROR and r.detail.index("b: ") < r.detail.index("a: ")
