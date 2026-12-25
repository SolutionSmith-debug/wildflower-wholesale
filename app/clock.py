"""One place that knows what time it is, so tests can move it."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo


def _real() -> datetime:
    return datetime.now(UTC)


_now: Callable[[], datetime] = _real
_zone = ZoneInfo("America/New_York")


def configure(timezone: str) -> None:
    global _zone
    _zone = ZoneInfo(timezone)


def set_source(source: Callable[[], datetime] | None) -> None:
    global _now
    _now = source or _real


def now() -> datetime:
    return _now()


def local_now() -> datetime:
    return _now().astimezone(_zone)


def today() -> date:
    return local_now().date()


def stamp(offset: timedelta = timedelta()) -> str:
    """UTC time as text. Sorts correctly and is what every table stores."""
    return (_now() + offset).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def to_local(value: str) -> datetime:
    parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    return parsed.astimezone(_zone)
