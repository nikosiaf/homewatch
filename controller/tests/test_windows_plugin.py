"""Windows module: reading PCs over pinned HTTPS, keeping results while they are off, change events, metrics."""

import asyncio
import contextlib
import errno
import json
import re

import httpx
import pytest
from homewatch import versions
from homewatch.modules import ERROR, OK, WARNING
from homewatch.modules.registry import MODULES
from homewatch.modules.windows import plugin as win
from homewatch.modules.windows.plugin import WindowsModule
from homewatch.runtime import Runtime

from .windows_pc import METRICS, PC

NOW = 1_800_000_000.0  # just after the fixture's timestamps
SERIAL, UUID = "PC-SERIAL-EXAMPLE", "00000000-1111-2222-3333-444444444444"


@pytest.fixture
def pc(tmp_path):
    p = PC(tmp_path)
    yield p
    p.close()


@pytest.fixture
def rt(cfg, monkeypatch):
    r = Runtime.create(cfg)
    m = WindowsModule()
    monkeypatch.setitem(MODULES, "windows", m)
    r.win = m

    async def no_store(q, at=None):
        return []

    monkeypatch.setattr(r.metrics, "query", no_store)
    return r


class User:
    username = "admin"


def form(p, **over):
    return {"name": "desk", "host": "127.0.0.1", "port": str(p.port), "username": "homewatch",
            "password": "correct horse battery", "enabled": "on", "services": "", "addr": ""} | over


def add(rt, p, **over):
    err = asyncio.run(rt.win.save_pc(rt, form(p, **over), User))
    assert not err, err


def run(rt, now=NOW, fresh=True):
    m = rt.win
    if fresh:
        m.reread()
    from homewatch.engine import thresholds

    s = m.load(rt)
    res = m.evaluate(s, thresholds(rt.db, rt.cfg.site, m.id, m.checks), asyncio.run(m.readings(rt, s, now)))
    if m.observed(res):
        rt.record_device_events(m, now)
    return {r.key.split(".")[1]: r for r in res}


def off(monkeypatch, *addresses):
    real = win.reach

    async def reach(host, port):
        if not addresses or f"{host}:{port}" in addresses:
            raise win.Off
        await real(host, port)

    monkeypatch.setattr(win, "reach", reach)


def events(rt):
    return [(e["device"], e["kind"], e["detail"]) for e in rt.db.all("SELECT * FROM events ORDER BY id")]


def test_starts_off_and_a_first_pc_switches_it_on(rt, pc):
    m = rt.win
    assert not m.configured(rt) and not m.enabled(m.load(rt))
    add(rt, pc)
    assert m.enabled(m.load(rt))
    saved = rt.db.get("module.windows")
    assert saved["pcs"] == [{"name": "desk", "host": "127.0.0.1", "port": pc.port, "username": "homewatch",
                             "enabled": True, "services": []}]
    assert "correct horse" not in json.dumps(saved)
    res = run(rt)
    assert res["api"].status == OK and "1 PC on" in res["api"].detail
    assert rt.win.transport(rt) == ("HTTPS, certificate pinned", True)


def test_nothing_is_saved_when_the_pc_cannot_be_read(rt, pc, monkeypatch):
    for over, word in (({"password": "wrong password 1"}, "rejected"), ({"password": ""}, "password"),
                       ({"host": "desk.lan"}, "IP address"), ({"port": "0"}, "Port"), ({"name": ""}, "Name")):
        assert word in asyncio.run(rt.win.save_pc(rt, form(pc, **over), User))
    pc.close()
    assert "port is closed" in asyncio.run(rt.win.save_pc(rt, form(pc), User))
    off(monkeypatch)
    assert "off" in asyncio.run(rt.win.save_pc(rt, form(pc), User))
    assert not rt.win.configured(rt) and not rt.win.pins(rt) and not rt.secrets.has(rt.win.secret_key)


def test_a_service_that_is_no_exporter_is_refused(rt, pc):
    pc.text = "hello"
    assert "windows_exporter" in asyncio.run(rt.win.save_pc(rt, form(pc), User))


def test_the_password_is_never_sent_to_another_certificate(rt, pc):
    add(rt, pc)
    other = pc.again()
    try:
        res = run(rt)
        assert res["api"].status == ERROR and "certificate changed" in res["api"].detail
        assert other.seen == []  # refused before anything was sent
        (row,) = rt.win.cert_rows(rt)
        assert row["new_fp"] and row["new_fp"] != row["fp"]
        assert rt.win.trust_certificate(rt, pc.address, row["new_fp"], User) == ""
        assert run(rt)["api"].status == OK
    finally:
        other.close()


