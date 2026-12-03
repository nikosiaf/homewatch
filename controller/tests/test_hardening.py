"""1.0.14 hardening: homeWatch's own downtime reported after a restart, notification links that only take a real
token, and "Check now" from MQTT kept to one at a time."""

import asyncio
import time
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from homewatch import gaps, mqtt
from homewatch.modules import WARNING
from tests.test_web import client, setup_admin  # noqa: F401 - the fixture

NOW = 1_800_000_000.0


def hm(ts):
    return datetime.fromtimestamp(ts, ZoneInfo("UTC")).strftime("%H:%M")


# ---- homeWatch's own downtime ------------------------------------------------------------------------------
def test_first_start_reports_nothing(db):
    assert gaps.started(db, NOW) is None
    assert gaps.due(db, "home", NOW + 9000) is None


def test_short_stop_is_not_reported(db):
    gaps.alive(db, NOW)
    assert gaps.started(db, NOW + 240) is None  # under 5 min (an update restarts in about a minute)
    assert db.get(gaps.PENDING) is None


def test_long_gap_is_reported_once_after_settling_with_what_the_devices_did(db):
    gaps.alive(db, NOW)
    db.run("INSERT INTO events(site,ts,module,device,kind,detail,exact,seen) VALUES('home',?,?,?,?,?,1,?)",
           (NOW + 120, "proxmox", "pve", "reboot", "Proxmox host pve restarted", NOW + 400))
    db.run("INSERT INTO events(site,ts,module,device,kind,detail,exact,seen) VALUES('home',?,?,?,?,?,1,?)",
           (NOW + 100, "unifi", "AP", "client_roam", "not a kind worth naming", NOW + 400))
    gap = gaps.started(db, NOW + 900, boot=NOW + 200)
    assert gap == {"from": NOW, "to": NOW + 900, "clean": False, "boot": NOW + 200}
    assert gaps.due(db, "home", NOW + 900 + 60) is None  # devices not read yet: wait
    ev = gaps.due(db, "home", NOW + 900 + gaps.SETTLE)
    assert ev.kind == "open" and ev.key == "homewatch.gap" and ev.level == WARNING and ev.started == NOW
    assert f"from {hm(NOW)} to {hm(NOW + 900)} (15 min)" in ev.detail
    assert "did not shut down cleanly" in ev.detail
    assert f"started at {hm(NOW + 200)}" in ev.detail
    assert "Proxmox host pve restarted" in ev.detail and "not a kind worth naming" not in ev.detail
    row = db.one("SELECT * FROM events WHERE kind='monitor_gap'")
    assert row["module"] == "homewatch" and row["ts"] == NOW and "15 min" in row["detail"]
    assert gaps.due(db, "home", NOW + 9000) is None  # once


def test_clean_stop_is_named_and_an_old_boot_is_not(db):
    gaps.alive(db, NOW)
    gaps.stopped(db, NOW + 5)
    gaps.started(db, NOW + 7200, boot=NOW - 86400)
    ev = gaps.due(db, "home", NOW + 7200 + gaps.SETTLE)
    assert "stopped cleanly" in ev.detail and "started at" not in ev.detail and "(2.0 h)" in ev.detail
    assert db.get(gaps.STOPPED) is None  # the next unclean stop is not taken for a clean one


def test_threshold_follows_the_run_interval(db):
    db.set("engine.timing", {"interval": 600})
    gaps.alive(db, NOW)
    assert gaps.started(db, NOW + 1100) is None  # under 2 runs of 10 min
    assert gaps.started(db, NOW + 1300) is not None


def test_runtime_records_alive_and_sends_the_gap(client):  # noqa: F811
    setup_admin(client)
    rt = client.rt
    rt.db.set(gaps.ALIVE, time.time() - 3 * 3600)
    rt.db.set(gaps.PENDING, {"from": time.time() - 3 * 3600, "to": time.time() - 2 * gaps.SETTLE,
                             "clean": False, "boot": None})
    sent = []
    rt.notifier.dispatch = lambda events, counts, now=None: sent.extend(events)
    asyncio.run(rt.run_checks())
    assert [e.key for e in sent if e.key == "homewatch.gap"] == ["homewatch.gap"]
    assert time.time() - rt.db.get(gaps.ALIVE) < 60


# ---- notification links ----------------------------------------------------------------------------------
def test_act_page_takes_only_a_real_token(client):  # noqa: F811
    setup_admin(client)
    client.cookies.clear()
    bad = "/act/%27%3E%3Cform%20action%3Dhttps%3A%2F%2Fevil%3E%3Cinput%20name%3Dpassword%3E"
    for path in (bad, "/act/short", "/act/" + "a" * 200):
        r = client.get(path)
        assert r.status_code == 404 and "<form" not in r.text and "evil" not in r.text
        assert client.post(path).status_code == 404
    ok = client.get("/act/" + "A1_-" * 8)
    assert ok.status_code == 200 and "Yes, do it" in ok.text  # well-formed: the page shows (the POST then checks it)


# ---- MQTT "Check now" ------------------------------------------------------------------------------------
def test_mqtt_check_now_is_rate_limited():
    calls = []

    async def check_now():
        calls.append(1)

    loop = asyncio.new_event_loop()
    try:
        bridge = mqtt.Bridge(SimpleNamespace(cfg=SimpleNamespace(site="home"), check_now=check_now))
        bridge.loop = loop
        msg = SimpleNamespace(topic="homewatch/home/command", payload=b"check_now")
        for _ in range(20):  # a flood from any client of the broker
            bridge._on_message(None, None, msg)
        bridge._on_message(None, None, SimpleNamespace(topic="homewatch/home/command", payload=b"other"))
        loop.run_until_complete(asyncio.sleep(0.05))
        assert len(calls) == 1
        bridge.command_at -= mqtt.COMMAND_GAP  # later on, the next one is taken
        bridge._on_message(None, None, msg)
        loop.run_until_complete(asyncio.sleep(0.05))
        assert len(calls) == 2
    finally:
        loop.close()


def test_caddy_and_compose_hardening():
    from pathlib import Path

    deploy = Path(__file__).resolve().parents[2] / "deploy"
    caddy = (deploy / "Caddyfile").read_text()
    assert "form-action 'self'" in caddy and "base-uri 'none'" in caddy
    compose = (deploy / "docker-compose.yml").read_text()
    controller = compose.split("\n  controller:", 1)[1].split("\n  telegraf:", 1)[0]
    assert "cap_drop: [ALL]" in controller and "no-new-privileges:true" in controller
