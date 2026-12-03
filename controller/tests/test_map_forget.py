"""1.0.15: Forget on the Map takes an offline device off it until it is seen again."""

from homewatch import topology
from tests.test_topology import T0, built
from tests.test_web import client, setup_admin  # noqa: F401 - the fixture

PHONE = "mac:CC:00:00:00:00:01"


def offline_map():
    n = built()
    n[PHONE].update(offline=True, last_seen=T0 - 86400)
    return n


def test_forgotten_device_stays_off_until_seen_again(db):
    nodes = offline_map()
    db.set("topology.map", nodes)
    db.set("topology.seen", {PHONE: {"parent": nodes[PHONE]["parent"], "via": "Wi-Fi", "name": "phone", "ip": "",
                                     "ts": T0 - 86400}})
    assert topology.forget(db, PHONE, T0) == "phone"
    assert PHONE not in db.get("topology.map") and PHONE not in db.get("topology.seen")
    forgotten = db.get(topology.FORGOTTEN)
    # still in UniFi's history, so the next build has it again, offline: left out
    seen = {}
    assert PHONE not in topology.leave_out(offline_map(), seen, forgotten, T0 + 120)
    assert PHONE in forgotten
    # back on the network: shown, and no longer forgotten
    back = built()
    assert PHONE in topology.leave_out(back, seen, forgotten, T0 + 240)
    assert forgotten == {}


def test_last_seen_after_forget_brings_it_back(db):
    forgotten = {PHONE: T0}
    later = offline_map()
    later[PHONE]["last_seen"] = T0 + 60  # online and gone again between two runs
    assert PHONE in topology.leave_out(later, {}, forgotten, T0 + 300) and forgotten == {}


def test_only_offline_devices_with_nothing_behind_them(db):
    nodes = built()
    db.set("topology.map", nodes)
    assert topology.forget(db, PHONE, T0) is None  # online
    assert topology.forget(db, "sw:core", T0) is None  # a switch
    nodes = offline_map()
    nodes["integ:Zigbee2MQTT"]["parent"] = PHONE
    db.set("topology.map", nodes)
    assert topology.forget(db, PHONE, T0) is None  # something hangs off it
    assert topology.forget(db, "mac:nope", T0) is None


def test_forget_entry_expires_when_gone_everywhere():
    forgotten = {PHONE: T0}
    nodes = built()
    del nodes[PHONE]
    topology.leave_out(nodes, {}, forgotten, T0 + 3600)
    assert forgotten == {PHONE: T0}
    topology.leave_out(nodes, {}, forgotten, T0 + topology.KEEP_SEEN + 1)
    assert forgotten == {}


def test_forget_button_on_the_map(client):  # noqa: F811
    tok = setup_admin(client)
    rt = client.rt
    rt.db.set("topology.map", offline_map())
    page = client.get("/map").text
    assert page.count('action="/map/forget"') == 1 and f'value="{PHONE}"' in page
    r = client.post("/map/forget", data={"csrf": tok, "node": PHONE})
    assert r.url.path == "/map" and "Forgot phone" in r.text
    assert PHONE not in rt.db.get("topology.map")
    assert "can be forgotten" in client.post("/map/forget", data={"csrf": tok, "node": "sw:core"}).text
    assert rt.db.one("SELECT COUNT(*) n FROM audit WHERE action='map.forget'")["n"] == 1
