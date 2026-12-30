"""Windows PCs: reads windows_exporter on each PC over HTTPS with a password, plus what homeWatch's own task on the
PC writes for it. A PC that is switched off is no problem: its last reading is kept, also over a restart."""

from __future__ import annotations

import asyncio
import errno
import ipaddress
import json
import re
import time
from urllib.parse import urlsplit

import httpx

from ...auth import audit
from ...causes import EXCLUDED
from ...metrics import lines
from .. import OK, DevEvent
from ..apibase import ApiError, ApiModule, Field, why
from ..pinning import CHANGED, fetch_certificate, fingerprint, pinned_context
from . import commands, servicing
from .checks import CHECKS, COLLECTORS, LIMITS, SKIP, TASK_LATE, count, evaluate, fill, limits
from .parse import carry, reading

PORT = 9182
CONNECT_S = 5  # a PC on the home network answers at once, or it is off
READ_S = 30  # the first reading after a start can take a while
MAX_PCS = 50
BOOT_JITTER_S = 10  # the reported start time may move a little without a restart
# the limits' boxes: setting -> (label, lowest, highest)
LIMIT_FIELDS = {
    "update_days": ("Security update waiting (days)", 1, 365), "install_days": ("Nothing installed for (days)", 1, 365),
    "signature_days": ("Antivirus signatures old (days)", 1, 90), "wear_warn": ("Disk wear, WARNING (%)", 1, 100),
    "wear_error": ("Disk wear, ERROR (%)", 1, 100), "temp_warn": ("Disk temperature (°C)", 30, 100),
    "logins": ("Failed logins in 15 min", 1, 1000), "service_s": ("Service stopped (seconds)", 60, 86400),
}
# errors that mean "nothing is there now": switched off, asleep, cable out
_ABSENT = {errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN, errno.ETIMEDOUT}


class Off(Exception):
    """The PC doesn't answer at all."""


class Frozen(Off):
    """It accepts the connection and then says nothing: asleep with its network side still up, or the exporter hangs."""


class NoExporter(ApiError):
    """Nothing answers on the exporter's port: a look on the PC itself tells why."""


async def reach(host: str, port: int) -> None:
    """Off when the PC doesn't answer, NoExporter when it does but nothing listens there."""
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(host, port), CONNECT_S)
    except TimeoutError:
        raise Off from None
    except ConnectionRefusedError:
        raise NoExporter("the port is closed; is the windows_exporter service running?") from None
    except OSError as e:
        if e.errno in _ABSENT:
            raise Off from None
        raise ApiError(f"can't connect ({why(e)})") from None
    w.close()


def absent(e: BaseException | None) -> bool:
    """Whether a failed connection means "nothing is there now"; httpx wraps the system's error several times."""
    while e:
        if getattr(e, "errno", None) in _ABSENT:
            return True
        e = e.__cause__ or e.__context__
    return False


def address(pc: dict) -> str:
    return f"{pc['host']}:{pc['port']}"


def whole(key: str, value) -> tuple[int, str]:
    """A limit as a whole number in its range: (the number, what is wrong)."""
    label, low, high = LIMIT_FIELDS[key]
    try:
        n = float(value)
    except (TypeError, ValueError):
        n = 0.5
    if isinstance(value, bool) or not n.is_integer() or not low <= n <= high:
        return 0, f"{label.split(' (')[0]}: a whole number from {low} to {high}"
    return int(n), ""


def ticked(form: dict) -> list[str]:
    """The items ticked under "Don't check"."""
    return [k for k in SKIP if form.get(f"skip.{k}") == "on"]


