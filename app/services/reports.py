"""Lists the kitchen, the driver and the owner work from."""

from __future__ import annotations

import itertools
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any
from urllib.parse import urlencode

from app import clock, db
from app.actors import Actor, can, require
from app.services import calendar, jobs


def bake(conn: db.Conn, day: date) -> dict[str, list[tuple[str, int]]]:
    """Ounces of each flavor for one delivery day: approved, and still waiting for an OK."""
    found: dict[str, dict[str, int]] = {"approved": {}, "submitted": {}}
    for row in db.rows(
        conn,
        "SELECT o.status, f.name flavor, SUM(l.cases * s.ounces_per_case) ounces FROM orders o"
        " JOIN order_lines l ON l.order_id = o.id JOIN products p ON p.id = l.product_id"
        " JOIN flavors f ON f.id = p.flavor_id JOIN sizes s ON s.id = p.size_id"
        " WHERE o.deliver_on = ? AND o.status IN ('approved','submitted')"
        " GROUP BY o.status, f.id ORDER BY ounces DESC",
        day.isoformat(),
    ):
        found[row["status"]][row["flavor"]] = row["ounces"]
    return {status: list(flavors.items()) for status, flavors in found.items()}


def pack(conn: db.Conn, day: date) -> list[db.Row]:
    """Cases of each product for one delivery day."""
    return db.rows(
        conn,
        "SELECT f.name flavor, s.name size, SUM(l.cases) cases FROM orders o"
        " JOIN order_lines l ON l.order_id = o.id JOIN products p ON p.id = l.product_id"
        " JOIN flavors f ON f.id = p.flavor_id JOIN sizes s ON s.id = p.size_id"
        " WHERE o.deliver_on = ? AND o.status = 'approved' GROUP BY p.id ORDER BY s.sort, f.sort",
        day.isoformat(),
    )


def stops(conn: db.Conn, actor: Actor, day: date) -> list[db.Row]:
    require(actor, "fulfil")
    return db.rows(
        conn,
        "SELECT o.id, o.packed_at, o.delivered_at, o.note, c.name company, l.name location,"
        " l.address, l.delivery_note, l.method,"
        " (SELECT SUM(cases) FROM order_lines WHERE order_id = o.id) cases"
        " FROM orders o JOIN companies c ON c.id = o.company_id"
        " JOIN locations l ON l.id = o.location_id"
        " WHERE o.deliver_on = ? AND o.status = 'approved' ORDER BY l.method, c.name, l.name",
        day.isoformat(),
    )


def map_link(addresses: list[str]) -> str:
    """Google Maps takes up to nine stops on the way, plus the last one."""
    clean = [" ".join(address.split()) for address in addresses][:10]
    if not clean:
        return ""
    query = {"api": "1", "destination": clean[-1], "travelmode": "driving"}
    if clean[:-1]:
        query["waypoints"] = "|".join(clean[:-1])
    return f"https://www.google.com/maps/dir/?{urlencode(query)}"


def days_with_orders(conn: db.Conn) -> list[date]:
    """This delivery day, plus any other with work still to do."""
    found = {
        date.fromisoformat(row["deliver_on"])
        for row in db.rows(
            conn,
            "SELECT DISTINCT deliver_on FROM orders WHERE delivered_at IS NULL"
            " AND status IN ('approved','submitted')",
        )
    }
    return sorted(found | {calendar.this_week(conn)})


@dataclass(frozen=True)
class Need:
    """One thing waiting on a person."""

    title: str
    detail: str
    link: str
    button: str


def needs_you(conn: db.Conn, actor: Actor) -> list[Need]:
    found = _orders_waiting(conn)
    if can(actor, "manage"):
        found += _emails_waiting(conn) + _bill_problems(conn) + _stuck(conn)
    return found


