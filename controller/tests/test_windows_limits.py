"""Windows module: what isn't checked on a PC ("Don't check"), and the limits in the module's settings."""

import asyncio
import json
import time

import pytest

from homewatch import causes, runbooks, versions
from homewatch.modules import ERROR, OK, WARNING
from homewatch.modules.windows.checks import LIMITS, SKIP
from homewatch.modules.windows.plugin import WindowsModule

from .test_web import client  # noqa: F401 - the fixture
from .test_windows_checks import DAY
from .test_windows_checks import pc as facts
from .test_windows_checks import run as checked
from .test_windows_plugin import NOW, User, add, form, off, pc, rt, run  # noqa: F401 - fixtures too
from .test_windows_web import form as webform
from .test_windows_web import read, web  # noqa: F401 - the fixture
from .windows_pc import METRICS, PC

NO_BITLOCKER = METRICS.replace('status="off",volume="C:"} 0', 'status="off",volume="C:"} 1').replace(
    'status="on",volume="C:"} 1', 'status="on",volume="C:"} 0')
SMB1 = ("homewatch_smb1_enabled 0", "homewatch_smb1_enabled 1")
C_OFF = [{"volume": "C:", "size": 100.0, "free": 50.0, "bitlocker": "off"}]
REALTIME_OFF = ("homewatch_defender_realtime_enabled 1", "homewatch_defender_realtime_enabled 0")
# one fact per item that is wrong on its own, and the words it is reported with
WRONG = {
    "bitlocker": ({"volumes": C_OFF}, "BitLocker off on C:"),
    "secure_boot": ({"task": {"secure_boot": 0}}, "Secure Boot off"),
    "tpm": ({"task": {"tpm_present": 0}}, "no TPM"),
    "uac": ({"task": {"uac": 0}}, "UAC off"),
    "smb1": ({"task": {"smb1": 1}}, "SMBv1 on"),
    "activation": ({"license": "notification"}, "Windows not activated"),
    "logins": ({"task": {"logins": 50}}, "50 failed logins"),
    "defender": ({"task": {"realtime": 0}}, "real-time protection is off"),
    "firewall": ({"task": {"firewall": {"public": 0}}}, "firewall off (public)"),
}


def everything_wrong(**more):
    task, over = {}, {}
    for change, _ in WRONG.values():
        task |= change.get("task", {})
        over |= {k: v for k, v in change.items() if k != "task"}
    return facts(task=task, **over) | more


def apply(rt, now, **kw):
    return rt.engine.apply("windows", list(run(rt, now, **kw).values()), now)


def edit(rt, p, **over):
    add(rt, p, addr=p.address, password="", **over)


def security_issues(rt):
    return rt.db.all("SELECT * FROM issues WHERE check_key='windows.security' ORDER BY id")


# ---- what isn't checked -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("item", list(SKIP))
def test_each_item_hides_itself_and_nothing_else(item):
    r = checked(everything_wrong(skip=[item]))["security"]
    for other, (_, words) in WRONG.items():
        assert (words in r.detail) == (other != item), other


def test_every_item_can_be_left_out():
    assert set(SKIP) == set(WRONG)
    assert checked(everything_wrong(skip=list(SKIP)))["security"].status == OK


def test_defender_covers_its_signatures_and_threats_and_not_reading_it():
    p = facts(task={"realtime": 0, "signatures": NOW - 9 * DAY, "threats_active": 2, "threats_new": 1})
    assert checked(p | {"skip": ["defender"]})["security"].status == OK
    blind = facts(task={"realtime": None})
    assert "Defender not read" in checked(blind)["security"].detail
    assert "Defender not read" not in checked(blind | {"skip": ["defender"]})["security"].detail


def test_tpm_covers_not_ready():
    assert checked(facts(task={"tpm_ready": 0}) | {"skip": ["tpm"]})["security"].status == OK


def test_left_out_on_one_pc_while_another_still_warns():
    r = checked(facts("desk", volumes=C_OFF) | {"skip": ["bitlocker"]}, facts("lab", volumes=C_OFF))["security"]
    assert r.status == WARNING and r.detail == "lab: BitLocker off on C:"