def clean_pc(raw: dict) -> tuple[dict, str]:
    """One PC's settings from the form or an imported file: (what to store, what is wrong)."""
    name = " ".join(str(raw.get("name", "")).split())
    if not 1 <= len(name) <= 40 or not name.isprintable():
        return {}, "Name: 1 to 40 characters"
    try:
        host = str(ipaddress.IPv4Address(str(raw.get("host", "")).strip()))
    except ValueError:
        return {}, "Address: the PC's IP address, like 192.168.1.30"
    port = str(raw.get("port", "")).strip()
    if not port.isascii() or not port.isdigit() or not 1 <= int(port) <= 65535:
        return {}, "Port: 1 to 65535"
    user = str(raw.get("username", "")).strip()
    if err := commands.check_login(user, "x" * 12):
        return {}, err
    services = raw.get("services", [])
    if not isinstance(services, list) or not all(isinstance(x, str) for x in services):
        return {}, "Services: a list of names"
    services = list(dict.fromkeys(" ".join(x.split()) for x in services if x.strip()))
    if len(services) > 30 or any(len(x) > 100 or not x.isprintable() for x in services):
        return {}, "Services: at most 30 names of up to 100 characters, one per line"
    pc = {"name": name, "host": host, "port": int(port), "username": user, "enabled": raw.get("enabled") is True,
          "services": services}
    skip, temp = raw.get("skip", []), raw.get("temp_warn")
    if not isinstance(skip, list) or any(not isinstance(x, str) or x not in SKIP for x in skip):
        return {}, "Don't check: a list of " + ", ".join(SKIP)
    if skip:  # these two are stored only when used
        pc["skip"] = [k for k in SKIP if k in skip]
    if temp not in (None, ""):
        pc["temp_warn"], err = whole("temp_warn", temp)
        if err:
            return {}, err
    return pc, ""


def from_form(form: dict) -> tuple[dict, str]:
    return clean_pc(form | {"enabled": form.get("enabled") == "on", "services": str(form.get("services", "")).splitlines(),
                            "skip": ticked(form), "temp_warn": str(form.get("temp_warn", "")).strip()})


def clash(pc: dict, others: list[dict]) -> str:
    for o in others:
        if o["name"].casefold() == pc["name"].casefold():
            return f"There is already a PC named {o['name']}"
        if address(o) == address(pc):
            return f"{o['name']} already has this address"
    return "" if len(others) < MAX_PCS else f"At most {MAX_PCS} PCs"


def size(n: float | None) -> str:
    """As Windows shows it: 1024s for memory and drives."""
    if not n:
        return ""
    for unit, by in (("TB", 1 << 40), ("GB", 1 << 30)):
        if n >= by:
            return f"{n / by:.3g} {unit}"
    return f"{n / (1 << 20):.0f} MB"


def windows(o: dict) -> str:
    """'Windows 11 Pro 25H2 (26200.10253)'"""
    if not o:
        return ""
    name = servicing.release(o["build"], o["product"])[0]
    return f"{o['product']} {name}".strip() + f" ({o['build']}.{o['revision']})"


