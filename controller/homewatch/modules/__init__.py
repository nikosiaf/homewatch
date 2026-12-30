"""Monitoring modules. v0.1 ships one: internet."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

OK, WARNING, ERROR = 0, 1, 2
LEVEL_WORD = {OK: "OK", WARNING: "WARNING", ERROR: "ERROR"}

# (id, name, available in this release); the rest show greyed out as "coming soon"
CATALOG = [
    ("internet", "Internet line", True),
    ("speedport", "ISP modem", True),
    ("proxmox", "Proxmox VE", True),
    ("opnsense", "OPNsense", True),
    ("homeassistant", "Home Assistant", True),
    ("pbs", "Proxmox Backup Server", True),
    ("synology", "Synology NAS", True),
    ("mikrotik", "MikroTik", True),
    ("unifi", "UniFi", True),
    ("ups", "UPS (NUT)", True),
    ("docker", "Docker hosts", True),
    ("windows", "Windows PCs", True),
]


@dataclass(frozen=True)
class CheckDef:
    """A check a module offers. Thresholds are defaults; the admin can change them per check."""

    id: str
    name: str
    probe: str
    unit: str = ""
    warn: float | None = None
    error: float | None = None
    editable: tuple[str, ...] = ()  # which of "warn" / "error" the admin may edit
    lower_is_worse: bool = False  # e.g. line speed: below the threshold is bad
    help: str = ""
    default_on: bool = True
    todo: bool = False  # something to do (updates, firmware), not a problem: listed under To do, and a WARNING only
    #                     once it has waited "warn" days (see todo.py)


@dataclass
class Thresholds:
    warn: float | None
    error: float | None
    enabled: bool = True


@dataclass
class CheckResult:
    key: str
    name: str
    status: int
    detail: str
    value: float | None = None
    unit: str = ""
    suppressed_by: str | None = None  # the check whose failure explains this one
    extra: dict = field(default_factory=dict)
    unknown: bool = False  # OK only because nothing has been read yet: an open issue stays open
    observed_at: float | None = None  # when the reading behind this result was taken, if it can be reused between runs
    since: float | None = None  # when the data shows this level began (earlier than the run that saw it), if known

    @property
    def effective(self) -> int:
        """The level the engine alerts on: suppressed checks follow their root cause instead."""
        return OK if self.suppressed_by else self.status


def level(value: float | None, t: Thresholds, lower_is_worse: bool = False) -> int:
    """Map a value to OK / WARNING / ERROR against thresholds (None = that level is off)."""
    if value is None:
        return OK
    if lower_is_worse:
        if t.error is not None and value < t.error:
            return ERROR
        if t.warn is not None and value < t.warn:
            return WARNING
        return OK
    if t.error is not None and value >= t.error:
        return ERROR
    if t.warn is not None and value >= t.warn:
        return WARNING
    return OK


@dataclass
class DevEvent:
    """Something a device did, with its time: a reboot, a line resync, a port down, the UPS on battery.
    exact: the device told the time itself; else it is the time of the reading that saw it."""

    ts: float
    kind: str  # reboot | update | line_resync | on_battery | on_mains | port_down | gateway_down | gateway_up
    device: str
    detail: str
    exact: bool = True


REBOOT_SLACK = 300  # s: a boot time that moved less than this is the same boot (rounded uptimes, clock drift)


_PLANNED = re.compile(r": (firmware update .+) \(planned\)$")


def planned_update(detail: str | None) -> str:
    """'firmware update RouterOS 7.25.1 -> 7.25.2' when a reboot event's detail says it came with a firmware
    update (see booted), else ''."""
    m = _PLANNED.search(detail or "")
    return m[1] if m else ""


def booted(prev: dict, key: str, boot: float | None, device: str, what: str, events: list,
           versions: dict | None = None) -> None:
    """Remember a device's boot time in prev[key]; a later one is a reboot (the first reading only remembers).
    versions: what the device runs now ({"RouterOS": "7.25.2", ...}), remembered in prev[key + ":versions"]; a
    reboot after which one of them differs from before it was a planned firmware update and says so. A version
    not read now, or never seen before the reboot, tells nothing: that reboot stays an ordinary one."""
    if not boot:
        return
    vkey = f"{key}:versions"
    before = prev.get(vkey) or {}
    now = {k: str(v).strip() for k, v in (versions or {}).items() if v is not None and str(v).strip()}
    old = prev.get(key)
    if old is not None and boot - old > REBOOT_SLACK:
        changed = [f"{k} {before[k]} -> {v}" for k, v in now.items() if before.get(k) and before[k] != v]
        events.append(DevEvent(boot, "reboot", device, f"{what} restarted"
                               + (f": firmware update {', '.join(changed)} (planned)" if changed else "")))
    if old is None or abs(boot - old) > REBOOT_SLACK:
        prev[key] = boot
    if now:
        prev[vkey] = before | now


def ago(seconds: float) -> str:
    return f"{seconds / 60:.0f} min ago" if seconds < 5400 else f"{seconds / 3600:.0f} h ago"


def reboots(events, uptimes: list[tuple[float, str]], t: Thresholds, now: float, word: str = "reboot"):
    """The "Reboots (24 h)" check from the module's device events: (status, detail, value).
    uptimes: (seconds, device name) now, for the "shortest uptime" note when nothing rebooted.
    A reboot for a planned firmware update (see booted) is named but not counted."""
    recent = [e for e in events if e["kind"] == "reboot" and now - e["ts"] <= 86400]
    seen = sorted((e["ts"], e["device"]) for e in recent if not planned_update(e.get("detail")))
    planned = sorted((e["ts"], e["device"]) for e in recent if planned_update(e.get("detail")))
    note = ("; planned: firmware update on " + ", ".join(f"{dev} {ago(now - ts)}" for ts, dev in planned[-4:])
            + (" …" if len(planned) > 4 else "")) if planned else ""
    n = len(seen)
    if n:
        what = ", ".join(f"{dev} {ago(now - ts)}" for ts, dev in seen[-4:]) + (" …" if n > 4 else "")
        return level(n, t), f"{n} {word}{'s' if n != 1 else ''} in 24 h: {what}{note}", n
    if planned:
        return OK, f"no unplanned {word}s in 24 h{note}", 0
    if uptimes:
        up, name = min(uptimes)
        return OK, f"no {word}s in 24 h; shortest uptime {name} {up / 86400:.1f} days", 0
    return OK, f"no {word}s in 24 h", 0


def forecast_def(what: str) -> CheckDef:
    return CheckDef("forecast", "Full in", "api", unit="days", warn=30, error=7, editable=("warn", "error"),
                    lower_is_worse=True,
                    help=f"Days until the first {what} is full, at the rate it filled over the last 7 days. "
                         "OK when nothing is growing.")


FORECAST_SPAN = "7d"
FORECAST_MAX = 3650  # days: anything later is "not within 10 years"


async def forecast(rt, used: str, total: str, label: str) -> dict[str, float] | None:
    """{label value: days until full} for what grew over FORECAST_SPAN; None when the store can't be asked."""
    sel = f'{{site="{rt.cfg.site}"}}'
    # the latest size within 20 minutes: devices are read every few minutes, a plain "now" may find nothing
    q = (f"(last_over_time({total}{sel}[20m]) - last_over_time({used}{sel}[20m])) "
         f"/ (deriv({used}{sel}[{FORECAST_SPAN}]) > 0) / 86400")
    try:
        return {labels.get(label, "?"): max(0.0, v) for labels, _, v in await rt.metrics.query(q)}
    except Exception:  # noqa: BLE001 - a forecast is extra; the module's own checks go on
        return None