# ---- the issue, through the engine --------------------------------------------------------------------------------
def test_leaving_out_the_last_item_closes_the_issue_on_the_next_run(rt, pc):  # noqa: F811
    pc.text = NO_BITLOCKER
    rt.engine.explain = True
    add(rt, pc)
    apply(rt, NOW)
    apply(rt, NOW + 60)
    assert len(rt.engine.open_issues()) == 1
    edit(rt, pc, **{"skip.bitlocker": "on"})
    apply(rt, NOW + 120)
    assert rt.engine.open_issues() == []
    (issue,) = security_issues(rt)
    assert issue["resolved_detail"] == "excluded by user: desk: BitLocker (system drive)"
    (ev,) = rt.engine.flush(NOW + 180)
    assert ev.kind == "resolve" and ev.cause == causes.EXCLUDED == "excluded by user"
    assert rt.db.one("SELECT cause FROM incidents")["cause"] == "excluded by user"
    edit(rt, pc)  # ticked off again: back like any other problem
    assert run(rt, NOW + 240)["security"].status == WARNING
    apply(rt, NOW + 240)
    apply(rt, NOW + 300)
    assert [i["check_key"] for i in rt.engine.open_issues()] == ["windows.security"]


def test_the_other_items_stay_in_the_issue_and_a_later_fix_is_no_exclusion(rt, pc, tmp_path):  # noqa: F811
    pc.text = NO_BITLOCKER
    second = PC(tmp_path)
    second.text = METRICS.replace(*SMB1)
    try:
        add(rt, pc)
        add(rt, second, name="lab")
        apply(rt, NOW)
        apply(rt, NOW + 60)
        edit(rt, pc, **{"skip.bitlocker": "on"})
        apply(rt, NOW + 120)
        (issue,) = rt.engine.open_issues()
        assert issue["detail"] == "lab: SMBv1 on"
        second.text = METRICS
        apply(rt, NOW + 180)
        assert len(rt.engine.open_issues()) == 1  # a reading is confirmed by the next one, as always
        apply(rt, NOW + 240)
        assert "excluded" not in security_issues(rt)[0]["resolved_detail"] and not rt.engine.open_issues()
    finally:
        second.close()


def test_leaving_out_the_worst_item_lowers_the_open_issue_on_the_next_run(rt, pc):  # noqa: F811
    pc.text = NO_BITLOCKER.replace(*REALTIME_OFF)
    add(rt, pc)
    apply(rt, NOW)
    apply(rt, NOW + 60)
    assert [i["level"] for i in rt.engine.open_issues()] == [ERROR]
    edit(rt, pc, **{"skip.defender": "on"})
    (ev,) = apply(rt, NOW + 120)
    assert ev.kind == "better" and ev.level == WARNING
    (issue,) = rt.engine.open_issues()
    assert issue["level"] == WARNING and issue["detail"] == "desk: BitLocker off on C:"
    assert apply(rt, NOW + 180) == []


@pytest.mark.parametrize("ticked", [{}, {"skip.bitlocker": "on"}])
def test_a_fixed_error_is_still_confirmed(rt, pc, ticked):  # noqa: F811
    pc.text = NO_BITLOCKER.replace(*REALTIME_OFF)
    add(rt, pc)
    apply(rt, NOW)
    apply(rt, NOW + 60)
    pc.text = NO_BITLOCKER
    edit(rt, pc, **ticked)
    assert apply(rt, NOW + 120) == []
    assert [i["level"] for i in rt.engine.open_issues()] == [ERROR]
    apply(rt, NOW + 180)
    assert [i["level"] for i in rt.engine.open_issues()] == ([] if ticked else [WARNING])


def test_an_item_that_was_fixed_first_is_no_exclusion(rt, pc):  # noqa: F811
    pc.text = NO_BITLOCKER
    add(rt, pc)
    apply(rt, NOW)
    apply(rt, NOW + 60)
    pc.text = METRICS
    edit(rt, pc, **{"skip.bitlocker": "on"})
    apply(rt, NOW + 120)
    apply(rt, NOW + 180)
    assert "excluded" not in security_issues(rt)[0]["resolved_detail"]


def test_it_works_for_a_pc_that_is_off(rt, pc, monkeypatch):  # noqa: F811
    pc.text = NO_BITLOCKER
    add(rt, pc)
    apply(rt, NOW)
    apply(rt, NOW + 60)
    off(monkeypatch)
    apply(rt, NOW + 120)
    assert len(rt.engine.open_issues()) == 1
    edit(rt, pc, **{"skip.bitlocker": "on"})
    apply(rt, NOW + 180)
    assert not rt.engine.open_issues() and "excluded by user" in security_issues(rt)[0]["resolved_detail"]