class WindowsModule(ApiModule):
    id = "windows"
    name = "Windows PCs"
    icon = "monitor"
    headline = ("hardware", "fullest drive")
    checks = CHECKS
    destination_keys = ()  # every password is stored under its PC's address and is only ever sent there
    description = ("Watches Windows 11 PCs: updates, disks, crashes, antivirus and security settings, the end of support "
                   "of their Windows release, and services that must be running. It only reads. A PC that is switched off "
                   "is not a problem.")
    setup_title = "On each PC, once, as administrator"
    setup = [
        ("text", "Give the PC a fixed address (a DHCP reservation on your router): homeWatch finds it by its IP address."),
        ("text", "Add PC on the module's page shows two commands with your values filled in. One installs windows_exporter "
                 "with a password and its own certificate, open to homeWatch only. The other installs a small script that "
                 "runs every 15 minutes and writes down what windows_exporter can't read: Defender, the firewall, crashes, "
                 "disk wear, Secure Boot and the TPM."),
        ("text", "Press Test, look for anything that isn't OK, then Save."),
    ]
    add_url = "/modules/windows/pc"
    add_label = "Add PC"
    last_reading_box = False  # its own overview and cards
    extra_partial = "_windows_pcs.html"
    read_now_in_settings = True
    fields = [Field(k, label, str(LIMITS[k]), kind="number", default=LIMITS[k], section="more", width="narrow")
              for k, (label, _, _) in LIMIT_FIELDS.items()]
    more_title = "Limits"
    more_help = ("For every PC. The first two are listed under To do, the rest are a WARNING or ERROR. A PC's Edit page has "
                 "a disk temperature of its own, and what not to check there.")

    def __init__(self):
        super().__init__()
        self.kept: dict[str, dict] = {}  # address -> {"facts", "read_ts", "since", "down", "cpu"}: its last reading
        self.recalled = False
        self.errors: dict[str, str] = {}  # address -> why its last reading failed
        self.online: dict[str, dict[int, float]] = {}  # PC name -> {7: hours, 30: hours}
        self.wrong: set[tuple[str, str]] = set()  # (address, item) the Security check found at the last run

    # ---- settings
    def tls_hosts(self, settings):
        return [address(p) for p in settings.get("pcs", []) if p["enabled"]]

    def transport(self, rt):
        return super().transport(rt) if self.tls_hosts(self.load(rt)) else None

    def validate(self, form, old):
        out, err = super().validate(form, old)
        for k in LIMIT_FIELDS if not err else ():
            out[k], err = whole(k, out[k])
            if err:
                return {}, err
        if not err and out["wear_warn"] >= out["wear_error"]:
            return {}, "Disk wear: the WARNING level must be below the ERROR level"
        return out, err

    def live(self, text, settings):
        return fill(text, limits(settings))

    def imported(self, settings):
        out, err = super().imported(settings)
        if err:
            return settings, err
        raw = settings.get("pcs", [])
        if not isinstance(raw, list) or not all(isinstance(p, dict) for p in raw):
            return settings, "pcs: must be a list of PCs"
        pcs: list[dict] = []
        for p in raw:
            pc, err = clean_pc(p)
            err = err or clash(pc, pcs)
            if err:
                return settings, f"PC {p.get('name', '')}: {err}"
            pcs.append(pc)
        return out | {"pcs": pcs, "hw_ip": commands.check_ip(str(settings.get("hw_ip", ""))),
                      "hw_url": commands.check_url(str(settings.get("hw_url", "")))}, ""

    def hidden_checks(self, settings):
        return set() if any(p["services"] for p in settings.get("pcs", [])) else {"services"}

    def _passwords(self, rt) -> dict[str, str]:
        return json.loads(rt.secrets.get(self.secret_key) or "{}")

    # ---- reading
    async def pin_settings(self, rt, settings):
        """Certificates are pinned when a PC is saved. One without a pin (after an import) is fetched here, all at
        once: PCs that are off would otherwise hold up the reading one after another."""
        pins, frozen = self.pins(rt), set()

        async def first(p):
            try:
                return address(p), await fetch_certificate(p["host"], p["port"], CONNECT_S)
            except TimeoutError:
                frozen.add(address(p))
            except (OSError, ValueError):
                pass
            return address(p), None

        missing = [p for p in settings.get("pcs", []) if p["enabled"] and address(p) not in pins]
        for addr, pem in await asyncio.gather(*(first(p) for p in missing)):
            if pem:
                self._pin(rt, addr, pem)
        pins = self.pins(rt)
        return settings | {"_tls": {a: pinned_context(pins[a]["cert"]) for a in self.tls_hosts(settings) if a in pins},
                           "_frozen": frozen}

    def _pin(self, rt, addr: str, pem: str) -> None:
        rt.db.set(self._pins_key(), self.pins(rt) | {addr: {"cert": pem}})
        audit(rt.db, "homewatch", self.id, f"trusting the certificate of {addr}: {fingerprint(pem)}")

    async def note_changes(self, rt, settings, error):
        changed = [p for p in settings.get("pcs", []) if "certificate changed" in self.errors.get(address(p), "")]
        if changed:
            await super().note_changes(rt, settings | {"pcs": changed}, CHANGED)

    @staticmethod
    async def _read(pc: dict, password: str, tls) -> dict:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(READ_S, connect=CONNECT_S), verify=tls, trust_env=False,
                                         auth=(pc["username"], password)) as http:
                r = await http.get(f"https://{address(pc)}/metrics",
                                   headers={"X-Prometheus-Scrape-Timeout-Seconds": str(READ_S - 5)})
        except httpx.TimeoutException:  # a slow collector is no timeout: the exporter answers before READ_S
            raise Frozen from None
        except httpx.HTTPError as e:
            if absent(e):
                raise Off from None
            raise ApiError(why(e)) from None
        if r.status_code == 401:
            raise ApiError("user name or password rejected")
        if r.status_code != 200:
            raise ApiError(f"HTTP {r.status_code}")
        if "windows_exporter_" not in r.text:
            raise ApiError("what answers there is not windows_exporter")
        return reading(r.text, pc["services"])

    async def fetch(self, s, secret, now):
        passwords = json.loads(secret or "{}")

        async def one(pc):
            addr = address(pc)
            try:
                await reach(pc["host"], pc["port"])
                if not passwords.get(addr):
                    raise ApiError("no password saved for this address; edit the PC and enter it")
                if addr in s["_frozen"]:
                    raise Frozen
                if addr not in s["_tls"]:
                    raise ApiError("it shows no HTTPS certificate; run the install command from its page again")
                return "on", "", await self._read(pc, passwords[addr], s["_tls"][addr])
            except Off:
                return "off", "", None
            except ApiError as e:
                return "error", str(e), None

        watched = [p for p in s.get("pcs", []) if p["enabled"]]
        got = await asyncio.gather(*(one(p) for p in watched))
        self.errors = {address(p): e for p, (_, e, _) in zip(watched, got, strict=True) if e}
        out = []
        for pc, (state, error, facts) in zip(watched, got, strict=True):
            kept = self._keep(address(pc), facts, now, state == "off")
            out.append(kept | {"addr": address(pc), "name": pc["name"], "state": state, "error": error})
        on = sum(p["state"] == "on" for p in out)
        if self.errors and not on and not any(p["state"] == "off" and p["facts"] for p in out):
            raise ApiError("; ".join(f"{p['name']}: {p['error']}" for p in out if p["error"]))
        off = sum(p["state"] == "off" for p in out)
        return {"pcs": out, "_summary": f"{count(on, 'PC')} on" + (f", {off} off" if off else "") if out else "no PC to watch"}

    def _keep(self, addr: str, facts: dict | None, now: float, off: bool) -> dict:
        k = self.kept.get(addr) or {"facts": None, "read_ts": None, "since": now, "down": {}, "cpu": None}
        if off:
            k = k | {"back": None}  # when it answered again after being off; None while it is away
        if facts:
            if k.get("back", 0) is None:
                k = k | {"back": now}
            was = k["facts"] or {}
            a, b = was.get("boot"), facts["boot"]
            old = was.get("cpu_time") if a and b and abs(b - a) < BOOT_JITTER_S else None
            facts = carry(was, facts)
            start = max(facts["boot"] or 0, k.get("back") or 0)
            k = k | {"facts": facts, "read_ts": now, "cpu": busy(old, facts["cpu_time"]),
                     # a service that wasn't running before the PC started or came back gets the time from then
                     "down": {s: max(k["down"].get(s, now), min(start, now)) for s, st in facts["services"].items()
                              if st != "running"}}
        self.kept[addr] = k
        return k

    async def readings(self, rt, settings, now):
        self._recall(rt, now)
        before = self.snap_ts
        out = await super().readings(rt, settings, now)
        if self.snap and self.snap_ts != before:
            from ...engine import timing
            self.online = await online_hours(rt, max(self.every_s(settings), timing(rt.db)["interval"]))
        return out

    def _recall(self, rt, now: float) -> None:
        """The last readings from before homeWatch restarted. After a longer stop a PC may have slept meanwhile, so it
        counts as away until it answers."""
        if self.recalled:
            return
        self.recalled = True
        row = rt.db.one("SELECT state FROM device_state WHERE site=? AND module=?", (rt.cfg.site, self.id))
        kept = json.loads(row["state"]).get("pcs") or {} if row else {}
        self.kept = {a: k | {"back": None} if now - (k["read_ts"] or now) > TASK_LATE else k for a, k in kept.items()} | self.kept

    def check(self, s, th, snap, now):
        mine = {address(p): {k: p[k] for k in ("skip", "temp_warn") if k in p} for p in s.get("pcs", [])}
        out = evaluate([p | mine.get(p["addr"], {}) for p in snap["pcs"]], th, now, limits(s))
        sec = next(r for r in out if r.key == "windows.security")
        # what the last run still found is wrong as before but now left out, and nothing is new: the admin's choice
        left, skipped = sec.extra["left"], sec.extra["skipped"]
        if (left_out := skipped.keys() & self.wrong) and left.keys() <= self.wrong:
            sec.extra["without"] = max([*left.values(), *(skipped[k] for k in left_out)])
            if sec.status == OK:
                names = {p["addr"]: p["name"] for p in snap["pcs"]}
                sec.extra["closed_by"] = f"{EXCLUDED}: " + ", ".join(f"{names[a]}: {SKIP[item]}" for a, item in sorted(left_out))
        self.wrong = set(left)
        return out

    def device_events(self, rt, prev):
        """Windows and BIOS updates, for History. prev keeps every PC's last reading."""
        names = {address(p): p["name"] for p in self.load(rt).get("pcs", [])}
        self.kept = {a: k for a, k in self.kept.items() if a in names}
        out = []
        for addr, k in self.kept.items():
            old, new = ((prev.get("pcs", {}).get(addr) or {}).get("facts") or {}), k["facts"] or {}
            for what, value in (("Windows", build), ("BIOS", bios)):
                a, b = value(old), value(new)
                if a and b and a != b:
                    out.append(DevEvent(k["read_ts"], "update", names[addr], f"{what} {a} → {b}", exact=False))
        prev["pcs"] = self.kept
        return out

    def series(self, site):
        pcs, disks = [], []
        for p in self.snap["pcs"] if self.snap else []:
            tags, f = {"site": site, "pc": p["name"]}, p["facts"]
            on = p["state"] == "on"
            row = {"online": float(p["state"] != "off")}
            if on:
                row |= {"cpu_percent": p["cpu"], "memory_total_bytes": f["ram"],
                        "memory_used_bytes": f["ram"] - f["ram_free"] if f["ram"] and f["ram_free"] is not None else None}
                if f["collectors"].get("logical_disk") is not False:
                    disks += [(tags | {"volume": v["volume"]}, {"used_bytes": v["size"] - v["free"], "total_bytes": v["size"]})
                              for v in f["volumes"]]
            pcs.append((tags, row))
        return lines("hw_windows_pc", pcs, self.snap_ts) + lines("hw_windows_disk", disks, self.snap_ts)

    # ---- saving
    async def prepare_save(self, rt, form):
        """The module's own box: how often to read. PCs are tested one by one, when each is saved."""
        if form.get("remove"):
            return ""
        if not self.configured(rt):
            return "Add a PC first"
        new, err = self.validate(form, self.load(rt))
        form["_validated"] = json.dumps(new)
        return err

    def save(self, rt, form, user):
        if form.get("remove"):
            self._forget_readings(rt)
        return super().save(rt, form, user)

    def _forget_readings(self, rt) -> None:
        self.kept, self.online, self.recalled = {}, {}, True
        rt.db.run("DELETE FROM device_state WHERE site=? AND module=?", (rt.cfg.site, self.id))

    def find(self, rt, addr: str) -> dict | None:
        return next((p for p in self.load(rt).get("pcs", []) if address(p) == addr), None)

    def _password(self, rt, form: dict, pc: dict) -> tuple[str, str]:
        """(the password to use, what is wrong): the typed one, else the one saved for this very address."""
        typed = str(form.get("password", ""))
        if typed:
            return typed, commands.check_login(pc["username"], typed)
        saved = self._passwords(rt).get(address(pc), "")
        return saved, "" if saved else "Enter the password: homeWatch has none for this address"

    async def _try(self, rt, pc: dict, password: str) -> tuple[dict, str]:
        """Read a PC once, storing nothing: (the reading, its certificate)."""
        try:
            await reach(pc["host"], pc["port"])
            pem = self.pins(rt).get(address(pc), {}).get("cert")
            if not pem:
                try:
                    pem = await fetch_certificate(pc["host"], pc["port"], CONNECT_S)
                except TimeoutError:
                    raise Frozen from None
                except (OSError, ValueError):
                    raise ApiError("it shows no HTTPS certificate; run the install command below on the PC") from None
            return await self._read(pc, password, pinned_context(pem)), pem
        except Frozen:
            raise NoExporter("the PC accepts connections but windows_exporter doesn't answer: the PC is asleep, or the "
                             "service hangs") from None
        except Off:
            raise NoExporter("the PC doesn't answer: it is off or has another address, windows_exporter may have stopped, "
                             "or the PC's firewall doesn't let homeWatch in") from None

    async def test_pc(self, rt, form: dict) -> dict:
        """For the Test button: what the PC lets homeWatch read. Nothing is stored."""
        pc, err = from_form(form)
        password, err = ("", err) if err else self._password(rt, form, pc)
        if err:
            return {"error": err}
        try:
            facts, pem = await self._try(rt, pc, password)
        except ApiError as e:
            return {"error": str(e), "check": commands.CHECK if isinstance(e, NoExporter) else ""}
        return {"error": "", "fingerprint": fingerprint(pem), "windows": windows(facts["os"]), "host": facts["os"].get("host", ""),
                "collectors": [(c, facts["collectors"].get(c)) for c in COLLECTORS],
                "task": facts["task"],
                "bitlocker": any(v["bitlocker"] for v in facts["volumes"]), "services": list(facts["services"].items())}

    def install_commands(self, rt, form: dict) -> tuple[dict[str, str], str]:
        pc, err = from_form(form)
        password, err = ("", err) if err else self._password(rt, form, pc)
        if err:
            return {}, err
        return commands.build(pc["username"], password, pc["port"], str(form.get("hw_ip", "")), str(form.get("hw_url", "")))

    async def save_pc(self, rt, form: dict, user) -> str:
        """Add a PC, or change the one at the address form["addr"]. A new address or login is tried first."""
        old_addr = str(form.get("addr", ""))
        pc, err = from_form(form)
        if err:
            return err
        old, addr = self.find(rt, old_addr) if old_addr else None, address(pc)
        if old_addr and not old:
            return "This PC was removed meanwhile"
        if err := clash(pc, [p for p in self.load(rt).get("pcs", []) if address(p) != old_addr]):
            return err
        password, err = self._password(rt, form, pc)
        if err:
            return err
        same = old and old_addr == addr and old["username"] == pc["username"] and not form.get("password")
        pem = ""
        if pc["enabled"] and not same:
            try:
                _, pem = await self._try(rt, pc, password)
            except ApiError as e:
                return f"Nothing saved: {e}"
        # as it is now, after the wait: another PC may have been saved in between
        s = self.load(rt)
        pcs = s.get("pcs", [])
        if err := clash(pc, [p for p in pcs if address(p) != old_addr]):
            return err
        first = not self.configured(rt)
        s["pcs"] = [pc if address(p) == old_addr else p for p in pcs] if old else pcs + [pc]
        s["hw_ip"] = commands.check_ip(str(form.get("hw_ip", ""))) or s.get("hw_ip", "")
        s["hw_url"] = commands.check_url(str(form.get("hw_url", ""))) or s.get("hw_url", "")
        s.pop("_configured", None)
        passwords, pins = self._passwords(rt) | {addr: password}, self.pins(rt)
        self._recall(rt, time.time())
        if old and old_addr != addr:  # moved: its login and certificate belong to the old address
            passwords.pop(old_addr, None)
            pins.pop(old_addr, None)
            if old_addr in self.kept:
                self.kept[addr] = self.kept.pop(old_addr)
        rt.db.set(self.key, s)
        rt.secrets.put(self.secret_key, json.dumps(passwords))
        rt.db.set(self._pins_key(), pins)
        if pem and addr not in pins:
            self._pin(rt, addr, pem)
        audit(rt.db, user.username, self.id, f"PC {pc['name']} ({addr}) {'changed' if old else 'added'}"
              + (f", not checked: {', '.join(SKIP[k] for k in pc['skip'])}" if pc.get("skip") else "")
              + (", module switched on" if first else ""))
        self.reread()
        rt.wake.set()
        return ""

    def remove_pc(self, rt, addr: str, user) -> None:
        pc, s = self.find(rt, addr), self.load(rt)
        if not pc:
            return
        rest = [p for p in s["pcs"] if address(p) != addr]
        if not rest:
            self.save(rt, {"remove": "1"}, user)
            return
        s.pop("_configured", None)
        rt.db.set(self.key, s | {"pcs": rest})
        rt.secrets.put(self.secret_key, json.dumps({a: p for a, p in self._passwords(rt).items() if a != addr}))
        rt.db.set(self._pins_key(), {a: p for a, p in self.pins(rt).items() if a != addr})
        self.kept.pop(addr, None)
        audit(rt.db, user.username, self.id, f"PC {pc['name']} ({addr}) removed")
        self.reread()
        rt.wake.set()

    # ---- pages
    def pc_form(self, rt, addr: str) -> dict | None:
        """What the Add / Edit PC form starts with; None when there is no such PC."""
        s = self.load(rt)
        home = commands.check_url(rt.db.get("home.url") or "")
        base = {"hw_ip": s.get("hw_ip") or commands.check_ip(urlsplit(home).hostname or ""), "hw_url": s.get("hw_url") or home}
        base |= {"skip": [], "temp_warn": ""}
        if not addr:
            return base | {"addr": "", "name": "", "host": "", "port": PORT, "username": "homewatch", "enabled": True,
                           "services": "", "password": ""}
        pc = self.find(rt, addr)
        return pc and base | pc | {"addr": addr, "services": "\n".join(pc["services"]), "password": ""}

    def page_ctx(self, rt):
        self._recall(rt, time.time())
        state = {p["addr"]: p for p in self.snap["pcs"]} if self.snap else {}
        rows = []
        for pc in self.load(rt).get("pcs", []):
            addr = address(pc)
            k, now = self.kept.get(addr) or {}, state.get(addr, {})
            f = k.get("facts") or {}
            hw = f.get("hw") or {}
            rows.append({"addr": addr, "name": pc["name"], "host": pc["host"], "seen": k.get("read_ts"),
                         "state": "paused" if not pc["enabled"] else now.get("state") or ("error" if self.errors.get(addr) else ""),
                         "error": self.errors.get(addr, ""), "windows": windows(f.get("os") or {}),
                         "model": " ".join(x for x in (hw.get("system_vendor"), hw.get("product_name")) if x),
                         "bios": hw.get("bios_version", ""), "info": card(f, now.get("state") == "on", self.online.get(pc["name"], {}),
                                                              pc.get("skip", [])),
                         "disks": disk_rows(f)})
        return super().page_ctx(rt) | {"pcs": rows, "now_ts": time.time()}


