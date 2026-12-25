"""Money, the calendar, settings and the audit log."""

import sqlite3
from datetime import date
from pathlib import Path

import pytest

from app import config, money
from app.actors import NotAllowed, Problem
from app.services import calendar, rules


@pytest.mark.parametrize(
    ("text", "cents"), [("60", 6000), ("$1,234.50", 123450), ("0.05", 5), ("19.9", 1990)]
)
def test_amounts_become_whole_cents(text, cents):
    assert money.parse(text) == cents


@pytest.mark.parametrize("text", ["", "-5", "1.234", "abc", "1e5", "٣", "99999999"])
def test_bad_amounts_are_refused(text):
    with pytest.raises(money.BadAmount):
        money.parse(text)


def test_quickbooks_amounts():
    assert money.from_api(235.1) == 23510
    with pytest.raises(money.BadAmount):
        money.from_api(1.005)


def test_showing_money():
    assert money.show(-123456) == "-$1,234.56"
    assert money.short(24000) == "$240"
    assert money.short(24050) == "$240.50"
    assert money.plain(5) == "0.05"


def test_only_the_delivery_weekday_is_offered(world):
    days = calendar.upcoming(world.conn)
    assert days[0].day == date(2027, 3, 5)
    assert {option.day.weekday() for option in days} == {4}


def test_cutoff_moves_to_next_week(world):
    world.clock.forward(days=3)  # Thursday, the last day to order
    assert calendar.upcoming(world.conn)[0].day == date(2027, 3, 5)
    world.clock.forward(days=1)
    assert calendar.upcoming(world.conn)[0].day == date(2027, 3, 12)
    with pytest.raises(Problem, match="cutoff"):
        calendar.check(world.conn, date(2027, 3, 5))
    calendar.check(world.conn, date(2027, 3, 5), late_ok=True)


def test_skipped_weeks(world):
    rules.save(world.conn, world.owner, {"skip_dates": ["2027-03-05"]})
    assert calendar.upcoming(world.conn)[0].day == date(2027, 3, 12)
    with pytest.raises(Problem):
        calendar.check(world.conn, date(2027, 3, 5), late_ok=True)


def test_settings_are_checked(world):
    for bad in ({"min_cases": 0}, {"min_cases": "2"}, {"nope": 1}, {"auto_receipt": "maybe"}):
        with pytest.raises(Problem):
            rules.save(world.conn, world.owner, bad)
    with pytest.raises(Problem, match="second reminder"):
        rules.save(world.conn, world.owner, {"reminder2_days": 3})
    with pytest.raises(NotAllowed):
        rules.save(world.conn, world.staff, {"min_cases": 3})


@pytest.mark.parametrize("sql", ["UPDATE audit_log SET summary = 'x'", "DELETE FROM audit_log"])
def test_the_audit_log_cannot_be_changed(world, sql):
    world.order()
    with pytest.raises(sqlite3.IntegrityError, match="cannot be changed"):
        world.conn.execute(sql)


@pytest.mark.parametrize(
    "changes",
    [
        {"secret": "short"},
        {"base_url": "http://orders.example.com"},
        {"base_url": "https://orders.example.com", "demo": True},
        {"demo": True, "qbo_env": "sandbox"},
        {"demo": True, "mail_mode": "graph"},
        {"qbo_env": "live"},
        {"qbo_env": "production"},
        {"mail_mode": "graph"},
        {"mail_mode": "smtp"},
    ],
)
def test_unsafe_servers_refuse_to_start(changes):
    good = {"base_url": "http://localhost:8000", "data_dir": Path("x"), "secret": "s" * 40}
    config.check(config.Config(**good))
    with pytest.raises(config.ConfigError):
        config.check(config.Config(**{**good, **changes}))