def test_an_imported_address_gets_no_password(rt, pc, tmp_path):
    add(rt, pc)
    thief = PC(tmp_path)
    try:
        s = rt.db.get("module.windows")
        s["pcs"][0]["port"] = thief.port
        rt.db.set("module.windows", s)
        res = run(rt)
        assert res["api"].status == ERROR and "no password" in res["api"].detail
        assert thief.seen == []
    finally:
        thief.close()


def test_a_pc_that_goes_off_keeps_its_result_also_after_a_restart(rt, pc, monkeypatch):
    pc.text = METRICS.replace("homewatch_smb1_enabled 0", "homewatch_smb1_enabled 1")
    add(rt, pc)
    assert run(rt)["security"].status == WARNING
    off(monkeypatch)
    res = run(rt, NOW + 600)
    assert res["api"].status == OK and res["each"].status == OK and res["seen"].status == OK
    assert res["security"].status == WARNING and "desk (off now)" in res["security"].detail
    fresh = WindowsModule()  # homeWatch restarted
    rt.win = fresh
    monkeypatch.setitem(MODULES, "windows", fresh)
    res = run(rt, NOW + 1200)
    assert res["security"].status == WARNING and "SMBv1 on" in res["security"].detail
    (row,) = fresh.page_ctx(rt)["pcs"]
    assert row["state"] == "off" and row["model"] == 'Example "Systems" Mini 100' and row["seen"] == NOW


def test_one_unreadable_pc_does_not_hide_the_others(rt, pc, tmp_path):
    add(rt, pc)
    second = PC(tmp_path)
    add(rt, second, name="lab")
    second.close()
    res = run(rt)
    assert res["api"].status == OK
    assert res["each"].status == ERROR and "lab: the port is closed" in res["each"].detail


def test_change_events_for_windows_and_the_bios(rt, pc, monkeypatch):
    add(rt, pc)
    run(rt)
    assert events(rt) == []  # the first reading only remembers
    pc.text = METRICS.replace('revision="10253"', 'revision="10400"').replace('bios_version="1.07"', 'bios_version="1.09"')
    run(rt, NOW + 300)
    assert events(rt) == [("desk", "update", "Windows 26200.10253 → 26200.10400"), ("desk", "update", "BIOS 1.07 → 1.09")]
    run(rt, NOW + 600)
    assert len(events(rt)) == 2
    pc.text = pc.text.replace("windows_dmi_info", "windows_dmi_gone")  # not read now: no change
    run(rt, NOW + 900)
    pc.text = METRICS.replace('revision="10253"', 'revision="10400"').replace('bios_version="1.07"', 'bios_version="1.10"')
    run(rt, NOW + 1200)
    assert events(rt)[2:] == [("desk", "update", "BIOS 1.09 → 1.10")]


def test_a_stopped_service_counts_from_when_it_was_seen_but_not_across_a_start(rt, pc):
    pc.text = METRICS.replace("windows_system_boot_time_timestamp 1.7999e+09", f"windows_system_boot_time_timestamp {NOW - 9000}")
    add(rt, pc, services="HASS.Agent\nSpooler")
    assert run(rt)["services"].status == OK
    r = run(rt, NOW + 300)["services"]
    assert r.status == WARNING and r.detail == "desk: Spooler stopped"
    pc.text = pc.text.replace(f"{NOW - 9000}", f"{NOW + 500}")  # restarted: five minutes from there
    assert run(rt, NOW + 600)["services"].status == OK
    assert run(rt, NOW + 900)["services"].status == WARNING
    pc.text = pc.text.replace('service="Spooler",state="running"} 0', 'service="Spooler",state="running"} 1') \
        .replace('service="Spooler",state="stopped"} 1', 'service="Spooler",state="stopped"} 0')
    assert run(rt, NOW + 1200)["services"].status == OK