def busy(old: dict | None, new: dict | None) -> float | None:
    """CPU use in percent between two readings of the same start of the PC."""
    if not old or not new or new["total"] <= old["total"]:
        return None
    return round(min(100.0, max(0.0, 100 * (1 - (new["idle"] - old["idle"]) / (new["total"] - old["total"])))), 1)


def build(f: dict) -> str:
    o = f.get("os") or {}
    return f"{o['build']}.{o['revision']}" if o.get("build") and o.get("revision") else ""


def bios(f: dict) -> str:
    return (f.get("hw") or {}).get("bios_version", "")


async def online_hours(rt, every: float) -> dict[str, dict[int, float]]:
    """Hours each PC was on over the last 7 and 30 days, from homeWatch's own history."""
    out: dict[str, dict[int, float]] = {}
    try:
        for days in (7, 30):
            x = f'hw_windows_pc_online{{site="{rt.cfg.site}"}}[{days}d]'
            q = f"avg_over_time({x}) * duration_over_time({x}, {3 * every:.0f}s) / 3600"
            for labels, _, v in await rt.metrics.query(q):
                out.setdefault(labels.get("pc", ""), {})[days] = v
    except Exception:  # noqa: BLE001 - only a line on the card; the checks go on
        return {}
    return out


def yes_no(v, yes="on", no="off") -> str:
    return "" if v is None else yes if v else no


