"""Windows module: the pages (Add PC, its commands and Test, the cards), History and the Map."""

import asyncio
import json
import time

import pytest

from homewatch import grafana, runbooks, topology
from homewatch.modules import OK
from homewatch.modules.registry import MODULES
from homewatch.modules.windows import plugin as win
from homewatch.modules.windows.plugin import WindowsModule

from .test_web import client, csrf, setup_admin  # noqa: F401 - the fixture
from .windows_pc import METRICS, PC

SECRET = "correct horse battery"


@pytest.fixture
def pc(tmp_path):
    p = PC(tmp_path)
    yield p
    p.close()


@pytest.fixture
def web(client, monkeypatch):  # noqa: F811
    monkeypatch.setitem(MODULES, "windows", WindowsModule())
    client.tok = setup_admin(client)
    client.rt.db.set("home.url", "https://192.0.2.10:5443")
    return client


def form(web, p, **over):
    return {"csrf": web.tok, "name": "desk", "host": "127.0.0.1", "port": str(p.port), "username": "homewatch",
            "password": SECRET, "enabled": "on", "services": "", "addr": "", "hw_ip": "192.0.2.10",
            "hw_url": "https://192.0.2.10:5443"} | over


def read(web):
    return web.post("/modules/windows/refresh", data={"csrf": web.tok})


def test_the_module_page_leads_to_add_pc(web):
    r = web.get("/modules/windows")
    assert 'href="/modules/windows/pc"' in r.text and "Add PC" in r.text and "<button>Connect</button>" not in r.text
    r = web.get("/modules/windows/pc")
    assert r.status_code == 200 and "HASS.Agent" in r.text and 'value="9182"' in r.text
    assert 'value="192.0.2.10"' in r.text and 'value="https://192.0.2.10:5443"' in r.text  # from homeWatch's own address


def test_a_new_pc_gets_a_made_up_password(web):
    import re

    pick = lambda: re.search(r'name="password"[^>]*value="([^"]+)"', web.get("/modules/windows/pc").text)[1]  # noqa: E731
    assert len(pick()) >= 20 and pick() != pick()


def test_commands_are_filled_in_and_escaped(web, pc):
    r = web.post("/modules/windows/pc/commands", data=form(web, pc))
    assert r.status_code == 200 and "LISTEN_PORT=&#34;" + str(pc.port) in r.text and "REMOTE_ADDR=&#34;192.0.2.10" in r.text
    assert "https://192.0.2.10:5443/static/windows/homewatch-task.ps1" in r.text and SECRET not in r.text
    r = web.post("/modules/windows/pc/commands", data=form(web, pc, username="x'; calc #"))
    assert "User name" in r.text and "calc" not in r.text and "msiexec" not in r.text


def test_test_then_save_then_see_the_card(web, pc):
    r = web.post("/modules/windows/pc/test", data=form(web, pc, services="Spooler"))
    assert "Windows 11 Pro 25H2 (26200.10253)" in r.text and "Spooler" in r.text and SECRET not in r.text
    assert not MODULES["windows"].configured(web.rt)
    r = web.post("/modules/windows/pc", data=form(web, pc))
    assert r.url.path == "/modules/windows" and "desk" in r.text and "Trusted certificates" in r.text
    read(web)
    r = web.get("/modules/windows")
    for text in ("Example &#34;Systems&#34; Mini 100", "PC-SERIAL-EXAMPLE", "1.07", "26200.10253", "25H2", "12 Oct 2027",
                 "Example SSD 1TB", "932 GB", "09 Oct 2025", "3 %", "41 °C", "Remote Desktop"):
        assert text in r.text, text
    assert "Default string" not in r.text and "Not Specified" not in r.text and SECRET not in r.text


def test_a_failed_update_collector_may_only_be_searching(web, pc):
    pc.text = METRICS.replace('collector_success{collector="update"} 1', 'collector_success{collector="update"} 0')
    r = web.post("/modules/windows/pc/test", data=form(web, pc))
    assert "wait a few minutes and test again" in r.text and "most likely a missing right" not in r.text