def test_metrics_for_grafana_without_serial_or_uuid(rt, pc, monkeypatch):
    add(rt, pc)
    run(rt)
    pc.text = METRICS.replace('mode="idle"} 900', 'mode="idle"} 975').replace('mode="user"} 60', 'mode="user"} 85')
    run(rt, NOW + 300)
    out = rt.win.series("home")
    (one,) = [x for x in out if x.startswith("hw_windows_pc,")]
    assert "pc=desk" in one and "online=1.0" in one and "cpu_percent=25.0" in one
    assert "memory_used_bytes=24000000000.0" in one and "memory_total_bytes=32000000000.0" in one
    (disk,) = [x for x in out if x.startswith("hw_windows_disk,")]
    assert "volume=C:" in disk and "used_bytes=600000000000.0" in disk and "total_bytes=1000000000000.0" in disk
    assert SERIAL not in "".join(out) and UUID not in "".join(out)
    off(monkeypatch)
    run(rt, NOW + 600)
    (one,) = rt.win.series("home")
    assert "online=0.0" in one and "cpu_percent" not in one


def test_no_processor_use_across_a_restart(rt, pc):
    add(rt, pc)
    run(rt)
    pc.text = METRICS.replace("windows_system_boot_time_timestamp 1.7999e+09", "windows_system_boot_time_timestamp 1.79999e+09") \
        .replace('mode="idle"} 900', 'mode="idle"} 4500')
    run(rt, NOW + 300)
    assert rt.win.snap["pcs"][0]["cpu"] is None
    pc.text = pc.text.replace('mode="idle"} 4500', 'mode="idle"} 4575').replace('mode="user"} 60', 'mode="user"} 85')
    run(rt, NOW + 600)
    assert rt.win.snap["pcs"][0]["cpu"] == 25.0


def test_serial_and_uuid_stay_inside(rt, pc):
    add(rt, pc)
    res = run(rt)
    assert SERIAL in rt.db.one("SELECT state FROM device_state WHERE module='windows'")["state"]  # for the card
    exported = versions.to_yaml(rt.db)
    said = " ".join(r.detail for r in res.values())
    assert "windows" in exported
    for secret in (SERIAL, UUID, "BOARD-SERIAL-EXAMPLE"):
        assert secret not in exported and secret not in said


def test_online_time_comes_from_the_history_store(rt, pc, monkeypatch):
    add(rt, pc)
    asked = []

    async def query(q, at=None):
        asked.append(q)
        return [({"pc": "desk"}, NOW, 12.5 if "[7d]" in q else 40.0)]

    monkeypatch.setattr(rt.metrics, "query", query)
    run(rt)
    info = dict((k, v) for part in rt.win.page_ctx(rt)["pcs"][0]["info"] for k, v, *_ in part[1])
    assert info["On in the last 7 / 30 days"] == "12.5 h / 40 h"
    assert all(f'site="{rt.cfg.site}"' in q for q in asked)

    async def broken(q, at=None):
        raise RuntimeError

    monkeypatch.setattr(rt.metrics, "query", broken)
    assert run(rt, NOW + 300)["api"].status == OK


@pytest.mark.parametrize("every_min, interval, gap", [(5, 60, "900s"), (60, 60, "10800s"), (5, 600, "1800s")])
def test_online_time_skips_gaps_longer_than_three_reads(rt, pc, monkeypatch, every_min, interval, gap):
    add(rt, pc)
    rt.db.set("module.windows", rt.db.get("module.windows") | {"every_min": every_min})
    rt.db.set("engine.timing", {"interval": interval})
    asked = []

    async def query(q, at=None):
        asked.append(q)
        return []

    monkeypatch.setattr(rt.metrics, "query", query)
    run(rt)
    assert len(asked) == 2 and all(f", {gap})" in q for q in asked)


def test_pausing_the_only_pc_closes_its_open_problem(rt, pc):
    pc.text = METRICS.replace("homewatch_defender_realtime_enabled 1", "homewatch_defender_realtime_enabled 0")
    add(rt, pc)

    def checked(now):
        for later in (0, 60):  # a change is confirmed by the next run
            rt.engine.apply("windows", list(run(rt, now + later).values()), now + later)
        return [i["check_key"] for i in rt.engine.open_issues()]

    assert "windows.security" in checked(NOW)
    s = rt.db.get("module.windows")
    s["pcs"][0]["enabled"] = False
    rt.db.set("module.windows", s)
    assert checked(NOW + 300) == []