def _orders_waiting(conn: db.Conn) -> list[Need]:
    return [
        Need(
            row["company"],
            "Draft from the assistant" if row["status"] == "draft" else row["wait_reason"],
            f"/office/orders/{row['id']}",
            "Check" if row["status"] == "draft" else "Review",
        )
        for row in db.rows(
            conn,
            "SELECT o.*, c.name company FROM orders o JOIN companies c ON c.id = o.company_id"
            " WHERE o.status IN ('draft','submitted') ORDER BY o.deliver_on, o.id",
        )
    ]


def _emails_waiting(conn: db.Conn) -> list[Need]:
    return [
        Need(
            row["company"] or row["subject"],
            row["subject"] if row["state"] == "held" else f"Not sent: {row['subject']}",
            f"/office/emails/{row['id']}",
            "Check",
        )
        for row in db.rows(
            conn,
            "SELECT e.*, c.name company FROM emails e LEFT JOIN companies c"
            " ON c.id = e.company_id WHERE e.state IN ('held','failed') AND e.kind != 'sign_in'"
            " ORDER BY e.id",
        )
    ]


def _bill_problems(conn: db.Conn) -> list[Need]:
    return [
        Need(row["company"], row["problem"], f"/office/money/{row['id']}", "Look")
        for row in db.rows(
            conn,
            "SELECT i.*, c.name company FROM invoices i JOIN companies c"
            " ON c.id = i.company_id WHERE i.problem != '' ORDER BY i.id",
        )
    ]


_JOB_WORDS = {
    "post_invoice": "An invoice isn’t in the books yet",
    "send_email": "An email hasn’t gone out",
    "post_payment": "A payment isn’t in the books yet",
    "void_invoice": "An invoice isn’t voided yet",
}


def _stuck(conn: db.Conn) -> list[Need]:
    """Group what's stuck by cause, so one outage is one line and not twenty."""
    causes: dict[tuple[str, str], int] = defaultdict(int)
    for job in jobs.troubled(conn):
        causes[_JOB_WORDS[job["kind"]], job["error"]] += 1
    return [
        Need(
            f"{title} ({count})" if count > 1 else title,
            error,
            "/office/settings/connections",
            "Look",
        )
        for (title, error), count in causes.items()
    ]


def handled(conn: db.Conn) -> list[db.Row]:
    """What autopilot did today and yesterday, newest first."""
    return db.rows(
        conn,
        "SELECT * FROM audit_log WHERE actor_kind = 'system' AND at >= ? ORDER BY id DESC LIMIT 12",
        clock.stamp(-timedelta(hours=36)),
    )


def owed(conn: db.Conn, actor: Actor) -> dict[str, int]:
    require(actor, "see_money")
    row = db.one(
        conn,
        "SELECT SUM(balance_cents) total,"
        " SUM(CASE WHEN due_on >= :t THEN balance_cents END) fine,"
        " SUM(CASE WHEN due_on < :t AND due_on >= date(:t,'-14 days') THEN balance_cents END) late,"
        " SUM(CASE WHEN due_on < date(:t,'-14 days') THEN balance_cents END) very_late"
        " FROM invoices WHERE status IN ('queued','open')".replace(":t", "?1"),
        clock.today().isoformat(),
    )
    assert row is not None
    return {key: int(row[key] or 0) for key in ("total", "fine", "late", "very_late")}


def sales_by_month(conn: db.Conn, actor: Actor, months: int = 12) -> list[tuple[str, int]]:
    require(actor, "see_money")
    totals = {
        row["month"]: row["cents"]
        for row in db.rows(
            conn,
            "SELECT substr(issued_on, 1, 7) month, SUM(total_cents) cents FROM invoices"
            " WHERE status != 'void' GROUP BY month",
        )
    }
    first = clock.today().replace(day=1)
    found = []
    for _ in range(months):
        found.append((first.isoformat()[:7], int(totals.get(first.isoformat()[:7], 0))))
        first = (first - timedelta(days=1)).replace(day=1)
    return found[::-1]


