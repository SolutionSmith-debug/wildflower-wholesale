"""Delivery days and order cutoffs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from app import clock, db
from app.actors import Problem
from app.services import rules


@dataclass(frozen=True)
class DeliveryDay:
    day: date
    order_by: date


def _is_delivery_day(settings: dict[str, object], day: date) -> bool:
    skipped = settings["skip_dates"]
    assert isinstance(skipped, list)
    return day.weekday() == settings["delivery_weekday"] and day.isoformat() not in skipped


def upcoming(conn: db.Conn, count: int = 6) -> list[DeliveryDay]:
    """The next delivery days that can still be ordered for, soonest first."""
    settings = rules.everything(conn)
    notice = timedelta(days=int(settings["cutoff_days_before"]))
    today = clock.today()
    found: list[DeliveryDay] = []
    for ahead in range(400):
        day = today + timedelta(days=ahead)
        if _is_delivery_day(settings, day) and today <= day - notice:
            found.append(DeliveryDay(day, day - notice))
            if len(found) == count:
                break
    return found


def check(conn: db.Conn, day: date, *, late_ok: bool = False) -> None:
    """The office may squeeze in a late order. A store can't."""
    settings = rules.everything(conn)
    if not _is_delivery_day(settings, day) or day < clock.today():
        raise Problem("Pick one of the delivery days listed.")
    if not late_ok and day not in {option.day for option in upcoming(conn, 26)}:
        raise Problem("The cutoff for that delivery has passed. Pick a later day.")


def this_week(conn: db.Conn) -> date:
    """The delivery day the kitchen is working toward, even after its cutoff."""
    settings = rules.everything(conn)
    today = clock.today()
    for ahead in range(400):
        if _is_delivery_day(settings, today + timedelta(days=ahead)):
            return today + timedelta(days=ahead)
    return today
