"""A made-up portal on Monday, March 1, 2027, at 10 am in New York."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import clock, config, db, loading, main
from app.actors import Actor
from app.integrations.mail import Message
from app.integrations.practice_books import PracticeBooks
from app.services import autopilot, catalog, orders, people, stores
from app.services.jobs import Tools

HERE = Path(__file__).parent.parent
FRIDAY = date(2027, 3, 5)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2027, 3, 1, 15, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def forward(self, **amount: int) -> None:
        self.now += timedelta(**amount)


class Mailbox:
    """Keeps what would have been sent. Set `error` to make the next sends fail."""

    name = "Test"

    def __init__(self) -> None:
        self.sent: list[Message] = []
        self.error: Exception | None = None

    def send(self, message: Message) -> None:
        if self.error:
            raise self.error
        self.sent.append(message)

    def subjects(self) -> list[str]:
        return [message.subject for message in self.sent]


@dataclass
class World:
    conn: db.Conn
    settings: config.Config
    books: PracticeBooks
    mail: Mailbox
    clock: Clock
    keys: int = 0
    owner: Actor = field(default_factory=lambda: Actor("owner", "Olive", 1))
    staff: Actor = field(default_factory=lambda: Actor("staff", "Sam", 2))
    operator: Actor = field(default_factory=lambda: Actor("operator", "Oz", 3))

    @property
    def tools(self) -> Tools:
        return Tools(self.settings, self.books, self.mail)

    def id(self, name: str) -> int:
        return db.value(self.conn, "SELECT id FROM companies WHERE name = ?", name)

    def buyer(self, name: str = "Marigold Market") -> Actor:
        person = stores.contacts(self.conn, self.owner, self.id(name))[0]
        return Actor("store", person["name"], person["id"], self.id(name))

    def product(self, code: str) -> int:
        return db.value(self.conn, "SELECT id FROM products WHERE code = ?", code)

    def request(
        self, name: str = "Marigold Market", cart: dict[str, int] | None = None, **changes: object
    ) -> orders.Request:
        self.keys += 1
        company = self.id(name)
        values = {
            "company_id": company,
            "location_id": stores.locations(self.conn, self.owner, company)[0]["id"],
            "deliver_on": FRIDAY,
            "cart": {self.product(c): n for c, n in (cart or {"MAPLE-SMALL": 2}).items()},
            "submit_key": f"test-key-{self.keys:012d}",
            **changes,
        }
        return orders.Request(**values)  # type: ignore[arg-type]

    def order(self, name: str = "Marigold Market", cart=None, actor=None, **changes) -> int:
        actor = actor or self.buyer(name)
        return orders.place(self.conn, actor, self.request(name, cart, **changes))

    def approve(self, order_id: int) -> None:
        order = orders.get(self.conn, self.owner, order_id)
        orders.approve(self.conn, self.owner, order_id, orders.content_hash(self.conn, order))

    def work(self) -> None:
        autopilot.work(self.conn, self.tools)

    def billed(self, name: str = "Marigold Market", cart=None) -> db.Row:
        """An order that's approved and in the books. Gives back its invoice."""
        order_id = self.order(name, cart)
        self.approve(order_id)
        self.work()
        return self.invoice(order_id)

    def invoice(self, order_id: int) -> db.Row:
        row = db.one(self.conn, "SELECT * FROM invoices WHERE order_id = ?", order_id)
        assert row
        return row

    def sync(self) -> None:
        autopilot.check_payments(self.conn, self.tools)
        self.work()

    def post_spice(self, pounds: int | None = 20, ready_on: date = FRIDAY) -> int:
        spice = db.value(self.conn, "SELECT id FROM flavors WHERE code = 'SPICE'")
        return catalog.post_batch(self.conn, self.owner, spice, "First", ready_on, pounds=pounds)


@pytest.fixture
def now():
    source = Clock()
    clock.set_source(source)
    yield source
    clock.set_source(None)


@pytest.fixture
def settings(tmp_path: Path) -> config.Config:
    return config.Config("http://localhost", tmp_path, "s" * 40, demo=True, worker=False)


@pytest.fixture
def app(settings: config.Config, now: Clock):
    return main.create(settings)


@pytest.fixture
def world(app, settings: config.Config, now: Clock):
    conn = db.connect(settings.db_path)
    loading.load(conn, HERE / "demo", settings.data_dir)
    for name, role in (("Olive", "owner"), ("Sam", "staff"), ("Oz", "operator")):
        people.add_user(conn, people.SYSTEM_SETUP, name, f"{role}@wildflower.example", role)
    portal = app.state.portal
    mail = Mailbox()
    object.__setattr__(portal, "mail", mail)
    yield World(conn, settings, portal.connection.books(conn), mail, now)
    conn.close()


class Browser:
    """Signs in and sends forms the way a browser would, hidden token included."""

    def __init__(self, app, cookie: str = "", token: str = "") -> None:
        self.http = TestClient(app, base_url="http://localhost", follow_redirects=False)
        if token:
            self.http.cookies.set(cookie, token)

    def get(self, path: str):
        return self.http.get(path)

    def csrf(self, page: str) -> str:
        found = re.search(r'name="csrf" value="([^"]+)"', self.get(page).text)
        assert found, f"no form on {page}"
        return found[1]

    def post(self, path: str, page: str, **data: object):
        return self.http.post(path, data={"csrf": self.csrf(page), **data})


@pytest.fixture
def office(app, world: World) -> Browser:
    return Browser(app, "wf_office", people.start_office(world.conn, 1))


@pytest.fixture
def helper(app, world: World) -> Browser:
    return Browser(app, "wf_office", people.start_office(world.conn, 2))


@pytest.fixture
def shop(app, world: World) -> Browser:
    return Browser(app, "wf_store", people.start_store(world.conn, world.buyer().id))