def test_editing_and_moving_a_pc(rt, pc, tmp_path, monkeypatch):
    add(rt, pc)
    run(rt)
    moved = PC(tmp_path)
    try:
        e = asyncio.run(rt.win.save_pc(rt, form(moved, addr=pc.address, password=""), User))
        assert "password" in e  # the saved one belongs to the old address
        add(rt, moved, addr=pc.address, name="desk 2")
        assert [p["name"] for p in rt.win.load(rt)["pcs"]] == ["desk 2"]
        assert list(rt.win.pins(rt)) == [moved.address]
        assert list(json.loads(rt.secrets.get(rt.win.secret_key))) == [moved.address]
        assert rt.win.page_ctx(rt)["pcs"][0]["model"]  # its last reading moved along
        off(monkeypatch)  # a new name or service list doesn't need the PC to be on
        add(rt, moved, addr=moved.address, name="desk 3", password="", services="Spooler")
        assert rt.win.load(rt)["pcs"][0]["services"] == ["Spooler"]
        assert "already" in asyncio.run(rt.win.save_pc(rt, form(moved, name="other"), User))
    finally:
        moved.close()


def test_removing_pcs(rt, pc, tmp_path):
    add(rt, pc)
    second = PC(tmp_path)
    add(rt, second, name="lab")
    assert "already" in asyncio.run(rt.win.save_pc(rt, form(second, name="DESK", addr=second.address), User))
    run(rt)
    second.close()
    rt.win.remove_pc(rt, second.address, User)
    assert [p["name"] for p in rt.win.load(rt)["pcs"]] == ["desk"]
    assert list(rt.win.pins(rt)) == [pc.address] and second.address not in rt.secrets.get(rt.win.secret_key)
    rt.win.remove_pc(rt, pc.address, User)
    assert not rt.win.configured(rt) and not rt.secrets.has(rt.win.secret_key) and not rt.win.pins(rt)
    assert rt.db.one("SELECT 1 FROM device_state WHERE module='windows'") is None


def test_the_test_button_shows_every_collector(rt, pc):
    pc.text = METRICS.replace('collector_success{collector="update"} 1', 'collector_success{collector="update"} 0')
    r = asyncio.run(rt.win.test_pc(rt, form(pc, services="HASS.Agent\nnope")))
    assert r["error"] == "" and r["fingerprint"].count(":") == 31
    assert ("update", False) in r["collectors"] and ("os", True) in r["collectors"]
    assert r["services"] == [("HASS.Agent", "running"), ("nope", "")]
    assert not rt.win.configured(rt) and not rt.win.pins(rt)  # a test stores nothing
    pc.text = METRICS.replace('windows_exporter_collector_success{collector="dmi"} 1\n', "")
    r = asyncio.run(rt.win.test_pc(rt, form(pc)))
    assert ("dmi", None) in r["collectors"]  # not switched on
    assert "rejected" in asyncio.run(rt.win.test_pc(rt, form(pc, password="wrong password 1")))["error"]


@pytest.mark.parametrize("change", [
    {"pcs": "x"}, {"pcs": [1]}, {"pcs": [{"name": "a"}]}, {"every_min": 0},
    {"pcs": [{"name": "a", "host": "evil.example", "port": 1, "username": "u", "enabled": True, "services": []}]},
    {"pcs": [{"name": "a", "host": "10.0.0.5", "port": "1; x", "username": "u", "enabled": True, "services": []}]},
    {"pcs": [{"name": "a", "host": "10.0.0.5", "port": 1, "username": "u", "enabled": True, "services": "x"}]},
    {"pcs": [{"name": n, "host": "10.0.0.5", "port": 1, "username": "u", "enabled": True, "services": []} for n in "ab"]},
])
def test_imported_settings_are_held_to_the_forms_rules(change):
    assert WindowsModule().imported({"enabled": True, "every_min": 5, "pcs": []} | change)[1]


def test_a_good_import_is_taken():
    s = {"enabled": True, "every_min": 5, "pcs": [{"name": "a", "host": "10.0.0.5", "port": 9182, "username": "u",
                                                   "enabled": False, "services": ["x"]}]}
    out, err = WindowsModule().imported(s)
    assert err == "" and out["pcs"] == s["pcs"]


def test_a_paused_pc_is_not_read(rt, pc):
    add(rt, pc)
    s = rt.db.get("module.windows")
    s["pcs"][0]["enabled"] = False
    rt.db.set("module.windows", s)
    before = len(pc.seen)
    res = run(rt)
    assert len(pc.seen) == before and all(r.status == OK for r in res.values())


def test_a_changed_certificate_can_be_accepted_while_another_pc_is_on(rt, pc, tmp_path):
    add(rt, pc)
    (tmp_path / "lab").mkdir()
    second = PC(tmp_path / "lab")
    add(rt, second, name="lab")
    other = pc.again()
    try:
        assert "certificate changed" in run(rt)["each"].detail
        row = next(r for r in rt.win.cert_rows(rt) if r["host"] == pc.address)
        assert row["new_fp"] and rt.win.trust_certificate(rt, pc.address, row["new_fp"], User) == ""
        assert run(rt)["each"].status == OK
    finally:
        other.close()
        second.close()