def test_an_incident_with_another_cause_keeps_it(rt):  # noqa: F811
    db, site = rt.db, rt.cfg.site
    inc = db.run("INSERT INTO incidents(site,started,worst) VALUES(?,?,?)", (site, NOW, 1))
    for key, why in (("windows.security", "excluded by user: desk: UAC"), ("docker.stopped", "all running")):
        db.run("INSERT INTO issues(site,check_key,level,worst,started,resolved,detail,resolved_detail,incident_id,nodes) "
               "VALUES(?,?,1,1,?,?,'',?,?,'[]')", (site, key, NOW, NOW + 60, why, inc))
    db.run("UPDATE incidents SET ended=? WHERE id=?", (NOW + 60, inc))
    assert rt.engine._explain(db, db.one("SELECT * FROM incidents WHERE id=?", (inc,)))[0] != "excluded by user"


# ---- limits -------------------------------------------------------------------------------------------------------
def test_todays_values_are_the_defaults(rt):  # noqa: F811
    assert LIMITS == {"update_days": 7, "install_days": 30, "signature_days": 3, "wear_warn": 80, "wear_error": 95,
                      "temp_warn": 60, "logins": 10, "service_s": 300}
    s = WindowsModule().load(rt)
    assert {k: s[k] for k in LIMITS} == LIMITS


def disk(**kw):
    return {"task": {"disks": [{"disk": "0", "model": "S", "wear": None, "temp": None} | kw]}}


def update(days):
    return {"updates": {"pending": [{"title": "x", "category": "Security Updates", "severity": "",
                                     "published": NOW - days * DAY}]}}


@pytest.mark.parametrize("cid, over, key, value", [
    ("updates", update(10), "update_days", 12),
    ("updates", {"updates": {"installed": NOW - 35 * DAY}}, "install_days", 40),
    ("security", {"task": {"signatures": NOW - 4 * DAY}}, "signature_days", 5),
    ("hardware", disk(wear=85), "wear_warn", 90),
    ("hardware", disk(temp=65), "temp_warn", 70),
    ("security", {"task": {"logins": 12}}, "logins", 20),
])
def test_a_limit_moves_the_warning(cid, over, key, value):
    p = facts(**over)
    assert checked(p)[cid].extra.get("quiet") or checked(p)[cid].status == WARNING
    assert checked(p, limits=LIMITS | {key: value})[cid].status == OK


def test_the_wear_error_and_service_limits_move_too():
    worn = facts(**disk(wear=85))
    assert checked(worn, limits=LIMITS | {"wear_error": 85})["hardware"].status == ERROR
    p = facts(services={"Example": "stopped"}) | {"down": {"Example": NOW - 400}}
    assert checked(p)["services"].status == WARNING
    r = checked(p, limits=LIMITS | {"service_s": 600})["services"]
    assert r.status == OK and "less than 10 minutes" in r.detail


def test_one_pcs_disks_may_run_warmer():
    warm = disk(temp=65)
    r = checked(facts("desk", **warm) | {"temp_warn": 70}, facts("lab", **warm))["hardware"]
    assert r.status == WARNING and r.detail == "lab: S: 65 °C"


def limits_form(**over):
    return {"_part": "more"} | {k: str(v) for k, v in (LIMITS | over).items()}


def save(rt, **over):  # noqa: F811
    f = limits_form(**over)
    return asyncio.run(rt.win.prepare_save(rt, f)) or rt.win.save(rt, f, User)


@pytest.mark.parametrize("over, words", [
    ({"update_days": "7.5"}, "whole number"), ({"update_days": "x"}, "number"), ({"install_days": 0}, "from 1 to 365"),
    ({"wear_warn": 95}, "below"), ({"wear_error": 101}, "from 1 to 100"), ({"temp_warn": 5}, "from 30 to 100"),
    ({"logins": 0}, "from 1 to 1000"), ({"service_s": 10}, "from 60 to 86400"), ({"signature_days": -1}, "from 1 to 90"),
])
def test_limits_are_validated(rt, pc, over, words):  # noqa: F811
    add(rt, pc)
    before = rt.db.get("module.windows")
    assert words in save(rt, **over)
    assert rt.db.get("module.windows") == before
    assert words in WindowsModule().imported({"enabled": True, "every_min": 5, "pcs": []} | over)[1]


