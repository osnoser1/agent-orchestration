"""Quota reset dates, relative times and local time zones."""

import re
from datetime import timedelta, timezone, date
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


# ---------- assets edits & reset parsing ----------
def _relative_reset(msg, now):
    rel = re.search(
        r"(?:resets?|try again)\s+in\s+((?:\d+\s*(?:days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)(?![A-Za-z])(?:[\s,]+(?:and\s+)?)?)+)",
        msg,
        re.IGNORECASE,
    )
    if rel:
        unit_map = {"d": "days", "h": "hours", "m": "minutes", "s": "seconds"}
        kw = {"days": 0, "hours": 0, "minutes": 0, "seconds": 0}
        for num, unit in re.findall(
            r"(\d+)\s*(days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)(?![A-Za-z])",
            rel.group(1),
            re.IGNORECASE,
        ):
            kw[unit_map[unit[0].lower()]] += int(num)
        if any(kw.values()):
            return now + timedelta(**kw)
    return None


def _valid_local_instants(wall, tz):
    instants = [wall.replace(tzinfo=tz, fold=fold).astimezone(timezone.utc) for fold in (0, 1)]
    return [instant for instant in instants if instant.astimezone(tz).replace(tzinfo=None) == wall]


def _quota_reset_zone(name):
    if isinstance(name, str):
        try:
            return ZoneInfo(name)
        except (ValueError, ZoneInfoNotFoundError):
            pass
    return None


def _absolute_reset(core, msg, now, *, time_zone=None):
    tzm = re.search(r"\((UTC|GMT|[A-Za-z_][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+)+)\)", msg)
    explicit_zone = _quota_reset_zone(tzm.group(1)) if tzm else None
    tz = explicit_zone or now.tzinfo

    # 2. ISO date or datetime: "2026-12-01" or "2026-12-01 08:30" or "2026-12-01T08:30:00+00:00"
    m = re.search(r"(\d{4}-\d{2}-\d{2})(?:[T\s](\d{1,2}):(\d{2})(?::(\d{2}))?(Z|[+-]\d{2}:?\d{2})?)?", msg)
    if m:
        d = date.fromisoformat(m.group(1))
        if m.group(2) is not None:
            hh, mm, ss = int(m.group(2)), int(m.group(3)), int(m.group(4) or 0)
            if m.group(5):
                iso = f"{m.group(1)}T{hh:02d}:{mm:02d}:{ss:02d}{m.group(5)}"
                return core.parse_time(iso, now)
            return core.datetime(d.year, d.month, d.day, hh, mm, ss, tzinfo=tz)
        return core.datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=tz)

    # 3. Named month with time (12h AM/PM or 24h HH:MM)
    m = re.search(
        r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s*(\d{4})?,?\s*(?:at\s*)?(\d{1,2})(?::(\d{2}))?\s*([AaPp][Mm])\b",
        msg,
    )
    if m:
        mon, day, yr, hh, mm, ap = m.groups()
        h = int(hh) % 12 + (12 if ap.lower() == "pm" else 0)
        month = core.datetime.strptime(mon, "%b").month
        year = int(yr) if yr else now.year
        t = core.datetime(year, month, int(day), h, int(mm or 0), tzinfo=tz)
        if not yr and t <= now:
            t = t.replace(year=year + 1)
        return t

    m = re.search(
        r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s*(\d{4})?,?\s*(?:at\s*)?(\d{1,2}):(\d{2})\b",
        msg,
    )
    if m:
        mon, day, yr, hh, mm = m.groups()
        month = core.datetime.strptime(mon, "%b").month
        year = int(yr) if yr else now.year
        t = core.datetime(year, month, int(day), int(hh), int(mm), tzinfo=tz)
        if not yr and t <= now:
            t = t.replace(year=year + 1)
        return t

    # 4. Date-only named month -> end of that day (23:59:59)
    m = re.search(
        r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(\d{4}))?\b",
        msg,
    )
    if m:
        mon, day, yr = m.groups()
        month = core.datetime.strptime(mon, "%b").month
        year = int(yr) if yr else now.year
        t = core.datetime(year, month, int(day), 23, 59, 59, tzinfo=tz)
        if not yr and t <= now:
            t = t.replace(year=year + 1)
        return t

    return _time_only_reset(core, msg, now, explicit_zone if tzm else _quota_reset_zone(time_zone),
                            explicit=tzm is not None)


def _time_only_reset(core, msg, now, tz, *, explicit=False):
    if tz is None:
        return None
    if explicit:
        prefix, suffix = r"\bresets?\s+(?:at\s+)?", r"\s*\("
    else:
        prefix = r"\b(?:resets?\s+(?:at\s+)?|try again at\s+)"
        suffix = r"(?=[^\S\r\n]*(?:$|[\r\n·•]|[.!;,](?:\s|$)))"
    m = re.search(prefix + r"(\d{1,2})(?::(\d{2}))?\s*([ap]m)?" + suffix, msg, re.IGNORECASE)
    if not m:
        return None
    hour, minute, meridiem = m.groups()
    if minute is None and meridiem is None:
        return None
    hour, minute = int(hour), int(minute or 0)
    if minute > 59 or (meridiem and not 1 <= hour <= 12) or (not meridiem and hour > 23):
        return None
    if meridiem:
        hour = hour % 12 + (12 if meridiem.lower() == "pm" else 0)
    local = now.astimezone(tz)
    # Round-trip each fold; nonexistent wall times advance to the first valid minute.
    for day_offset in range(3):
        day = local.date() + timedelta(days=day_offset)
        wall = core.datetime(day.year, day.month, day.day, hour, minute)
        for offset in range(1441):
            valid = _valid_local_instants(wall + timedelta(minutes=offset), tz)
            future = [instant for instant in valid if instant > now]
            if future:
                return min(future).astimezone(tz)
            if valid:
                break
    return None


def parse_reset(core, msg, now, *, time_zone=None):
    return _relative_reset(msg, now) or _absolute_reset(core, msg, now, time_zone=time_zone)
