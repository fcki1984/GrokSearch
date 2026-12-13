import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime

from fastmcp.exceptions import ToolError


DISPLAY_TZ = timezone(timedelta(hours=8))
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TIMESTAMP = re.compile(
    r"(?P<head>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2})"
    r"(?P<seconds>:(?P<sec>\d{2})(?:\.(?P<frac>\d{1,9}))?)?"
    r"(?P<tz>[Zz]|(?P<sign>[+-])(?P<tz_h>[01]\d|2[0-3]):?(?P<tz_m>[0-5]\d))"
)
_RFC_ZONE = re.compile(r"\s(?:UT|UTC|GMT|Z|[+-](?:[01]\d|2[0-3])[0-5]\d)$", re.IGNORECASE)


def _parse_iso_match(match: re.Match[str]) -> datetime:
    iso = match["head"]
    if match["sec"] is not None:
        iso += f":{match['sec']}"
        if match["frac"]:
            iso += f".{match['frac'][:6]}"
    if match["tz"] in ("Z", "z"):
        iso += "+00:00"
    else:
        iso += f"{match['sign']}{match['tz_h']}:{match['tz_m']}"
    return datetime.fromisoformat(iso)


def published_at(value: str) -> datetime | None:
    """Parse Tavily's RFC 2822 or ISO timestamps without guessing a missing zone."""
    if not value:
        return None
    try:
        if match := _TIMESTAMP.fullmatch(value):
            stamp = _parse_iso_match(match)
        elif _RFC_ZONE.search(value):
            stamp = parsedate_to_datetime(value)
        else:
            return None
        if stamp.tzinfo is not None:
            return stamp.astimezone(DISPLAY_TZ)
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def _bound(value: str | None, *, end: bool) -> datetime | None:
    if value is None:
        return None
    if _DATE.fullmatch(value):
        return datetime.combine(date.fromisoformat(value), time.max if end else time.min, DISPLAY_TZ)
    match = _TIMESTAMP.fullmatch(value)
    if not match:
        raise ValueError
    stamp = _parse_iso_match(match)
    if end and not match["seconds"]:
        stamp = stamp.replace(second=59, microsecond=999999)
    return stamp


@dataclass(frozen=True)
class PublicationWindow:
    start_date: str | None
    end_date: str | None
    start: datetime | None = None
    end: datetime | None = None

    @property
    def precise(self) -> bool:
        return self.start is not None or self.end is not None

    @classmethod
    def parse(cls, start_date: str | None, end_date: str | None) -> "PublicationWindow":
        try:
            start = _bound(start_date, end=False)
            end = _bound(end_date, end=True)
            if start and end and start > end:
                raise ToolError("start_date 不能晚于 end_date")
            if all(v is None or _DATE.fullmatch(v) for v in (start_date, end_date)):
                return cls(start_date, end_date)
            # Tavily only accepts calendar dates. Cover adjacent days across time zones.
            if start:
                start_date = (start.astimezone(timezone.utc).date() - timedelta(days=1)).isoformat()
            if end:
                end_date = (end.astimezone(timezone.utc).date() + timedelta(days=1)).isoformat()
            return cls(start_date, end_date, start, end)
        except (ValueError, OverflowError):
            raise ToolError("请使用 YYYY-MM-DD 或带时区的时间，例如 2026-01-01T10:55+08:00") from None

    def contains(self, stamp: datetime) -> bool:
        return (self.start is None or stamp >= self.start) and (self.end is None or stamp <= self.end)
