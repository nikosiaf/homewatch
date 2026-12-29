"""One PC's /metrics (windows_exporter, plus the file homeWatch's task writes) as a plain dict.

Names and labels follow the windows_exporter v0.32.2 docs (docs/collector.*.md). What a PC doesn't report is None,
"" or left out, never a made-up "fine". The result is stored as JSON, so it holds plain values only.
"""

from __future__ import annotations

import math
import re

_LINE = re.compile(r'^([A-Za-z_:][\w:]*)(?:\{((?:[^"}]|"(?:\\.|[^"\\])*")*)\})?\s+(\S+)(?:\s+-?\d+)?\s*$')
_LABEL = re.compile(r'(\w+)="((?:\\.|[^"\\])*)"')
_ESCAPE = {"n": "\n"}
# what firmware makers leave in fields they didn't fill in
_PLACEHOLDERS = {"default string", "not specified", "not applicable", "to be filled by o.e.m.", "system product name",
                 "system manufacturer", "system serial number", "system version", "system sku", "sku", "none", "n/a",
                 "unknown", "0", "0.0"}
# the values each part of homeWatch's task writes
_SECTIONS = {"defender": ("realtime", "mode", "signatures", "threats_active", "threats_new"), "firewall": ("firewall",),
             "hardware_events": ("whea", "power"), "crashes": ("bsod", "crashes"), "devices": ("devices",),
             "disks": ("disks",), "secure_boot": ("secure_boot",), "tpm": ("tpm_present", "tpm_ready"),
             "smb1": ("smb1",), "settings": ("rdp", "uac"), "logins": ("logins",), "reboot": ("reboot",)}
MACHINE = ("system_vendor", "product_name", "product_family", "product_sku", "product_serial", "product_uuid",
           "bios_vendor", "bios_version", "bios_date", "bios_release", "board_vendor", "board_name", "board_version")


def metrics(text: str) -> dict[str, list[tuple[dict[str, str], float]]]:
    """Prometheus text format -> {metric: [(labels, value)]}; lines that aren't one, and NaN, are left out."""
    out: dict[str, list] = {}
    for raw in text.splitlines():
        m = _LINE.match(raw)
        if not m:
            continue
        try:
            value = float(m[3])
        except ValueError:
            continue
        if not math.isfinite(value):
            continue
        labels = {k: re.sub(r"\\(.)", lambda e: _ESCAPE.get(e[1], e[1]), v) for k, v in _LABEL.findall(m[2] or "")}
        out.setdefault(m[1], []).append((labels, value))
    return out


def clean(text: str) -> str:
    text = " ".join((text or "").split())
    return "" if text.lower() in _PLACEHOLDERS else text


def reading(text: str, watch: list[str]) -> dict:
    """watch: the services the admin wants running (only these are kept)."""
    m = metrics(text)

    def one(name):
        return next((v for _, v in m.get(name, [])), None)

    def by(name, label):
        return {lb.get(label, ""): v for lb, v in m.get(name, [])}

    def state(name, label, **match):
        """The label value whose series is 1, e.g. a drive's status."""
        return next((lb.get(label, "") for lb, v in m.get(name, [])
                     if v == 1 and all(lb.get(k) == x for k, x in match.items())), "")

    def labels(name):
        return next((lb for lb, _ in m.get(name, [])), {})

    collectors = {k: v == 1 for k, v in by("windows_exporter_collector_success", "collector").items()}
    info, host = labels("windows_os_info"), labels("windows_os_hostname")
    os_ = {"product": info.get("product", ""), "version": info.get("version", ""), "build": info.get("build_number", ""),
           "revision": info.get("revision", ""), "install_type": info.get("installation_type", ""),
           "host": host.get("hostname", ""), "domain": host.get("domain", ""),
           "installed": one("windows_os_install_time_timestamp_seconds")} if info else {}
    dmi = labels("windows_dmi_info")
    cpus = m.get("windows_cpu_info", [])
    busy = by_mode(m.get("windows_cpu_time_seconds_total", []))
    size, free = by("windows_logical_disk_size_bytes", "volume"), by("windows_logical_disk_free_bytes", "volume")
    kind = {lb.get("volume", ""): lb.get("type", "") for lb, _ in m.get("windows_logical_disk_info", [])}
    return {
        "collectors": collectors,
        "os": os_,
        "boot": one("windows_system_boot_time_timestamp"),
        "hw": {k: clean(dmi.get(k, "")) for k in MACHINE} if dmi else {},
        "cpu": {"name": clean(cpus[0][0].get("name", "")),
                "cores": int(sum(v for _, v in m.get("windows_cpu_info_core", []))),
                "threads": int(sum(v for _, v in m.get("windows_cpu_info_thread", [])))} if cpus else {},
        "cpu_time": busy,
        "ram": one("windows_memory_physical_total_bytes"),
        "ram_free": one("windows_memory_available_bytes"),
        # drives with a letter only: recovery and boot partitions are nearly full by design
        "volumes": [{"volume": v, "size": size[v], "free": free[v],
                     "bitlocker": state("windows_logical_disk_bitlocker_status", "status", volume=v)}
                    for v in sorted(size) if re.fullmatch(r"[A-Z]:", v) and v in free and size[v] > 0
                    and kind.get(v, "fixed") == "fixed"],
        "drives": [{"id": lb.get("device_id", ""), "model": clean(lb.get("model", "")),
                    "size": by("windows_diskdrive_size_bytes", "device_id").get(lb.get("device_id", "")),
                    "status": state("windows_diskdrive_status", "status", device_id=lb.get("device_id", ""))}
                   for lb, _ in m.get("windows_diskdrive_info", [])],
        "license": state("windows_license_status", "state"),
        "updates": _updates(m, collectors),
        "services": {w: _service(m, w) for w in watch},
        "task": _task(m, one, by, labels),
    }


