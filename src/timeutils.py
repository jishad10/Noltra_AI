"""Deterministic local-date/time -> absolute UTC conversion.

Timezone arithmetic (especially DST) is unreliable to leave to a language
model's own mental math. The LLM only ever identifies the *pieces* - the naive
wall-clock date/time it read from a transcript or clarification answer, and
the IANA timezone it saw explicitly stated (if any) - and this module is the
one place that actually does the conversion, using the platform tz database.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_UTC = ZoneInfo("UTC")


def resolve_to_utc_iso8601(local_date: str | None, local_time: str | None, timezone_name: str | None) -> str | None:
    """Combine a naive `YYYY-MM-DD` date, an `HH:MM[:SS]` time, and an IANA
    timezone name into a strict ISO-8601 UTC timestamp (e.g.
    `"2026-09-15T09:00:00.000Z"`).

    Returns `None` if any piece is missing or invalid - callers must treat
    that as "ask a clarification question", never fall back to a guess.
    """
    if not local_date or not local_time or not timezone_name:
        return None
    try:
        naive = datetime.fromisoformat(f"{local_date}T{local_time}")
        zoned = naive.replace(tzinfo=ZoneInfo(timezone_name))
    except (ValueError, ZoneInfoNotFoundError):
        return None
    return zoned.astimezone(_UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
