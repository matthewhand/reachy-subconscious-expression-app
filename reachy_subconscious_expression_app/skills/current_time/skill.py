"""Example skill: current_time.

Returns the host's current local time (or in a requested timezone via the
`tz` argument). Demonstrates the skill contract: top-level `run(**kwargs)`
returning a dict.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def run(tz: str | None = None) -> dict:
    if tz:
        try:
            zone = ZoneInfo(tz)
        except ZoneInfoNotFoundError:
            return {"ok": False, "error": f"unknown timezone {tz!r}",
                    "hint": "use an IANA name like 'Europe/London'"}
        now = datetime.now(zone)
    else:
        now = datetime.now().astimezone()
        zone = now.tzinfo

    return {
        "ok": True,
        "iso": now.isoformat(timespec="seconds"),
        "human": now.strftime("%H:%M on %A, %B %-d"),
        "timezone": str(zone),
    }
