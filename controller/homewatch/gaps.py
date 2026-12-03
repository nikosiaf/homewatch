"""homeWatch's own downtime. While homeWatch is stopped nothing is checked, so an outage that started and ended
in that time leaves no issue (a host restart takes homeWatch down with everything else). Each run notes that
homeWatch was alive; after a restart, a gap longer than a few runs is reported once, as a WARNING message and an
event, with what the devices did meanwhile (read in the first minutes after the restart)."""

from __future__ import annotations

import time
from datetime import datetime

from .engine import Event, timing, tz
from .modules import WARNING

ALIVE = "runtime.alive"  # the last run's time
STOPPED = "runtime.stopped"  # when homeWatch last shut down cleanly
PENDING = "runtime.gap"  # a gap waiting to be reported: {"from", "to", "clean", "boot"}
SETTLE = 300  # s: report this long after the restart, so the devices' own restarts have been read
MIN_GAP = 300  # s: shorter stops (an update, a quick restart: about a minute) are not worth a message
KEY = "homewatch.gap"
SEEN_KINDS = ("reboot", "on_battery", "on_mains", "line_down", "line_resync", "ppp_up", "gateway_up", "port_down")


def boot_time() -> float | None:
    """When this machine (VM or host) started, from the kernel; None when it can't be read."""
    try:
        with open("/proc/stat") as f:
            for row in f:
                if row.startswith("btime "):
                    return float(row.split()[1])
    except OSError:
        pass
    return None


def threshold(db) -> float:
    return max(2 * int(timing(db)["interval"]), MIN_GAP)


def alive(db, now: float) -> None:
    db.set(ALIVE, now)


def stopped(db, now: float | None = None) -> None:
    db.set(STOPPED, now or time.time())


def started(db, now: float | None = None, boot: float | None = None) -> dict | None:
    """At startup: remember a gap since the last run, if there was one worth reporting. Returns it."""
    now = now or time.time()
    last = db.get(ALIVE)
    clean = db.get(STOPPED)
    db.set(STOPPED, None)
    if not last or now - last < threshold(db) or db.get(PENDING):
        return None
    gap = {"from": last, "to": now, "clean": bool(clean and clean >= last),
           "boot": boot if boot and last < boot <= now else None}
    db.set(PENDING, gap)
    return gap


def _hm(ts: float, zone) -> str:
    return datetime.fromtimestamp(ts, zone).strftime("%H:%M")


def _span(seconds: float) -> str:
    m = round(seconds / 60)
    if m < 120:
        return f"{m} min"
    h = seconds / 3600
    return f"{h:.1f} h" if h < 48 else f"{h / 24:.1f} days"


def due(db, site: str, now: float | None = None) -> Event | None:
    """The message for a remembered gap, once SETTLE has passed; also stores it as an event."""
    now = now or time.time()
    gap = db.get(PENDING)
    if not gap or now - gap["to"] < SETTLE:
        return None
    db.set(PENDING, None)
    zone = tz(db)
    start, end = gap["from"], gap["to"]
    parts = [f"No checks ran from {_hm(start, zone)} to {_hm(end, zone)} ({_span(end - start)})"]
    parts.append("homeWatch was stopped cleanly (an update or a shutdown)" if gap["clean"] else
                 "homeWatch did not shut down cleanly (power, host or crash)")
    if gap.get("boot"):
        parts.append(f"the machine it runs on started at {_hm(gap['boot'], zone)}")
    seen = db.all(f"SELECT ts, device, detail FROM events WHERE site=? AND ts BETWEEN ? AND ? "
                  f"AND kind IN ({','.join('?' * len(SEEN_KINDS))}) ORDER BY ts LIMIT 8",
                  (site, start - 60, now, *SEEN_KINDS))
    if seen:
        parts.append("meanwhile: " + "; ".join(f"{r['detail']} ({_hm(r['ts'], zone)})" for r in seen))
    parts.append("problems that started and ended in that time were not seen")
    detail = ". ".join(p[0].upper() + p[1:] for p in parts) + "."
    db.run("INSERT INTO events(site,ts,module,device,kind,detail,exact,seen) VALUES(?,?,?,?,?,?,?,?)",
           (site, start, "homewatch", "homeWatch", "monitor_gap",
            f"homeWatch not running for {_span(end - start)}", 1, now))
    return Event("open", KEY, "homeWatch was not running", WARNING, WARNING, detail, start)
