"""Time helpers. All stored timestamps are canonical UTC strings: YYYY-MM-DDTHH:MM:SSZ.

Date-only inputs (YYYY-MM-DD) are interpreted as the END of that day in
America/Los_Angeles (a deadline "Dec 18" means Dec 18 23:59:59 Pacific).
"""
from __future__ import annotations

import datetime as _dt
from zoneinfo import ZoneInfo

LA = ZoneInfo("America/Los_Angeles")
UTC = _dt.timezone.utc


def now_utc() -> _dt.datetime:
    return _dt.datetime.now(UTC).replace(microsecond=0)


def parse_when(value, *, date_only_end_of_day: bool = True) -> _dt.datetime | None:
    """Parse ISO-8601 date or datetime into an aware UTC datetime.

    Naive datetimes are interpreted as America/Los_Angeles local time.
    """
    if value is None or value == "":
        return None
    if isinstance(value, _dt.datetime):
        dt = value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=LA)
        return dt.astimezone(UTC).replace(microsecond=0)
    if isinstance(value, _dt.date):
        value = value.isoformat()
    s = str(value).strip()
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        d = _dt.date.fromisoformat(s)
        if date_only_end_of_day:
            local = _dt.datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=LA)
        else:
            local = _dt.datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=LA)
        return local.astimezone(UTC)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = _dt.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=LA)
    return dt.astimezone(UTC).replace(microsecond=0)


def iso(value) -> str | None:
    """Canonical UTC string for storage."""
    dt = parse_when(value)
    if dt is None:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:
    return now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")


def to_la(value) -> _dt.datetime | None:
    dt = parse_when(value)
    return dt.astimezone(LA) if dt else None


def la_str(value) -> str:
    dt = to_la(value)
    return dt.strftime("%Y-%m-%d %H:%M %Z") if dt else "-"


def la_day_bounds(now: _dt.datetime, days_back: int = 0):
    """Return (start_utc, end_utc) for the LA calendar day `days_back` days before now."""
    local = now.astimezone(LA)
    day = local.date() - _dt.timedelta(days=days_back)
    start = _dt.datetime(day.year, day.month, day.day, tzinfo=LA)
    end = start + _dt.timedelta(days=1)
    return start.astimezone(UTC), end.astimezone(UTC)


def la_period_start(now: _dt.datetime, period: str) -> _dt.datetime:
    """Start (UTC) of 'today', 'week' (rolling 7 LA days incl. today), 'month' (rolling 30), 'calendar_month'."""
    local = now.astimezone(LA)
    today = _dt.datetime(local.year, local.month, local.day, tzinfo=LA)
    if period == "today":
        start = today
    elif period == "week":
        start = today - _dt.timedelta(days=6)
    elif period == "month":
        start = today - _dt.timedelta(days=29)
    elif period == "calendar_month":
        start = _dt.datetime(local.year, local.month, 1, tzinfo=LA)
    else:
        raise ValueError(f"unknown period {period}")
    return start.astimezone(UTC)
