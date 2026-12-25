"""What the AI assistant can do: look things up, and prepare drafts that wait for a person.

It has no way to approve, send, delete or record money. Those functions aren't here, and the
permission checks underneath would refuse it anyway.
"""

from __future__ import annotations

import secrets
from datetime import date
from typing import Any

from app import db, money
from app.actors import Actor, Problem, require
from app.services import (
    calendar,
    catalog,
    invoices,
    letters,
    mailer,
    orders,
    reports,
    rules,
    stores,
)


def _find_store(conn: db.Conn, actor: Actor, name: str) -> db.Row:
    wanted = name.strip().lower()
    found = [row for row in stores.listing(conn, actor) if row["active"]]
    exact = [row for row in found if row["name"].lower() == wanted]
    close = exact or [row for row in found if wanted and wanted in row["name"].lower()]
    if len(close) != 1:
        names = ", ".join(row["name"] for row in close[:8]) or "none"
        raise Problem(f"Which store is “{name}”? Matches: {names}.")
    return close[0]


def needs_attention(conn: db.Conn, actor: Actor) -> list[dict[str, str]]:
    require(actor, "enter_orders")
    boss = Actor("owner", actor.name)  # read-only: the same list the owner sees
    return [{"about": n.title, "why": n.detail} for n in reports.needs_you(conn, boss)]


def list_stores(conn: db.Conn, actor: Actor) -> list[dict[str, Any]]:
    return [
        {
            "name": row["name"], "price_list": row["price_list"], "pays_in_days": row["terms_days"],
            "active": bool(row["active"]), "last_order": (row["last_order"] or "")[:10],
        }
        for row in stores.listing(conn, actor)
    ]  # fmt: skip


def store_details(conn: db.Conn, actor: Actor, store: str) -> dict[str, Any]:
    row = _find_store(conn, actor, store)
    offers = catalog.offers(conn, row["id"]).values()
    return {
        "name": row["name"],
        "days_late": invoices.days_late(conn, row["id"]),
        "locations": [
            {"name": place["name"], "address": place["address"]}
            for place in stores.locations(conn, actor, row["id"])
        ],
        "can_order": [
            {"code": o.code, "item": f"{o.flavor}, {o.size}", "case_price": money.show(o.cents)}
            for o in offers
        ],
        "recent_orders": [
            {
                "order": past["id"], "deliver_on": past["deliver_on"], "status": past["status"],
                "cases": past["cases"], "total": money.show(past["cents"]),
            }
            for past in orders.history(conn, actor, row["id"], 10)
        ],
    }  # fmt: skip


def open_invoices(conn: db.Conn, actor: Actor) -> list[dict[str, Any]]:
    return [
        {
            "store": row["company"], "invoice": row["number"], "due": row["due_on"],
            "days_late": max(row["days_late"], 0), "owed": money.show(row["balance_cents"]),
        }
        for row in invoices.open_list(conn, actor)
    ]  # fmt: skip


def sales(conn: db.Conn, actor: Actor) -> dict[str, Any]:
    return {
        "by_month": {
            month: money.show(cents) for month, cents in reports.sales_by_month(conn, actor)
        },
        "cases_by_flavor_last_90_days": dict(reports.best_sellers(conn, actor)),
        "gone_quiet": [
            {key: item[key] for key in ("name", "usual_days", "since_days")}
            for item in reports.quiet_stores(conn, actor)
        ],
    }


def bake_list(conn: db.Conn, actor: Actor) -> dict[str, Any]:
    require(actor, "enter_orders")
    day = calendar.this_week(conn)
    lists = reports.bake(conn, day)
    return {
        "deliver_on": day.isoformat(),
        "approved_pounds": {name: ounces / 16 for name, ounces in lists["approved"]},
        "waiting_for_approval_pounds": {name: ounces / 16 for name, ounces in lists["submitted"]},
    }


def draft_order(
    conn: db.Conn, actor: Actor, store: str, items: list[tuple[str, int]],
    deliver_on: str = "", location: str = "", note: str = "",
) -> dict[str, Any]:  # fmt: skip
    require(actor, "draft")
    row = _find_store(conn, actor, store)
    codes = {offer.code: offer.product_id for offer in catalog.offers(conn, row["id"]).values()}
    unknown = [code for code, _ in items if code.upper() not in codes]
    if unknown:
        raise Problem(f"{row['name']} can’t order {', '.join(unknown)}. See store_details.")
    order_id = orders.place(
        conn,
        actor,
        orders.Request(
            company_id=row["id"],
            location_id=_location(conn, actor, row["id"], location),
            deliver_on=_delivery(conn, deliver_on),
            cart={codes[code.upper()]: cases for code, cases in items},
            submit_key=secrets.token_hex(16),
            note=note,
        ),
        draft=True,
    )
    total = orders.total(conn, orders.get(conn, actor, order_id))
    return {"draft": order_id, "total": money.show(total), "status": "Waiting under Needs you"}


def _location(conn: db.Conn, actor: Actor, company_id: int, name: str) -> int:
    places = stores.locations(conn, actor, company_id)
    matches = [p for p in places if name.strip().lower() in p["name"].lower()]
    if len(matches) != 1:
        raise Problem(f"Which location? {', '.join(p['name'] for p in places)}.")
    return int(matches[0]["id"])


def _delivery(conn: db.Conn, text: str) -> date:
    if not text:
        return calendar.upcoming(conn, 1)[0].day
    try:
        return date.fromisoformat(text)
    except ValueError as error:
        raise Problem("Write the delivery date like 2027-03-05.") from error


def draft_note(conn: db.Conn, actor: Actor, store: str, subject: str, body: str) -> dict[str, Any]:
    require(actor, "draft")
    row = _find_store(conn, actor, store)
    if not subject.strip() or not body.strip():
        raise Problem("A note needs a subject and some words.")
    letter = letters.note(conn, subject.strip()[:150], row["name"], body[:4000])
    mailer.queue(
        conn, f"note:{secrets.token_hex(12)}", "note", letter, held=True, company_id=row["id"],
        written_by=actor.name,
    )  # fmt: skip
    return {"status": f"Saved for {rules.get(conn, 'business_name')} to read and send"}
