"""The Windows checks: one result per check over all PCs, from each PC's last reading.

A PC that is off is never a problem in itself: its last reading still counts, as it was then. Two things go by
today's date also while it is off: how long ago it was seen, and whether its Windows release still gets updates.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from .. import ERROR, OK, WARNING, CheckDef, CheckResult, Thresholds, level
from . import servicing

DAY = 86400
UPDATE_DAYS = 7  # a security update waiting longer than this is something to do
INSTALL_DAYS = 30  # nothing installed for longer than this too
SIGNATURE_DAYS = 3
WEAR_WARN, WEAR_ERROR, TEMP_WARN = 80, 95, 60  # % worn, °C
LOGINS = 10  # failed logins within 15 minutes
SERVICE_S = 300  # a service may be stopped this long (restarting, updating)
TASK_LATE = 3600  # homeWatch's task writes every 15 minutes
TASK_START = 1800  # ... but not yet right after a start
COLLECTORS = ("cpu", "cpu_info", "diskdrive", "dmi", "license", "logical_disk", "memory", "os", "service", "system",
              "textfile", "update")
BAD_DRIVE = {"Pred Fail", "Degraded", "Error", "Nonrecover", "No Contact", "Lost Comm"}
NO_BITLOCKER = {"off", "suspended", "decrypting", "waiting_for_activation"}
SWITCHED_OFF = "22"  # Device Manager's code for a device the user disabled
_BUILD_IN_TITLE = re.compile(r"\(\d{5}\.\d+\)")  # "... (KB5000001) (26200.1234)": the monthly update, in any language

CHECKS = [
    CheckDef("api", "PCs readable", "api", help="ERROR when no PC can be read although it is on. A PC that is switched "
                                                "off is not a problem: homeWatch keeps its last reading."),
    CheckDef("each", "Every PC read", "api",
             help="ERROR when a PC that is on can't be read (password, certificate). WARNING when one of its exporter's "
                  "collectors fails, or homeWatch's task on it hasn't written anything for an hour."),
    CheckDef("updates", "Updates", "api", unit="days", warn=14, editable=("warn",), todo=True,
             help=f"A security or critical update waiting over {UPDATE_DAYS} days, a reboot needed, or nothing installed "
                  f"for {INSTALL_DAYS} days (not in the 3 days after a Patch Tuesday). Listed under To do; WARNING once it "
                  "has waited this many days."),
    CheckDef("hardware", "Hardware", "api", unit="%", warn=85, error=95, editable=("warn", "error"),
             help="The limits are for the fullest drive. ERROR also when a disk reports it is failing or is "
                  f"{WEAR_ERROR} % worn; WARNING at {WEAR_WARN} % wear, {TEMP_WARN} °C, or hardware errors or an "
                  "unexpected shutdown in the last 24 hours."),
    CheckDef("security", "Security", "api",
             help="ERROR when Defender's real-time protection is off or it found a threat in the last 24 hours. WARNING: "
                  f"antivirus signatures over {SIGNATURE_DAYS} days old, a firewall profile, BitLocker (system drive), "
                  "Secure Boot, the TPM or UAC off, SMBv1 on, Windows not activated, or "
                  f"{LOGINS} failed logins in 15 minutes."),
    CheckDef("support", "Windows release supported", "api", unit="days", warn=60, editable=("warn",),
             help="Days until Microsoft stops updating the PC's Windows 11 release. ERROR after that day."),
    CheckDef("stability", "Stability", "api", unit="crashes", warn=3, editable=("warn",),
             help="ERROR after a blue screen in the last 24 hours. WARNING when the same app crashed this many times in "
                  "24 hours, or a device or driver reports an error (not one you disabled yourself)."),
    CheckDef("services", "Services running", "api",
             help="WARNING when a service on the PC's \"must be running\" list is stopped over 5 minutes while the PC is on."),
    CheckDef("seen", "PCs seen", "api", unit="days", warn=14, editable=("warn",),
             help="WARNING when a PC wasn't on for this many days: its updates and antivirus are out of date."),
]


def day(ts: float):
    return datetime.fromtimestamp(ts, timezone.utc).date()


def nice(d) -> str:
    return f"{d.day} {d:%b %Y}"


def count(n: float, one: str, many: str = "") -> str:
    return f"{n:.0f} {one if n == 1 else many or one + 's'}"


def is_security(u: dict) -> bool:
    """A security or critical update. Windows names the category in its own language, so the severity (never
    translated) and the build number in the monthly update's title count too."""
    return (u["category"] in ("Security Updates", "Critical Updates") or u["severity"] in ("Critical", "Important")
            or bool(_BUILD_IN_TITLE.search(u["title"])))


def volumes_full(facts: dict) -> list[tuple[str, float]]:
    return [(v["volume"], 100 * (1 - v["free"] / v["size"])) for v in facts["volumes"]]