def test_saved_limits_count_and_the_other_box_leaves_them(rt, pc):  # noqa: F811
    pc.text = NO_BITLOCKER
    add(rt, pc)
    assert save(rt, temp_warn=30, logins=20) == ""
    saved = rt.db.get("module.windows")
    assert saved["enabled"] and saved["temp_warn"] == 30 and isinstance(saved["temp_warn"], int)
    assert "°C" in run(rt)["hardware"].detail  # the made-up disk is at 41 °C
    f = {"_part": "main", "enabled": "on", "every_min": "10"}
    assert asyncio.run(rt.win.prepare_save(rt, f)) == "" and rt.win.save(rt, f, User) == ""
    assert rt.db.get("module.windows")["logins"] == 20 and rt.db.get("module.windows")["every_min"] == 10


# ---- settings from before, versions and exports -------------------------------------------------------------------
def test_settings_from_before_load_unchanged(rt, pc):  # noqa: F811
    add(rt, pc)
    old = {k: v for k, v in rt.db.get("module.windows").items() if k not in LIMITS}
    assert set(old["pcs"][0]) == {"name", "host", "port", "username", "enabled", "services"}
    rt.db.set("module.windows", old)
    pc.text = NO_BITLOCKER
    assert run(rt)["security"].detail == "desk: BitLocker off on C:"
    out, err = WindowsModule().imported(old)
    assert err == "" and out["pcs"] == old["pcs"] and {k: out[k] for k in LIMITS} == LIMITS


def test_versions_and_exports_hold_them(rt, pc):  # noqa: F811
    add(rt, pc)
    first = versions.latest(rt.db)["id"]  # every saved change makes a version
    edit(rt, pc, temp_warn="70", **{"skip.bitlocker": "on", "skip.uac": "on"})
    save(rt, logins=25)
    assert versions.latest(rt.db)["id"] != first
    snap, err = versions.from_yaml(versions.to_yaml(rt.db))
    assert err == "" and versions.clean_import(snap) == ""
    s = snap["settings"]["module.windows"]
    assert s["pcs"][0]["skip"] == ["bitlocker", "uac"] and s["pcs"][0]["temp_warn"] == 70 and s["logins"] == 25
    versions.restore(rt.db, first)
    s = rt.win.load(rt)
    assert "skip" not in s["pcs"][0] and s["logins"] == 10


@pytest.mark.parametrize("change", [{"skip": "bitlocker"}, {"skip": ["nonsense"]}, {"skip": [["uac"]]}, {"temp_warn": 5},
                                    {"temp_warn": "warm"}, {"temp_warn": True}, {"temp_warn": 60.5}])
def test_an_imported_pc_is_held_to_the_forms_rules(change):
    one = {"name": "a", "host": "10.0.0.5", "port": 9182, "username": "u", "enabled": True, "services": []}
    assert WindowsModule().imported({"pcs": [one]})[1] == ""
    assert WindowsModule().imported({"pcs": [one | change]})[1].startswith("PC a: ")


# ---- texts --------------------------------------------------------------------------------------------------------
def test_help_and_what_to_do_show_the_live_limits(web):  # noqa: F811
    db = web.rt.db
    assert "over 7 days" in web.get("/help").text and "over 5 minutes" in web.get("/help").text
    db.set("module.windows", {"enabled": True, "pcs": []} | LIMITS
           | {"update_days": 9, "temp_warn": 66, "service_s": 90, "wear_warn": 71, "wear_error": 91, "logins": 17,
              "signature_days": 6, "install_days": 44})
    for text in (web.get("/help").text, web.get("/modules/windows").text):
        for words in ("over 9 days", "for 44 days", "91 % worn", "71 % wear, 66 °C", "over 6 days old", "17 failed logins",
                      "over 90 seconds"):
            assert words in text, words
    said = runbooks.all_for(db, web.rt.cfg.site)
    assert "66 °C" in said["windows.hardware"] and "71 %" in said["windows.hardware"]
    assert "9 days" in said["windows.updates"] and "90 seconds" in said["windows.services"]
    assert runbooks.get(db, web.rt.cfg.site, "windows.hardware") == said["windows.hardware"]
    assert not any("{" in t for k, t in said.items() if k.startswith("windows."))
    assert all(len(t) <= 300 for k, t in said.items() if k.startswith("windows."))  # a message cuts it there