def test_a_pc_that_does_not_answer_gets_a_check_to_run_on_it(web, pc, monkeypatch):
    async def silent(host, port):
        raise win.Off

    r = web.post("/modules/windows/pc/test", data=form(web, pc, password="wrong password 1"))
    assert "rejected" in r.text and "Get-Service" not in r.text  # it answers: nothing to look for there
    monkeypatch.setattr(win, "reach", silent)
    r = web.post("/modules/windows/pc/test", data=form(web, pc))
    assert "it is off or has another address, windows_exporter may have stopped" in r.text.replace("&#39;", "'")
    assert "If the PC is on" in r.text and "(Get-Service windows_exporter).Status; Get-WinEvent" in r.text
    monkeypatch.undo()


def test_a_closed_port_gets_the_check_too(web, pc):
    pc.close()
    r = web.post("/modules/windows/pc/test", data=form(web, pc))
    assert "port is closed" in r.text and "Get-WinEvent" in r.text


def test_a_refused_save_keeps_what_was_typed(web, pc):
    r = web.post("/modules/windows/pc", data=form(web, pc, password="wrong password 1", services="Example service"))
    assert "Nothing saved: user name or password rejected" in r.text
    assert 'value="desk"' in r.text and "Example service" in r.text and 'value="wrong password 1"' in r.text
    assert web.rt.db.get("module.windows") is None


def test_edit_and_remove(web, pc):
    web.post("/modules/windows/pc", data=form(web, pc))
    r = web.get("/modules/windows/pc", params={"addr": pc.address})
    assert 'value="desk"' in r.text and SECRET not in r.text
    r = web.post("/modules/windows/pc/commands", data=form(web, pc, addr=pc.address, password=""))
    assert "msiexec" in r.text  # the saved password is used, as its hash
    web.post("/modules/windows/pc", data=form(web, pc, addr=pc.address, password="", name="desk two"))
    assert web.rt.db.get("module.windows")["pcs"][0]["name"] == "desk two"
    assert web.get("/modules/windows/pc", params={"addr": "10.0.0.9:1"}).url.path == "/modules/windows"
    r = web.post("/modules/windows/pc/remove", data={"csrf": web.tok, "addr": pc.address})
    assert "Removed" in r.text and web.rt.db.get("module.windows") is None


def test_the_system_page_lists_no_connection_while_every_pc_is_paused(web, pc):
    web.post("/modules/windows/pc", data=form(web, pc))
    listed = "<td>Windows PCs</td><td>HTTPS, certificate pinned</td>"
    assert listed in "".join(x.strip() for x in web.get("/system").text.splitlines())
    web.post("/modules/windows/pc", data=form(web, pc, addr=pc.address, password="", enabled=""))
    r = web.get("/system")
    assert r.status_code == 200 and "Connections to devices" not in r.text and "Plain HTTP" not in r.text


def test_the_read_every_box_saves_without_reading(web, pc):
    web.post("/modules/windows/pc", data=form(web, pc))
    n = len(pc.seen)
    r = web.post("/modules/windows", data={"csrf": web.tok, "enabled": "on", "every_min": "10"})
    assert "Saved" in r.text and len(pc.seen) == n
    assert web.rt.db.get("module.windows")["every_min"] == 10 and web.rt.db.get("module.windows")["pcs"]


def test_forms_need_their_token_and_an_admin(web, pc):
    for path in ("pc", "pc/commands", "pc/test", "pc/remove"):
        web.post(f"/modules/windows/{path}", data=form(web, pc, csrf="x"))
    assert web.rt.db.get("module.windows") is None and pc.seen == []
    web.cookies.clear()
    assert web.get("/modules/windows/pc").url.path == "/login"


def test_history_shows_updates(web):
    now = time.time()
    web.rt.db.run("INSERT INTO events(site,ts,module,device,kind,detail,exact,seen) VALUES(?,?,?,?,?,?,?,?)",
                  (web.rt.cfg.site, now - 60, "windows", "desk", "update", "BIOS 1.07 → 1.09", 0, now))
    web.rt.db.run("INSERT INTO events(site,ts,module,device,kind,detail,exact,seen) VALUES(?,?,?,?,?,?,?,?)",
                  (web.rt.cfg.site, now - 60, "mikrotik", "sw", "reboot", "sw restarted", 1, now))
    r = web.get("/history")
    assert "BIOS 1.07 → 1.09" in r.text and "desk" in r.text and "sw restarted" not in r.text
    assert "BIOS 1.07 → 1.09" in web.get("/history?module=windows").text
    assert "BIOS 1.07 → 1.09" not in web.get("/history?module=docker").text
    assert "BIOS 1.07 → 1.09" not in web.get("/history?level=2").text  # problems only


