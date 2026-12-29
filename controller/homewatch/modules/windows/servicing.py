"""When Microsoft stops updating each Windows 11 release, and when the monthly updates come out.

Dates from Microsoft (read 2026-12-29); a new release is one more line in RELEASES:
https://learn.microsoft.com/en-us/windows/release-health/windows11-release-information
https://learn.microsoft.com/en-us/lifecycle/products/windows-11-home-and-pro
https://learn.microsoft.com/en-us/lifecycle/products/windows-11-enterprise-and-education
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta


@dataclass(frozen=True)
class Release:
    name: str
    released: date
    home_pro: date  # last day of updates: Home, Pro, Pro Education, Pro for Workstations
    enterprise: date  # Enterprise, Education, IoT Enterprise, Enterprise multi-session
    ltsc: date | None = None  # Enterprise LTSC
    iot_ltsc: date | None = None  # IoT Enterprise LTSC (the only one with extended support)


RELEASES = {
    22000: Release("21H2", date(2021, 10, 4), date(2023, 10, 10), date(2024, 10, 8)),
    22621: Release("22H2", date(2022, 9, 20), date(2024, 10, 8), date(2025, 10, 14)),
    22631: Release("23H2", date(2023, 10, 31), date(2025, 11, 11), date(2026, 11, 10)),
    26100: Release("24H2", date(2024, 10, 1), date(2026, 10, 13), date(2027, 10, 12), date(2029, 10, 9), date(2034, 10, 10)),
    26200: Release("25H2", date(2025, 9, 30), date(2027, 10, 12), date(2028, 10, 10)),
    28000: Release("26H1", date(2026, 2, 10), date(2028, 3, 14), date(2029, 3, 13)),
    26300: Release("26H2", date(2026, 9, 29), date(2028, 10, 10), date(2029, 10, 9)),
}


def release(build: str, product: str) -> tuple[str, date | None]:
    """(release name, last day of updates) of a Windows build and edition; ("", None) for a build not listed here,
    (name, None) for an edition not listed here."""
    r = RELEASES.get(int(build)) if str(build).isdigit() else None
    if r is None:
        return "", None
    p = f" {product.lower()} "
    if "ltsc" in p:
        return r.name, r.iot_ltsc if " iot " in p else r.ltsc
    if " home " in p or " pro " in p:  # before Education: "Pro Education" follows Pro
        return r.name, r.home_pro
    if " enterprise " in p or " education " in p:
        return r.name, r.enterprise
    return r.name, None


def patch_tuesday(year: int, month: int) -> date:
    """The second Tuesday of a month, when Microsoft releases the security updates."""
    first = date(year, month, 1)
    return first + timedelta(days=(1 - first.weekday()) % 7 + 7)


def next_patch_tuesday(today: date) -> date:
    this = patch_tuesday(today.year, today.month)
    return this if today <= this else patch_tuesday(today.year + today.month // 12, today.month % 12 + 1)


def just_released(today: date, days: int = 3) -> bool:
    """On a Patch Tuesday or in the days after it: PCs are still fetching the new updates."""
    return 0 <= (today - patch_tuesday(today.year, today.month)).days <= days