def test_an_untouched_what_to_do_follows_the_limits(web):  # noqa: F811
    db, site = web.rt.db, web.rt.cfg.site
    db.set("module.windows", {"enabled": True, "pcs": []})
    shown = runbooks.get(db, site, "windows.hardware")
    web.post("/modules/windows/thresholds", data={"csrf": web.tok, "windows.hardware.enabled": "on",
                                                  "windows.hardware.runbook": shown, "windows.api.runbook": "Ask {me}"})
    db.set("module.windows", {"enabled": True, "pcs": [], "temp_warn": 77})
    assert "77 °C" in runbooks.get(db, site, "windows.hardware")
    assert runbooks.get(db, site, "windows.api") == "Ask {me}"  # the admin's own text stays as typed


# ---- pages --------------------------------------------------------------------------------------------------------
def test_the_edit_form_and_the_card(web, pc):  # noqa: F811
    pc.text = NO_BITLOCKER
    web.post("/modules/windows/pc", data=webform(web, pc, temp_warn="70", **{"skip.bitlocker": "on", "skip.logins": "on"}))
    assert web.rt.db.get("module.windows")["pcs"][0]["skip"] == ["bitlocker", "logins"]
    html = web.get("/modules/windows/pc", params={"addr": pc.address}).text
    for k, label in SKIP.items():
        assert f'name="skip.{k}"' in html and label in html
        assert (f'name="skip.{k}" checked' in html) == (k in ("bitlocker", "logins"))
    assert 'name="temp_warn"' in html and 'value="70"' in html
    read(web)
    rows = "".join(x.strip() for x in web.get("/modules/windows").text.splitlines())
    mark = '<span class="quiet small">not checked</span>'
    assert f"<dt>BitLocker</dt><dd>C: off {mark}</dd>" in rows
    assert f"<dt>Failed logins (15 min)</dt><dd>0 {mark}</dd>" in rows
    assert "<dt>UAC</dt><dd>on</dd>" in rows


def test_a_refused_save_keeps_the_ticks(web, pc):  # noqa: F811
    html = web.post("/modules/windows/pc", data=webform(web, pc, password="wrong password 1", temp_warn="70",
                                                        **{"skip.uac": "on"})).text
    assert "Nothing saved" in html and 'name="skip.uac" checked' in html and 'name="skip.tpm" checked' not in html
    assert 'value="70"' in html
    r = web.post("/modules/windows/pc", data=webform(web, pc, temp_warn="9"))
    assert "Disk temperature: a whole number from 30 to 100" in r.text


def test_the_limits_box(web, pc):  # noqa: F811
    web.post("/modules/windows/pc", data=webform(web, pc))
    html = web.get("/modules/windows").text
    assert all(f'name="{k}"' in html for k in LIMITS)
    post = {"csrf": web.tok, "_box": "more"}
    assert "below" in web.post("/modules/windows", data=post | limits_form(wear_warn=99)).text
    assert "Saved" in web.post("/modules/windows", data=post | limits_form(wear_warn=70)).text
    s = web.rt.db.get("module.windows")
    assert s["wear_warn"] == 70 and s["enabled"] and len(s["pcs"]) == 1


def test_the_log_says_what_is_not_checked(rt, pc):  # noqa: F811
    add(rt, pc, **{"skip.smb1": "on"})
    assert "not checked: SMBv1" in rt.db.one("SELECT detail FROM audit ORDER BY id DESC")["detail"]


def test_recovery_times_leave_exclusions_out(rt):  # noqa: F811
    now = time.time()
    for key, why in (("windows.security", "excluded by user: desk: UAC"), ("docker.stopped", "all running")):
        rt.db.run("INSERT INTO issues(site,check_key,level,worst,started,resolved,detail,resolved_detail) "
                  "VALUES(?,?,1,1,?,?,'',?)", (rt.cfg.site, key, now - 60, now - 30, why))
    said = json.dumps(rt.recovery_lines(now))
    assert "docker.stopped" in said and "windows.security" not in said