def number(v) -> str:
    return "" if v is None else f"{v:.0f}"


# the card's rows that show an item of SKIP
_ITEM_OF = {"Activated": "activation", "Real-time protection": "defender", "Antivirus signatures": "defender",
            "Active threats": "defender", "Firewall": "firewall", "BitLocker": "bitlocker", "Secure Boot": "secure_boot",
            "TPM": "tpm", "UAC": "uac", "SMBv1": "smb1", "Failed logins (15 min)": "logins"}


def card(f: dict, on: bool, online: dict[int, float], skip: list[str]) -> list[tuple[str, list[tuple[str, object, str, bool]]]]:
    """The info card: [(heading, [(label, value, "" | ts | date | since, left out of the check)])]; an empty value is
    shown as a dash."""
    return [(heading, [(label, v, kind, _ITEM_OF.get(label) in skip) for label, v, kind in rows])
            for heading, rows in _card(f, on, online)]


def _card(f: dict, on: bool, online: dict[int, float]) -> list[tuple[str, list[tuple[str, object, str]]]]:
    if not f:
        return []
    hw, o, cpu, t = f["hw"], f["os"], f["cpu"], f["task"] or {}
    name, end = servicing.release(o.get("build", ""), o.get("product", ""))
    bitlocker = ", ".join(f"{v['volume']} {v['bitlocker']}" for v in f["volumes"] if v["bitlocker"])
    hours = " / ".join(f"{online[d]:.4g} h" if d in online else "–" for d in (7, 30)) if online else ""
    fw = t.get("firewall") or {}
    return [
        ("PC", [("Manufacturer", hw.get("system_vendor"), ""), ("Model", hw.get("product_name"), ""),
                ("Family", hw.get("product_family"), ""), ("SKU", hw.get("product_sku"), ""),
                ("Serial number", hw.get("product_serial"), ""), ("UUID", hw.get("product_uuid"), ""),
                ("Motherboard", " ".join(x for x in (hw.get("board_vendor"), hw.get("board_name"), hw.get("board_version")) if x), ""),
                ("BIOS", " ".join(x for x in (hw.get("bios_vendor"), hw.get("bios_version")) if x), ""),
                ("BIOS date / release", " / ".join(x for x in (hw.get("bios_date"), hw.get("bios_release")) if x), ""),
                ("Processor", cpu.get("name"), ""),
                ("Cores / threads", f"{cpu['cores']} / {cpu['threads']}" if cpu.get("cores") else "", ""),
                ("Memory", size(f["ram"]), "")]),
        ("Windows", [("Edition", o.get("product"), ""), ("Release", name or ("release unknown" if o else ""), ""),
                     ("Build", build(f), ""), ("Updates until", f"{end.day} {end:%b %Y}" if end else "", ""),
                     ("Installation type", o.get("install_type"), ""), ("Host name", o.get("host"), ""),
                     ("Domain", o.get("domain"), ""), ("Installed", o.get("installed"), "date"),
                     ("Last start", f["boot"], "ts"), ("Uptime", f["boot"] if on else None, "since"),
                     ("On in the last 7 / 30 days", hours, ""),
                     ("Activated", {"genuine": "yes", "": ""}.get(f["license"], "no"), "")]),
        ("Security", [("Real-time protection", yes_no(t.get("realtime")), ""), ("Antivirus signatures", t.get("signatures"), "ts"),
                      ("Active threats", number(t.get("threats_active")), ""),
                      ("Firewall", ", ".join(f"{k} {yes_no(v)}" for k, v in fw.items()), ""), ("BitLocker", bitlocker, ""),
                      ("Secure Boot", yes_no(t.get("secure_boot")), ""),
                      ("TPM", "none" if t.get("tpm_present") == 0 else yes_no(t.get("tpm_ready"), "ready", "not ready"), ""),
                      ("UAC", yes_no(t.get("uac")), ""), ("SMBv1", yes_no(t.get("smb1")), ""),
                      ("Failed logins (15 min)", number(t.get("logins")), ""),
                      ("Remote Desktop", yes_no(t.get("rdp")), ""), ("homeWatch's task ran", t.get("ts"), "ts"),
                      ("It couldn't read", ", ".join(x.replace("_", " ") for x in t.get("failed", [])) or ("nothing" if t else ""), "")]),
    ]


def disk_rows(f: dict) -> list[dict]:
    """Drives by letter, then the physical disks with what they report about themselves."""
    if not f:
        return []
    out = [{"name": v["volume"], "size": size(v["size"]), "state": f"{100 * (1 - v['free'] / v['size']):.0f} % full",
            "wear": None, "temp": None, "hours": None, "errors": None} for v in f["volumes"]]
    health = {re.sub(r"\D", "", d["disk"]): d for d in (f["task"] or {}).get("disks", [])}
    for d in f["drives"]:
        h = health.pop(re.sub(r"\D", "", d["id"]), {})
        out.append({"name": d["model"] or h.get("model") or d["id"], "size": size(d["size"]), "state": d["status"]} | _wear(h))
    return out + [{"name": h["model"] or f"disk {h['disk']}", "size": "", "state": ""} | _wear(h) for h in health.values()]


def _wear(h: dict) -> dict:
    return {"wear": h.get("wear"), "temp": h.get("temp"), "hours": h.get("hours"), "errors": h.get("uncorrected")}


plugin = WindowsModule()