def test_a_pc_that_is_off_is_grey_on_the_map(web, pc, monkeypatch):
    web.post("/modules/windows/pc", data=form(web, pc))
    read(web)
    rt = web.rt
    assert topology.roles(rt)["127.0.0.1"] == "Windows PC"

    async def off(host, port):
        raise win.Off

    monkeypatch.setattr(win, "reach", off)
    read(web)
    nodes = {"sw": {"kind": "switch", "name": "sw", "parent": "", "via": ""},
             "mac:aa": {"kind": "device", "name": "desk", "ip": "127.0.0.1", "parent": "sw", "via": "wired", "offline": True,
                        "last_seen": 1.0},
             "mac:bb": {"kind": "device", "name": "tv", "ip": "127.0.0.9", "parent": "sw", "via": "wired", "offline": True,
                        "last_seen": 1.0}}
    topology.may_be_off(rt, nodes)
    assert nodes["mac:aa"].get("resting") is True and "resting" not in nodes["mac:bb"]
    rt.db.set("topology.map", nodes)
    html = web.get("/map").text
    assert 'k-device resting"' in html and 'k-device off"' in html


def test_nothing_of_the_pcs_identity_is_published(web, pc):
    """Serial number and UUID are on the PC's card only: not in the API nor in what goes to Home Assistant."""
    web.post("/modules/windows/pc", data=form(web, pc))
    read(web)
    m = MODULES["windows"]
    assert "PC-SERIAL-EXAMPLE" in json.dumps(m.kept)
    said = json.dumps([r.detail for r in m.check(m.load(web.rt), {d.id: win_threshold(d) for d in m.checks}, m.snap, time.time())])
    assert "PC-SERIAL-EXAMPLE" not in said and "00000000-1111" not in said


def win_threshold(d):
    from homewatch.modules import Thresholds

    return Thresholds(d.warn, d.error)


def test_a_whole_check_run(web, pc, monkeypatch):
    """Through the engine: the Status tile, an update under To do, the metrics written and Home Assistant's sensor."""
    from homewatch import todo

    wrote = []

    async def write(lines):
        wrote.extend(lines)

    async def query(q, at=None):
        return []

    monkeypatch.setattr(web.rt.metrics, "write", write)
    monkeypatch.setattr(web.rt.metrics, "query", query)
    pc.text = METRICS.replace('homewatch_reboot_required{reason="windows_update"} 0', 'homewatch_reboot_required{reason="windows_update"} 1')
    web.post("/modules/windows/pc", data=form(web, pc))
    asyncio.run(web.rt.run_checks(time.time(), only={"windows"}))
    mine = {r.key: r for r in web.rt.results if r.key.startswith("windows.")}
    assert mine["windows.api"].status == OK and mine["windows.updates"].status == OK
    assert mine["windows.updates"].detail.startswith("To do: desk: reboot needed")
    assert [t["check_key"] for t in todo.open_items(web.rt.db, web.rt.cfg.site)] == ["windows.updates"]
    assert any(x.startswith("hw_windows_pc,pc=desk") for x in wrote)
    assert "Windows PCs" in web.get("/").text
    assert "PC-SERIAL-EXAMPLE" not in "".join(wrote) + web.get("/").text


def test_help_knows_the_module_and_every_check_has_a_runbook(web):
    assert "Windows PCs" in web.get("/help").text and "Windows PCs" in web.get("/modules").text
    assert all(runbooks.DEFAULTS.get(f"windows.{c.id}") for c in MODULES["windows"].checks)


def test_the_grafana_dashboard():
    d = grafana.BUILDERS["windows"]()
    assert d["uid"] == "hw-windows" and d["title"] == "Windows"
    asked = " ".join(t["expr"] for p in d["panels"] for t in p.get("targets", []))
    for metric in ("cpu_percent", "memory_used_bytes", "hw_windows_disk_used_bytes", "duration_over_time(hw_windows_pc_online"):
        assert metric in asked, metric
    assert {p["type"] for p in d["panels"]} == {"timeseries"}  # graphs only
