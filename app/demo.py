"""Fills a practice portal with half a year of made-up business, using the real code paths."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app import clock, db, loading
from app.actors import Actor
from app.config import Config
from app.integrations.mail import FolderMail
from app.integrations.practice_books import PracticeBooks
from app.services import autopilot, calendar, catalog, orders, people, stores
from app.services.connection import Connection
from app.services.jobs import Tools

HERE = Path(__file__).parent.parent
OWNER = Actor("owner", "Sample Owner", 1)

# store: (days between orders, days until it pays, days ago it stopped ordering)
HABITS = {
    "Marigold Market": (14, 9, 0),
    "Foxglove Hotel": (21, 24, 0),
    "Poppy Lane Deli": (28, 40, 0),
    "Bluebell Café": (21, 1, 55),
}


class _Clock:
    """Lets the demo live through the past few months in a second or two."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now


def _picker(seed: int | str) -> random.Random:
    """The same made-up orders every time."""
    return random.Random(seed)  # noqa: S311


def fill(conn: db.Conn, config: Config) -> None:
    loading.load(conn, HERE / "demo", config.data_dir)
    for name, role in (("Sample Owner", "owner"), ("Sample Helper", "staff")):
        email = f"{role}@wildflower.example"
        people.add_user(conn, people.SYSTEM_SETUP, name, email, role)
    books = Connection(config).books(conn)
    assert isinstance(books, PracticeBooks)
    tools = Tools(config, books, FolderMail(config.data_dir / "sent-mail"))
    end = datetime.now(UTC)
    start = (end - timedelta(days=170)).replace(hour=14, minute=0, second=0)
    watch = _Clock(start)
    clock.set_source(watch)
    try:
        for day in range(170):
            watch.now = start + timedelta(days=day)
            _one_day(conn, tools, books, 170 - day)
        watch.now = end - timedelta(hours=1)
        _today(conn, tools)
    finally:
        clock.set_source(None)


def _one_day(conn: db.Conn, tools: Tools, books: PracticeBooks, days_ago: int) -> None:
    for company in db.rows(conn, "SELECT * FROM companies"):
        every, _, stopped = HABITS.get(company["name"], (0, 0, 0))
        if every and days_ago % every == 0 and days_ago > max(stopped, 5):
            _order(conn, company, _picker(days_ago * 100 + company["id"]))
    _approve_waiting(conn)
    _deliver(conn)
    autopilot.work(conn, tools)
    _pay(conn, books)
    autopilot.check_payments(conn, tools)
    autopilot.daily(conn, tools)
    _send_held(conn)
    autopilot.work(conn, tools)


def _order(conn: db.Conn, company: db.Row, pick: random.Random) -> int:
    buyer = stores.contacts(conn, OWNER, company["id"])[0]
    actor = Actor("store", buyer["name"], buyer["id"], company["id"])
    offers = [offer for offer in catalog.offers(conn, company["id"]).values() if not offer.batch_id]
    cart = {offer.product_id: pick.randint(1, 2) for offer in pick.sample(offers, 3)}
    return orders.place(
        conn,
        actor,
        orders.Request(
            company_id=company["id"],
            location_id=pick.choice(stores.locations(conn, actor, company["id"]))["id"],
            deliver_on=calendar.upcoming(conn, 1)[0].day,
            cart=cart,
            submit_key=f"demo-{company['id']}-{clock.stamp()}",
        ),
    )


def _approve_waiting(conn: db.Conn) -> None:
    for row in db.rows(conn, "SELECT id FROM orders WHERE status = 'submitted'"):
        order = orders.get(conn, OWNER, row["id"])
        orders.approve(conn, OWNER, row["id"], orders.content_hash(conn, order))


def _deliver(conn: db.Conn) -> None:
    for row in db.rows(
        conn,
        "SELECT id FROM orders WHERE status = 'approved' AND delivered_at IS NULL"
        " AND deliver_on <= ?",
        clock.today().isoformat(),
    ):
        orders.mark(conn, OWNER, row["id"], "packed", True)
        orders.mark(conn, OWNER, row["id"], "delivered", True)
        autopilot.delivered(conn, row["id"])


def _pay(conn: db.Conn, books: PracticeBooks) -> None:
    for bill in db.rows(
        conn,
        "SELECT i.*, c.name company FROM invoices i JOIN companies c ON c.id = i.company_id"
        " WHERE i.status = 'open'",
    ):
        waited = (clock.today() - datetime.fromisoformat(bill["issued_on"]).date()).days
        if waited >= HABITS[bill["company"]][1]:
            method = "Bank transfer" if bill["id"] % 3 == 0 else "Card"
            books.pay(bill["books_id"], bill["balance_cents"], method, clock.today())


def _send_held(conn: db.Conn) -> None:
    from app.services import mailer

    for row in db.rows(conn, "SELECT id FROM emails WHERE state = 'held'"):
        mailer.release(conn, OWNER, row["id"])


def _today(conn: db.Conn, tools: Tools) -> None:
    """Leave a few things for the owner to do."""
    spice = db.value(conn, "SELECT id FROM flavors WHERE code = 'SPICE'")
    ready = calendar.upcoming(conn, 2)[-1].day
    catalog.post_batch(conn, OWNER, spice, "First batch", ready, pounds=120)
    for name in ("Marigold Market", "Poppy Lane Deli", "Sunflower Pantry"):
        company = db.one(conn, "SELECT * FROM companies WHERE name = ?", name)
        assert company is not None
        _order(conn, company, _picker(name))
    autopilot.work(conn, tools)