def best_sellers(conn: db.Conn, actor: Actor, days: int = 90) -> list[tuple[str, int]]:
    require(actor, "see_money")
    since = (clock.today() - timedelta(days=days)).isoformat()
    return [
        (row["name"], row["cases"])
        for row in db.rows(
            conn,
            "SELECT f.name, SUM(l.cases) cases FROM order_lines l"
            " JOIN orders o ON o.id = l.order_id JOIN products p ON p.id = l.product_id"
            " JOIN flavors f ON f.id = p.flavor_id"
            " WHERE o.status = 'approved' AND substr(o.approved_at, 1, 10) >= ?"
            " GROUP BY f.id ORDER BY cases DESC, f.name",
            since,
        )
    ]


def quiet_stores(conn: db.Conn, actor: Actor) -> list[dict[str, Any]]:
    """Regulars whose usual gap between orders has doubled, and by at least two weeks."""
    require(actor, "see_money")
    dates: dict[int, list[date]] = defaultdict(list)
    names: dict[int, str] = {}
    for row in db.rows(
        conn,
        "SELECT o.company_id, c.name, substr(o.created_at, 1, 10) day FROM orders o"
        " JOIN companies c ON c.id = o.company_id WHERE o.status = 'approved' AND c.active"
        " ORDER BY o.id",
    ):
        dates[row["company_id"]].append(date.fromisoformat(row["day"]))
        names[row["company_id"]] = row["name"]
    found = []
    for company_id, days in dates.items():
        gaps = sorted((b - a).days for a, b in itertools.pairwise(days) if b > a)
        if len(gaps) < 2:
            continue
        usual, since = gaps[len(gaps) // 2], (clock.today() - days[-1]).days
        if since > usual * 2 and since > usual + 14:
            found.append(
                {
                    "id": company_id,
                    "name": names[company_id],
                    "usual_days": usual,
                    "since_days": since,
                }
            )
    return sorted(found, key=lambda item: -int(item["since_days"]))


def morning(conn: db.Conn) -> list[tuple[str, str]]:
    """The rows in the owner's 6 am email."""
    day = calendar.this_week(conn)
    ounces = sum(amount for _, amount in bake(conn, day)["approved"])
    late = db.value(
        conn,
        "SELECT COUNT(*) FROM invoices WHERE status = 'open' AND due_on < ?",
        clock.today().isoformat(),
    )
    from app.actors import SYSTEM

    waiting = len(needs_you(conn, Actor("owner", SYSTEM.name)))
    on_day = db.value(
        conn,
        "SELECT COUNT(*) FROM orders WHERE deliver_on = ? AND status = 'approved'",
        day.isoformat(),
    )
    return [
        ("Waiting for you", str(waiting)),
        (f"To bake for {day:%A}", f"{round(ounces / 16)} lb"),
        ("Stops", str(on_day)),
        ("Late invoices", str(late)),
    ]


def order_rows(conn: db.Conn, actor: Actor, show: str, limit: int = 100) -> list[db.Row]:
    require(actor, "fulfil" if actor.kind != "assistant" else "enter_orders")
    where = {
        "open": "o.status IN ('draft','submitted') OR (o.status = 'approved' AND"
        " (o.delivered_at IS NULL OR i.status IN ('queued','open')))",
        "all": "1",
    }[show]
    return db.rows(
        conn,
        "SELECT o.*, c.name company, l.name location, i.status bill_status, o.shipping_cents +"
        " (SELECT SUM(cases * case_cents) FROM order_lines WHERE order_id = o.id) cents"
        " FROM orders o JOIN companies c ON c.id = o.company_id"
        " JOIN locations l ON l.id = o.location_id LEFT JOIN invoices i ON i.order_id = o.id"
        f" WHERE {where} ORDER BY (o.status IN ('draft','submitted')) DESC, o.deliver_on DESC,"
        " o.id DESC LIMIT ?",
        limit,
    )


def progress(order: db.Row) -> list[bool]:
    """The five petals: ordered, approved, packed, delivered, paid."""
    approved = order["status"] == "approved"
    return [
        order["status"] != "draft",
        approved,
        approved and bool(order["packed_at"]),
        approved and bool(order["delivered_at"]),
        approved and order["bill_status"] == "paid",
    ]