def forecast_result(key: str, days: dict[str, float] | None, t: Thresholds) -> CheckResult:
    if days is None:
        return CheckResult(key, "Full in", OK, "no forecast (history store not readable)", None, "days", unknown=True)
    if not days:
        return CheckResult(key, "Full in", OK, f"nothing grew over the last {FORECAST_SPAN.removesuffix('d')} days", None,
                           "days")
    name, d = min(days.items(), key=lambda x: x[1])
    lv = level(d, t, lower_is_worse=True)
    when = f"in {d:.0f} days" if d < FORECAST_MAX else "not within 10 years"
    others = len(days) - 1
    return CheckResult(key, "Full in", lv, f"{name} full {when}" + (f" (the soonest of {len(days)})" if others else ""),
                       round(min(d, FORECAST_MAX), 1), "days")


class Module:
    """What the runtime and the web pages need from a module."""

    id = ""
    name = ""
    checks: list[CheckDef] = []
    description = ""  # shown on the Help page, with setup
    setup: list[tuple[str, str]] = []  # ("text" | "code", content)
    setup_title = "First create a read-only account for homewatch"
    destination_keys = ("url", "host", "port", "devices")  # settings that decide where credentials go
    transport_keys = ("https", "verify")  # settings that protect them on the way, on or off
    icon = "server"  # the Status page tile's line icon (static/icons in _icons.html)
    headline: tuple[str, str] = ("", "")  # (check id, label): the number the Status tile shows big, with its 24 h line
    events_24h: tuple = ()  # this module's device events of the last 24 h (ts, device, kind, detail), set each run

    def series(self, site: str) -> list[str]:
        """The latest reading as detailed metrics (Influx line protocol, one line per device/port/guest...),
        written to VictoriaMetrics for the Grafana dashboards. Names: hw_<module>_<what>, field = the value.
        Called once per new reading (see reading_ts); [] when the module keeps nothing."""
        return []

    def live(self, text: str, settings: dict) -> str:
        """A check's help or built-in "What to do" text, with the limits of these settings filled in."""
        return text

    def load(self, rt) -> dict:
        raise NotImplementedError

    def transport(self, rt) -> tuple[str, bool] | None:
        """How the connection to the device is protected and whether that is good enough; None: it has no device."""
        return None

    def is_set_up(self, rt) -> bool:
        return self.configured(rt) if hasattr(self, "configured") else True

    def observed(self, results: list[CheckResult]) -> bool:
        """Did this run really see the device? The module's first check says whether it could be read."""
        root = next((r for r in results if r.key == f"{self.id}.{self.checks[0].id}"), None)
        if root is None:
            return any(not r.suppressed_by for r in results)
        return root.status == OK and not root.unknown and not root.suppressed_by

    def reading_ts(self, rt) -> float | None:
        """When the latest reading was taken, for modules that keep one between runs."""
        return (getattr(self, "snap_ts", 0) or None) if getattr(self, "snap", None) else None

    def refresh_soon(self, rt) -> None:
        """A kept reading showed a change: read again for the next run, so that a new reading confirms it."""
        if hasattr(self, "snap_ts"):
            self.snap_ts = 0

    def device_events(self, rt, prev: dict) -> list[DevEvent]:
        """What the devices did since the previous reading (reboots, a line resync, the UPS on battery...).
        Called once per new reading; prev is this module's memory between readings, kept by the runtime
        (change it in place). [] when the module has nothing to tell."""
        return []

    def secret_keys(self) -> list[str]:
        """Names of the module's entries in the encrypted secrets."""
        return []

    def forget_credentials(self, rt) -> None:
        for k in self.secret_keys():
            rt.secrets.delete(k)

    def imported(self, settings: dict) -> tuple[dict, str]:
        """Settings from an imported file, held to the rules of the module's form: (what to store, what is wrong)."""
        return settings, ""

    def enabled(self, settings: dict) -> bool:
        return bool(settings.get("enabled", True))

    async def readings(self, rt, settings: dict, now: float):
        raise NotImplementedError

    def evaluate(self, settings: dict, thresholds: dict, readings) -> list[CheckResult]:
        raise NotImplementedError

    def save(self, rt, form: dict, user) -> str:
        """Validate and store the settings form; return an error message or ''."""
        raise NotImplementedError

    def page_ctx(self, rt) -> dict:
        return {}

    def loops(self, rt) -> list:
        """Coroutines to run in the background (collectors)."""
        return []
