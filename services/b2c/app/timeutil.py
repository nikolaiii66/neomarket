"""RFC 3339 date-time handling shared by models, request schemas and responses.

* ``UTCDateTime`` — SQLite has no time zone type: values are stored as naive UTC and come back
  as **aware UTC**, so every response renders an offset (``+00:00``) as OpenAPI ``date-time``
  (RFC 3339 §5.6) requires.
* ``parse_rfc3339`` — the full RFC 3339 ``date-time`` grammar: ASCII digits only, ``T``/``t``
  separator, mandatory seconds, optional fraction, ``Z``/``z``/``±hh:mm`` offset, calendar
  validation and the leap second ``:60`` (only where it can occur: 23:59:60 UTC). A leap second
  is normalized to the next second, the instant Python ``datetime`` can represent.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import DateTime
from sqlalchemy.types import TypeDecorator

_RFC3339_RE = re.compile(
    r"^(?P<y>[0-9]{4})-(?P<mo>[0-9]{2})-(?P<d>[0-9]{2})[Tt]"
    r"(?P<h>[0-9]{2}):(?P<mi>[0-9]{2}):(?P<s>[0-9]{2})(?:\.(?P<f>[0-9]+))?"
    r"(?P<off>[Zz]|[+-][0-9]{2}:[0-9]{2})$"
)


def parse_rfc3339(value: object, *, field_name: str = "occurred_at") -> datetime:
    """Parse an RFC 3339 ``date-time`` string into an aware datetime, or raise ``ValueError``."""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be an RFC 3339 date-time string")
    m = _RFC3339_RE.match(value)
    if not m:
        raise ValueError(
            f"{field_name} must be RFC 3339 date-time with seconds and timezone "
            f"(YYYY-MM-DDThh:mm:ss[.fff]Z|±hh:mm)"
        )
    off = m["off"]
    if off in {"Z", "z"}:
        tz = timezone.utc
    else:
        oh, om = int(off[1:3]), int(off[4:6])
        if oh > 23 or om > 59:
            raise ValueError(f"{field_name} has an invalid timezone offset")
        delta = timedelta(hours=oh, minutes=om)
        tz = timezone(delta if off[0] == "+" else -delta)
    second = int(m["s"])
    leap = second == 60
    if second > 60:
        raise ValueError(f"{field_name} has an invalid second")
    frac = m["f"] or ""
    micro = int((frac + "000000")[:6]) if frac else 0
    try:
        parsed = datetime(
            int(m["y"]),
            int(m["mo"]),
            int(m["d"]),
            int(m["h"]),
            int(m["mi"]),
            59 if leap else second,
            micro,
            tzinfo=tz,
        )
    except ValueError as exc:
        raise ValueError(f"{field_name} must be a valid RFC 3339 date-time") from exc
    if leap:
        utc = parsed.astimezone(timezone.utc)
        if (utc.hour, utc.minute) != (23, 59):
            raise ValueError(f"{field_name}: a leap second can only occur at 23:59:60 UTC")
        parsed = parsed.replace(microsecond=0) + timedelta(seconds=1)
    return parsed


def as_utc(value: datetime | None) -> datetime | None:
    """Aware UTC (naive values are treated as UTC, the storage convention)."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class UTCDateTime(TypeDecorator):
    """Stores naive UTC; always returns aware UTC (SQLite drops tzinfo on read)."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, datetime) and value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, str):  # pragma: no cover - raw text in legacy rows
            value = datetime.fromisoformat(value)
        return as_utc(value)