def carry(was: dict, new: dict) -> dict:
    """new, with the last value of whatever couldn't be read this time. A task value carried over keeps the time it
    was written, in task["old"]."""
    out = new | {k: was[k] for k in ("os", "hw", "cpu", "ram", "boot", "license", "volumes", "drives", "updates")
                 if was.get(k) and not new[k]}
    if new["collectors"].get("service") is False:
        out["services"] = {s: st for s, st in was.get("services", {}).items() if s in new["services"]}
    old, task = was.get("task"), new["task"]
    if not task:
        out["task"] = old
    elif old:
        task, written = dict(task), {}
        for k in (k for section in task["failed"] for k in _SECTIONS.get(section, ())):
            if task[k] in (None, "", {}, []):
                task[k], written[k] = old[k], old.get("old", {}).get(k, old["ts"])
        out["task"] = task | {"old": written}
    return out


def by_mode(rows) -> dict | None:
    """CPU seconds since boot over all cores. Privileged time already holds the interrupt and DPC time."""
    if not rows:
        return None
    total = {k: sum(v for lb, v in rows if lb.get("mode") == k) for k in ("idle", "privileged", "user")}
    return {"idle": total["idle"], "total": sum(total.values())}


def _updates(m: dict, collectors: dict) -> dict | None:
    """None: not known (the collector failed, or its first search after a start isn't done yet)."""
    if collectors.get("update") is False or "windows_update_scrape_timestamp_seconds" not in m:
        return None
    published = {(lb.get("id"), lb.get("revision")): v for lb, v in m.get("windows_update_pending_published_timestamp", [])}
    pending = [{"title": lb.get("title", ""), "category": lb.get("category", ""), "severity": lb.get("severity", ""),
                "published": published.get((lb.get("id"), lb.get("revision")))}
               for lb, _ in m.get("windows_update_pending_info", []) if lb.get("deployment_action") == "installation"]
    installed = m.get("windows_update_last_installation_success_timestamp_seconds")
    return {"pending": pending, "installed": installed[0][1] if installed else None}


def _service(m: dict, wanted: str) -> str:
    """A service's state, "" when the PC lists no such service. wanted: its name, the name the Services console
    shows, or how one of them starts ("HASS.Agent" is the service hass.agent.svc, "HASS.Agent Satellite Service")."""
    w = wanted.casefold()
    shown = {lb.get("service", ""): lb.get("display_name", "") for lb, _ in m.get("windows_service_info", [])}
    names = {lb.get("service", "") for lb, _ in m.get("windows_service_state", [])}
    exact = [n for n in names if w in (n.casefold(), shown.get(n, "").casefold())]
    start = [n for n in names if n.casefold().startswith(w) or shown.get(n, "").casefold().startswith(w)]
    pick = exact or (start if len(start) == 1 else [])
    if not pick:
        return ""
    return next((lb.get("state", "") for lb, v in m["windows_service_state"] if v == 1 and lb.get("service") == pick[0]), "")


def _task(m: dict, one, by, labels) -> dict | None:
    """What homeWatch's PowerShell task wrote; a value it couldn't read is None."""
    ts = one("homewatch_task_timestamp_seconds")
    if ts is None:
        return None

    def disk(d):
        def val(what, zero_ok=True):
            v = next((v for lb, v in m.get(f"homewatch_disk_{what}", []) if lb == d), None)
            return None if v is None or (v == 0 and not zero_ok) else v
        return {"disk": d.get("disk", ""), "model": clean(d.get("model", "")), "wear": val("wear_percent"),
                "temp": val("temperature_celsius", zero_ok=False), "uncorrected": val("read_errors_uncorrected"),
                "hours": val("power_on_hours")}

    disks = []
    for what in ("wear_percent", "temperature_celsius", "read_errors_uncorrected", "power_on_hours"):
        disks += [lb for lb, _ in m.get(f"homewatch_disk_{what}", []) if lb not in disks]
    threats = by("homewatch_defender_threats", "state")
    return {
        "ts": ts,
        "failed": sorted(k for k, v in by("homewatch_task_section_success", "section").items() if v != 1),
        "realtime": one("homewatch_defender_realtime_enabled"),
        "mode": labels("homewatch_defender_running_mode_info").get("mode", ""),
        "signatures": one("homewatch_defender_signature_timestamp_seconds"),
        "threats_active": threats.get("active"), "threats_new": threats.get("detected_24h"),
        "firewall": by("homewatch_firewall_profile_enabled", "profile"),
        "whea": one("homewatch_whea_errors_24h"), "power": one("homewatch_unexpected_shutdowns_24h"),
        "bsod": one("homewatch_blue_screens_24h"),
        "crashes": {k: int(v) for k, v in by("homewatch_app_crashes_24h", "app").items()},
        "devices": [{"name": lb.get("device", ""), "code": lb.get("code", "")}
                    for lb, v in m.get("homewatch_device_problem", []) if v],
        "disks": [disk(d) for d in sorted(disks, key=lambda d: d.get("disk", ""))],
        "secure_boot": one("homewatch_secure_boot_enabled"),
        "tpm_present": one("homewatch_tpm_present"), "tpm_ready": one("homewatch_tpm_ready"),
        "smb1": one("homewatch_smb1_enabled"), "rdp": one("homewatch_remote_desktop_enabled"),
        "uac": one("homewatch_uac_enabled"), "logins": one("homewatch_failed_logins_15m"),
        "reboot": sorted(k for k, v in by("homewatch_reboot_required", "reason").items() if v),
    }