def test_an_unreadable_pc_does_not_hide_one_that_is_off(rt, pc, tmp_path, monkeypatch):
    pc.text = METRICS.replace("homewatch_smb1_enabled 0", "homewatch_smb1_enabled 1")
    add(rt, pc)
    second = PC(tmp_path)
    add(rt, second, name="lab")
    run(rt)
    off(monkeypatch, pc.address)
    second.close()
    res = run(rt, NOW + 300)
    assert res["api"].status == OK and "lab: the port is closed" in res["each"].detail
    assert res["security"].status == WARNING and "desk (off now)" in res["security"].detail


def test_what_cannot_be_read_now_keeps_its_last_value(rt, pc):
    bad = (METRICS.replace('status="OK"} 1', 'status="OK"} 0').replace('status="Pred Fail"} 0', 'status="Pred Fail"} 1')
           .replace("homewatch_defender_realtime_enabled 1", "homewatch_defender_realtime_enabled 0"))
    pc.text = bad
    add(rt, pc, services="HASS.Agent")
    before = run(rt)
    assert before["hardware"].status == ERROR and before["security"].status == ERROR
    gone = ("windows_diskdrive_", "windows_logical_disk_", "windows_service_", "homewatch_defender_")
    text = "\n".join(x for x in bad.splitlines() if not x.startswith(gone))
    for collector in ("diskdrive", "logical_disk", "service"):
        text = text.replace(f'success{{collector="{collector}"}} 1', f'success{{collector="{collector}"}} 0')
    pc.text = text.replace('section="defender"} 1', 'section="defender"} 0') + "\n"
    res = run(rt, NOW + 300)
    assert res["hardware"].status == ERROR and "Pred Fail" in res["hardware"].detail and res["hardware"].value == 60
    assert res["security"].status == ERROR and "real-time protection is off" in res["security"].detail
    assert "not found" not in res["services"].detail and "1 service running" in res["services"].detail
    assert not [x for x in rt.win.series("home") if x.startswith("hw_windows_disk,")]
    pc.text = "\n".join(x for x in METRICS.splitlines() if not x.startswith("homewatch_")) + "\n"
    assert run(rt, NOW + 600)["security"].status == ERROR  # no textfile at all
    pc.text = METRICS
    assert run(rt, NOW + 900)["security"].status == OK


def test_a_pc_that_wakes_up_gets_the_start_grace_again(rt, pc, monkeypatch):
    add(rt, pc, services="Spooler")
    run(rt)
    with monkeypatch.context() as m:
        off(m)
        run(rt, NOW + 600)
    res = run(rt, NOW + 86400)  # the textfile and the boot time are as before the sleep
    assert res["each"].status == OK and res["services"].status == OK
    res = run(rt, NOW + 86400 + 1800)
    assert res["each"].status == OK and res["services"].status == WARNING
    assert "isn't writing" in run(rt, NOW + 86400 + 3600)["each"].detail


# ---- asleep: the PC's network side still accepts connections, the exporter doesn't answer ------------------------
FROZEN = ("handshake", "answer")  # httpx: ConnectTimeout, ReadTimeout


@pytest.fixture
def quick(monkeypatch):
    """Short timeouts, for the readings of a frozen PC only."""
    @contextlib.contextmanager
    def short():
        with monkeypatch.context() as m:
            m.setattr(win, "CONNECT_S", 0.3)
            m.setattr(win, "READ_S", 0.3)
            yield
    return short


def written(text, ts):
    """The metrics with homeWatch's task last run at ts."""
    return re.sub(r"(?m)^(homewatch_task_timestamp_seconds) .*$", rf"\1 {ts}", text)


def restart(rt, monkeypatch):
    rt.win = WindowsModule()
    monkeypatch.setitem(MODULES, "windows", rt.win)