def evaluate(pcs: list[dict], th: dict[str, Thresholds], now: float) -> list[CheckResult]:
    """pcs: the watched ones, each {"name", "state": on|off|error, "error", "facts", "read_ts", "since", "down"}."""
    read = [p for p in pcs if p["facts"]]
    blank = bool(pcs) and not read
    out = []

    def add(cid, found: list[tuple[int, str]], fine: str, value=None, unknown=False, **extra):
        d = next(c for c in CHECKS if c.id == cid)
        found = sorted(found, key=lambda x: -x[0])
        out.append(CheckResult(f"windows.{cid}", d.name, found[0][0] if found else OK,
                               "; ".join(t for _, t in found) if found else fine, value, d.unit,
                               unknown=unknown and not found, extra=extra))

    def each(look) -> list[tuple[int, str]]:
        """Everything look(facts, pc) finds, one entry per PC and level."""
        found = []
        for p in read:
            name = p["name"] if p["state"] != "off" else f"{p['name']} (off now)"
            mine = look(p["facts"], p)
            for lv in (ERROR, WARNING):
                if texts := [t for status, t in mine if status == lv]:
                    found.append((lv, f"{name}: " + ", ".join(texts)))
        return found

    def last_day(p, key, value):
        """A count of the 24 hours before the task wrote it; a day later, those are over."""
        if not value:
            return 0
        task = p["facts"]["task"]
        return value if now - task.get("old", {}).get(key, task["ts"]) < DAY else 0

    # ---- reading
    def unread(f, p):
        if p["state"] != "on":
            return []
        found = []
        started = any(t and p["read_ts"] - t < TASK_START for t in (f["boot"], p.get("back")))
        if missing := [c for c in COLLECTORS if f["collectors"].get(c) is False and not (c == "update" and started)]:
            found.append((WARNING, "no data from " + ", ".join(missing)))
        if not started and (f["task"] is None or p["read_ts"] - f["task"]["ts"] > TASK_LATE):
            found.append((WARNING, "homeWatch's task on it isn't writing"))
        return found

    on = [p for p in pcs if p["state"] == "on"]
    add("each", [(ERROR, f"Can't read {p['name']}: {p['error']}") for p in pcs if p["state"] == "error"] + each(unread),
        f"{count(len(on), 'PC')} on, {len(pcs) - len(on)} off" if on else "no PC is on now")

    # ---- updates: as of each PC's last reading
    def reboot(f, p):
        return [(WARNING, "reboot needed")] if f["task"] and f["task"]["reboot"] else []

    def updates(f, p):
        at, found = p["read_ts"], []
        u = f["updates"] or {"pending": [], "installed": None}
        ages = [at - x["published"] for x in u["pending"] if x["published"] and is_security(x)]
        late = [a for a in ages if a > UPDATE_DAYS * DAY]
        if late:
            found.append((WARNING, f"{count(len(late), 'security update')} waiting {max(late) / DAY:.0f} days"))
        found += reboot(f, p)
        if u["installed"] and at - u["installed"] > INSTALL_DAYS * DAY:
            found.append((WARNING, f"nothing installed for {(at - u['installed']) / DAY:.0f} days"))
        return found

    todo = each(updates)
    unknown = [p["name"] for p in pcs if not (p["facts"] and p["facts"]["updates"])]
    coming = f"next updates {nice(servicing.next_patch_tuesday(day(now)))}"
    extra = {}
    if todo and servicing.just_released(day(now)):
        tuesday = servicing.patch_tuesday(day(now).year, day(now).month)
        since = datetime(tuesday.year, tuesday.month, tuesday.day, tzinfo=timezone.utc).timestamp()
        only = "; ".join(t for _, t in each(reboot))
        extra = {"quiet": (since, WARNING if only else OK,
                           f"{only or 'not counted in the days after a Patch Tuesday'}; {coming}")}
    add("updates", [(lv, t) for lv, t in todo[:-1]] + [(lv, f"{t}; {coming}") for lv, t in todo[-1:]],
        ("not read: " + ", ".join(unknown) if unknown else f"up to date; {coming}"),
        unknown=bool(unknown) and len(unknown) == len(pcs), **extra)

    # ---- hardware
    def hardware(f, p):
        found = [(ERROR, f"{d['model'] or 'disk ' + d['id']}: {d['status']}") for d in f["drives"] if d["status"] in BAD_DRIVE]
        for v, pct in volumes_full(f):
            if lv := level(pct, th["hardware"]):
                found.append((lv, f"{v} {pct:.0f} % full"))
        t = f["task"] or {}
        for d in t.get("disks", []):
            name = d["model"] or f"disk {d['disk']}"
            if (d["wear"] or 0) >= WEAR_WARN:
                found.append((ERROR if d["wear"] >= WEAR_ERROR else WARNING, f"{name}: {d['wear']:.0f} % worn"))
            if (d["temp"] or 0) >= TEMP_WARN:
                found.append((WARNING, f"{name}: {d['temp']:.0f} °C"))
        if n := last_day(p, "whea", t.get("whea")):
            found.append((WARNING, f"{count(n, 'hardware error')} in 24 h"))
        if n := last_day(p, "power", t.get("power")):
            found.append((WARNING, f"{count(n, 'unexpected shutdown')} in 24 h"))
        return found

    full = max(((pct, f"{p['name']} {v}") for p in read for v, pct in volumes_full(p["facts"])), default=None)
    add("hardware", each(hardware), f"no problems; fullest drive {full[1]} {full[0]:.0f} %" if full else "no problems",
        round(full[0], 1) if full else None, unknown=blank)

    # ---- security
    def security(f, p):
        found, t = [], f["task"] or {}
        if t.get("realtime") == 0:
            mode = f" (Defender: {t['mode']})" if t.get("mode") not in ("", "Normal", None) else ""
            found.append((ERROR, f"real-time protection is off{mode}"))
        if n := t.get("threats_active") or last_day(p, "threats_new", t.get("threats_new")):
            found.append((ERROR, f"{count(n, 'threat')} found"))
        if t.get("signatures") and (age := p["read_ts"] - t["signatures"]) > SIGNATURE_DAYS * DAY:
            found.append((WARNING, f"antivirus signatures {age / DAY:.0f} days old"))
        if off := [k for k, v in t.get("firewall", {}).items() if v == 0]:
            found.append((WARNING, f"firewall off ({', '.join(off)})"))
        if any(v["volume"] == "C:" and v["bitlocker"] in NO_BITLOCKER for v in f["volumes"]):
            found.append((WARNING, "BitLocker off on C:"))
        if f["license"] not in ("", "genuine"):
            found.append((WARNING, "Windows not activated"))
        for key, bad, text in (("secure_boot", 0, "Secure Boot off"), ("smb1", 1, "SMBv1 on"), ("uac", 0, "UAC off")):
            if t.get(key) == bad:
                found.append((WARNING, text))
        if t.get("tpm_present") == 0:
            found.append((WARNING, "no TPM"))
        elif t.get("tpm_ready") == 0:
            found.append((WARNING, "TPM not ready"))
        if (n := last_day(p, "logins", t.get("logins"))) >= LOGINS:
            found.append((WARNING, f"{count(n, 'failed login')} in 15 min"))
        return found

    blind = [p["name"] for p in pcs if not p["facts"] or p["facts"]["task"] is None or p["facts"]["task"]["realtime"] is None]
    add("security", each(security), "no problems found" + (f"; Defender not read: {', '.join(blind)}" if blind else ""),
        unknown=blank)

    # ---- the Windows release, by today's date
    left = []  # (days left, text)
    names = []
    for p in read:
        o = p["facts"]["os"]
        name, end = servicing.release(o.get("build", ""), o.get("product", ""))
        names.append(f"{p['name']} {name or 'release unknown'}")
        if end:
            days = (end - day(now)).days
            left.append((days, f"{p['name']}: Windows 11 {name} " + (f"stopped getting updates on {nice(end)}" if days < 0 else
                                                                    f"gets updates until {nice(end)} ({count(days, 'day')})")))
    warn = th["support"].warn
    add("support", [(ERROR if n < 0 else WARNING, t) for n, t in sorted(left) if n < 0 or (warn is not None and n <= warn)],
        ", ".join(names) or "not read yet", min(left)[0] if left else None, unknown=blank)

    # ---- stability
    def stability(f, p):
        t, found = f["task"] or {}, []
        if n := last_day(p, "bsod", t.get("bsod")):
            found.append((ERROR, f"{count(n, 'blue screen')} in 24 h"))
        for app, n in sorted(t.get("crashes", {}).items(), key=lambda x: -x[1]):
            if th["stability"].warn is not None and last_day(p, "crashes", n) >= max(1, th["stability"].warn):
                found.append((WARNING, f"{app} crashed {n} times in 24 h"))
        if bad := [f"{d['name']} (code {d['code']})" for d in t.get("devices", []) if d["code"] != SWITCHED_OFF]:
            found.append((WARNING, "device problem: " + ", ".join(bad)))
        return found

    crashes = max((last_day(p, "crashes", n) for p in read for n in (p["facts"]["task"] or {}).get("crashes", {}).values()), default=0)
    add("stability", each(stability), "no blue screens or repeated crashes", crashes, unknown=blank)

    # ---- services, only while the PC is on
    def services(f, p):
        return [(WARNING, f"{s} {f['services'][s] or 'not found'}") for s, since in p["down"].items()
                if p["state"] == "on" and s in f["services"] and p["read_ts"] - since >= SERVICE_S]

    n = sum(len(p["facts"]["services"]) for p in on)
    just = [f"{p['name']} {x}" for p in on for x in p["down"] if x in p["facts"]["services"]]
    add("services", each(services), f"not running, for less than {SERVICE_S // 60} minutes: {', '.join(just)}" if just else
        f"{count(n, 'service')} running" if n else "no services to watch on a PC that is on")

    # ---- not seen
    ages = [(now - (p["read_ts"] or p["since"]), p["name"]) for p in pcs]
    limit = th["seen"].warn
    add("seen", [(WARNING, f"{name} not seen for {a / DAY:.0f} days") for a, name in sorted(ages, reverse=True)
                 if limit is not None and a > limit * DAY], "all seen lately",
        round(max(ages)[0] / DAY, 1) if ages else None)
    return out
