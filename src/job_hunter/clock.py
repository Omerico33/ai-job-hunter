"""The operational clock: today's date where the job search takes place.

Exclusions start and end on calendar dates, so "today" needs a fixed time zone:
a GitHub Actions runner uses UTC, where the date changes two or three hours
later than in Israel.
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

OPERATIONAL_TIME_ZONE = "Asia/Jerusalem"


def operational_today(now: datetime | None = None) -> date:
    """Return the current date in the operational time zone.

    Args:
        now: a time-zone-aware instant to convert instead of the system clock
            (for tests).

    Raises:
        ValueError: ``now`` has no time zone.
    """
    zone = ZoneInfo(OPERATIONAL_TIME_ZONE)
    if now is None:
        return datetime.now(zone).date()
    if now.tzinfo is None:
        raise ValueError("now must be time zone aware.")
    return now.astimezone(zone).date()