@pytest.mark.parametrize("at", FROZEN)
def test_a_night_of_sleep_raises_nothing_and_keeps_open_issues(rt, pc, monkeypatch, quick, at):
    bad = METRICS.replace("homewatch_smb1_enabled 0", "homewatch_smb1_enabled 1")
    pc.text = written(bad, NOW)
    add(rt, pc)

    def step(now):
        res = run(rt, now)
        return res, rt.engine.apply("windows", list(res.values()), now)

    def issues():
        return [(i["id"], i["check_key"], i["resolved"]) for i in rt.db.all("SELECT * FROM issues ORDER BY id")]

    step(NOW)
    _, events = step(NOW + 300)
    assert [(e.kind, e.key) for e in events] == [("open", "windows.security")]
    before, now = issues(), NOW + 300
    for hour in range(4):  # frozen, frozen, frozen, gone, awake for one reading: the task never gets to run
        pc.sleep(at)
        with quick():
            for _ in range(3):
                now += 900
                res, events = step(now)
                assert res["api"].status == OK and res["api"].detail == "0 PCs on, 1 off" and events == []
                assert res["each"].status == OK and "desk (off now): SMBv1 on" in res["security"].detail
        if hour == 2:
            restart(rt, monkeypatch)
        with monkeypatch.context() as m:
            off(m)
            now += 900
            res, events = step(now)
            assert res["api"].detail == "0 PCs on, 1 off" and events == []
        pc.wake()
        now += 900
        res, events = step(now)
        assert res["api"].detail == "1 PC on" and res["each"].status == OK and events == []
        assert res["security"].status == WARNING
    pc.text = written(bad, now)  # up for good: the task runs again
    for _ in range(3):
        now += 900
        res, events = step(now)
        assert res["each"].status == OK and events == []
    assert issues() == before


@pytest.mark.parametrize("at", FROZEN)
def test_the_test_button_says_that_a_frozen_pc_accepts_connections(rt, pc, quick, at):
    pc.sleep(at)
    with quick():
        r = asyncio.run(rt.win.test_pc(rt, form(pc)))
        assert "accepts connections" in r["error"] and "asleep" in r["error"] and r["check"]
        assert "accepts connections" in asyncio.run(rt.win.save_pc(rt, form(pc), User))
    pc.wake()
    add(rt, pc)
    pc.sleep(at)  # and with its certificate known
    with quick():
        assert "accepts connections" in asyncio.run(rt.win.test_pc(rt, form(pc)))["error"]


def test_a_frozen_pc_without_a_pinned_certificate_is_off(rt, pc, quick):
    add(rt, pc)
    rt.win.forget_pins(rt)  # as after an import
    pc.sleep("handshake")
    with quick():
        res = run(rt)
    assert res["api"].status == OK and res["each"].status == OK
    pc.wake()
    assert run(rt, NOW + 300)["api"].detail == "1 PC on"


@pytest.mark.parametrize("number, state", [(errno.EHOSTUNREACH, "off"), (errno.ETIMEDOUT, "off"),
                                           (errno.ECONNREFUSED, "error"), (errno.ECONNRESET, "error")])
def test_a_pc_that_leaves_between_the_probe_and_the_reading(rt, pc, monkeypatch, number, state):
    add(rt, pc)

    async def get(self, url, **kw):
        try:
            raise OSError(number, "gone")
        except OSError as e:
            raise httpx.ConnectError("All connection attempts failed") from e

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    res = run(rt)
    assert res["api"].status == (OK if state == "off" else ERROR)
    if state == "off":
        assert rt.win.snap["pcs"][0]["state"] == "off"


def test_a_pc_that_answers_wrongly_is_still_an_error(rt, pc):
    add(rt, pc)
    pc.text = "hello"
    assert "not windows_exporter" in run(rt)["api"].detail
    s = json.loads(rt.secrets.get(rt.win.secret_key))
    rt.secrets.put(rt.win.secret_key, json.dumps({a: "another password" for a in s}))
    res = run(rt, NOW + 300)
    assert res["api"].status == ERROR and "rejected" in res["api"].detail
    pc.close()
    assert "port is closed" in run(rt, NOW + 600)["api"].detail


def test_the_task_warning_is_not_delayed_on_a_pc_that_stayed_on(rt, pc, monkeypatch):
    pc.text = written(METRICS, NOW)
    add(rt, pc)
    assert run(rt)["each"].status == OK
    assert run(rt, NOW + 3600)["each"].status == OK
    restart(rt, monkeypatch)  # a short stop of homeWatch changes nothing
    assert "isn't writing" in run(rt, NOW + 3900)["each"].detail


def test_a_sleep_while_homewatch_was_stopped(rt, pc, monkeypatch):
    pc.text = written(METRICS, NOW)
    add(rt, pc)
    run(rt)
    restart(rt, monkeypatch)
    later = NOW + 8 * 3600  # nobody looked for hours: it may have slept
    assert run(rt, later)["each"].status == OK
    assert "isn't writing" in run(rt, later + 3600)["each"].detail
