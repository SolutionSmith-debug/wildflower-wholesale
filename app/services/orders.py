"""Orders from the first tap to delivery. Prices always come from here, never the browser."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date

from app import audit, clock, db
from app.actors import SYSTEM, Actor, NotFound, Problem, can, require, scope
from app.services import calendar, catalog, invoices, rules, stores

MAX_CASES = 500


@dataclass(frozen=True)
class QuoteLine:
    offer: catalog.Offer
    cases: int

    @property
    def cents(self) -> int:
        return self.offer.cents * self.cases


@dataclass
class Quote:
    lines: list[QuoteLine] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)

    @property
    def cases(self) -> int:
        return sum(line.cases for line in self.lines)

    @property
    def cents(self) -> int:
        return sum(line.cents for line in self.lines)


@dataclass(frozen=True)
class Request:
    """What someone is asking for, before any price is attached."""

    company_id: int
    location_id: int
    deliver_on: date
    cart: Mapping[int, int]
    submit_key: str
    po_number: str = ""
    note: str = ""
    shipping_cents: int = 0


def quote(conn: db.Conn, company_id: int, cart: Mapping[int, int], *, skip_order: int = 0) -> Quote:
    offers = catalog.offers(conn, company_id, skip_order=skip_order)
    result = Quote()
    for product_id, cases in cart.items():
        if cases == 0:
            continue
        if not 0 < cases <= MAX_CASES:
            raise Problem(f"Cases must be from 1 to {MAX_CASES}.")
        if product_id in offers:
            result.lines.append(QuoteLine(offers[product_id], cases))
        else:
            result.missing.append(_product_name(conn, product_id))
    order = list(offers)
    result.lines.sort(key=lambda line: order.index(line.offer.product_id))
    return result


def _product_name(conn: db.Conn, product_id: int) -> str:
    row = db.one(
        conn,
        "SELECT f.name || ', ' || s.name AS label FROM products p"
        " JOIN flavors f ON f.id = p.flavor_id JOIN sizes s ON s.id = p.size_id WHERE p.id = ?",
        product_id,
    )
    return str(row["label"]) if row else "An item"


def _check(conn: db.Conn, actor: Actor, request: Request, *, skip_order: int = 0) -> Quote:
    """Every rule an order has to meet, in one place."""
    company = stores.get(conn, actor, request.company_id)
    if not company["active"]:
        raise Problem("This store’s account is paused. Please get in touch.")
    if request.location_id not in {
        row["id"] for row in stores.locations(conn, actor, request.company_id)
    }:
        raise Problem("Pick one of this store’s delivery locations.")
    calendar.check(conn, request.deliver_on, late_ok=actor.kind != "store")
    if request.shipping_cents and actor.kind == "store":
        raise Problem("Shipping is added by the office.")
    result = quote(conn, request.company_id, request.cart, skip_order=skip_order)
    if result.missing:
        raise Problem(f"Not available right now: {', '.join(result.missing)}.")
    minimum = rules.get(conn, "min_cases")
    if not result.lines or (actor.kind == "store" and result.cases < minimum):
        raise Problem(f"The smallest order is {minimum} case{'s' if minimum != 1 else ''}.")
    _check_batches(result, request.deliver_on)
    return result


def _check_batches(result: Quote, deliver_on: date) -> None:
    wanted: dict[int, int] = {}
    for line in result.lines:
        offer = line.offer
        if offer.batch_id is None:
            continue
        if offer.ready_on > deliver_on.isoformat():
            ready = date.fromisoformat(offer.ready_on)
            raise Problem(f"{offer.flavor} is ready {ready:%B} {ready.day}. Pick a later delivery.")
        wanted[offer.batch_id] = wanted.get(offer.batch_id, 0) + line.cases * offer.ounces_per_case
        if offer.ounces_left is not None and wanted[offer.batch_id] > offer.ounces_left:
            raise Problem(f"Only {offer.ounces_left // 16} lb of {offer.flavor} is left.")


def place(conn: db.Conn, actor: Actor, request: Request, *, draft: bool = False) -> int:
    """Save an order. Sending the same form twice gives back the first order."""
    if actor.kind != "store":
        require(actor, "enter_orders")
    if len(request.submit_key) < 16:
        raise Problem("Please reload the page and try again.")
    with db.tx(conn):
        same = db.one(conn, "SELECT * FROM orders WHERE submit_key = ?", request.submit_key)
        if same:
            scope(actor, same["company_id"])
            return int(same["id"])
        checked = _check(conn, actor, request)
        source = actor.kind if actor.kind in {"store", "assistant"} else "office"
        order_id = db.insert(
            conn,
            "orders",
            company_id=request.company_id,
            location_id=request.location_id,
            status="draft" if draft else "submitted",
            source=source,
            deliver_on=request.deliver_on.isoformat(),
            po_number=request.po_number.strip()[:60],
            note=request.note.strip()[:1000],
            shipping_cents=request.shipping_cents,
            submit_key=request.submit_key,
            placed_by=actor.name,
            created_at=clock.stamp(),
        )
        _save_lines(conn, order_id, checked)
        name = stores.get(conn, actor, request.company_id)["name"]
        audit.write(
            conn,
            actor,
            "drafted" if draft else "ordered",
            "order",
            order_id,
            f"{name} ordered" if not draft else f"Draft order for {name}",
            company_id=request.company_id,
            total=checked.cents,
        )
        if not draft:
            _try_autopilot(conn, order_id)
    return order_id


def _save_lines(conn: db.Conn, order_id: int, checked: Quote) -> None:
    conn.execute("DELETE FROM order_lines WHERE order_id = ?", (order_id,))
    for line in checked.lines:
        db.insert(
            conn,
            "order_lines",
            order_id=order_id,
            product_id=line.offer.product_id,
            cases=line.cases,
            case_cents=line.offer.cents,
            batch_id=line.offer.batch_id,
        )


def get(conn: db.Conn, actor: Actor, order_id: int) -> db.Row:
    row = db.one(
        conn,
        "SELECT o.*, c.name company, c.terms_days, c.trusted, c.limit_cents, l.name location,"
        " l.address, l.delivery_note, l.method, i.id invoice_id, i.number, i.status bill_status,"
        " i.balance_cents, i.due_on, i.pay_link, i.problem, i.paid_at"
        " FROM orders o JOIN companies c ON c.id = o.company_id"
        " JOIN locations l ON l.id = o.location_id LEFT JOIN invoices i ON i.order_id = o.id"
        " WHERE o.id = ?",
        order_id,
    )
    if not row:
        raise NotFound
    scope(actor, row["company_id"])
    if row["status"] == "draft" and actor.kind == "store":
        raise NotFound
    return row


def lines(conn: db.Conn, order_id: int) -> list[db.Row]:
    return db.rows(
        conn,
        "SELECT l.*, l.cases * l.case_cents AS cents, p.code, p.qbo_item_id, f.name flavor, f.photo,"
        " s.name size, s.units_per_case, s.ounces_per_case * l.cases AS ounces, b.label batch"
        " FROM order_lines l JOIN products p ON p.id = l.product_id"
        " JOIN flavors f ON f.id = p.flavor_id JOIN sizes s ON s.id = p.size_id"
        " LEFT JOIN batches b ON b.id = l.batch_id"
        " WHERE l.order_id = ? ORDER BY s.sort, f.sort, f.name",
        order_id,
    )


def total(conn: db.Conn, order: db.Row) -> int:
    return sum(line["cents"] for line in lines(conn, order["id"])) + int(order["shipping_cents"])


def content_hash(conn: db.Conn, order: db.Row) -> str:
    """A fingerprint of what the owner sees. Any change to it needs a fresh look."""
    content = {
        "company": order["company_id"],
        "location": order["location_id"],
        "deliver_on": order["deliver_on"],
        "po": order["po_number"],
        "terms": order["terms_days"],
        "shipping": order["shipping_cents"],
        "lines": [
            [line["product_id"], line["cases"], line["case_cents"]]
            for line in lines(conn, order["id"])
        ],
    }
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


def edit(conn: db.Conn, actor: Actor, order_id: int, request: Request) -> None:
    """Change an order that hasn't been approved. Lines are priced again at today's prices."""
    require(actor, "enter_orders")
    if actor.kind == "assistant":
        require(actor, "manage")
    with db.tx(conn):
        order = get(conn, actor, order_id)
        if order["status"] not in {"draft", "submitted"}:
            raise Problem("This order is already approved. Cancel it and enter a new one.")
        checked = _check(conn, actor, request, skip_order=order_id)
        db.update(
            conn,
            "orders",
            order_id,
            location_id=request.location_id,
            deliver_on=request.deliver_on.isoformat(),
            po_number=request.po_number.strip()[:60],
            note=request.note.strip()[:1000],
            shipping_cents=request.shipping_cents,
        )
        _save_lines(conn, order_id, checked)
        audit.write(
            conn,
            actor,
            "changed",
            "order",
            order_id,
            f"{order['company']}’s order changed",
            company_id=order["company_id"],
            total=checked.cents + request.shipping_cents,
        )


def accept_draft(conn: db.Conn, actor: Actor, order_id: int) -> None:
    require(actor, "manage")
    with db.tx(conn):
        order = get(conn, actor, order_id)
        if order["status"] != "draft":
            raise Problem("This draft was already handled.")
        db.update(conn, "orders", order_id, status="submitted")
        audit.write(
            conn,
            actor,
            "accepted",
            "order",
            order_id,
            f"Draft for {order['company']} added",
            company_id=order["company_id"],
        )
        _try_autopilot(conn, order_id)


def why_not_automatic(conn: db.Conn, order: db.Row) -> str:
    """Empty when autopilot may approve this order. Otherwise the reason it waits."""
    if order["method"] == "ship" and not order["shipping_cents"]:
        return "Shipping needs to be added first"
    if rules.mode(conn, "approve") != rules.AUTO:
        return "Every order waits for your OK"
    if not order["trusted"]:
        return "Not marked as a trusted store"
    amount = total(conn, order)
    if amount > order["limit_cents"]:
        return "It’s over this store’s limit"
    if invoices.days_late(conn, order["company_id"]) >= rules.get(conn, "hold_days_late"):
        return "This store has an invoice that’s long overdue"
    return ""


def _try_autopilot(conn: db.Conn, order_id: int) -> None:
    order = get(conn, SYSTEM, order_id)
    reason = why_not_automatic(conn, order)
    if reason:
        db.update(conn, "orders", order_id, wait_reason=reason)
    else:
        approve(conn, SYSTEM, order_id, content_hash(conn, order))


def approve(conn: db.Conn, actor: Actor, order_id: int, seen_hash: str) -> None:
    """Approve exactly what was on screen, and queue its one invoice."""
    require(actor, "approve")
    with db.tx(conn):
        order = get(conn, actor, order_id)
        if order["status"] == "approved":
            return
        if order["status"] != "submitted":
            raise Problem("This order isn’t waiting for approval.")
        if content_hash(conn, order) != seen_hash:
            raise Problem("This order changed while you were looking at it. Check it again.")
        db.insert(
            conn,
            "approvals",
            order_id=order_id,
            content_hash=seen_hash,
            approved_by=actor.name,
            created_at=clock.stamp(),
        )
        db.update(
            conn, "orders", order_id, status="approved", approved_at=clock.stamp(), wait_reason=""
        )
        invoices.queue(conn, order, total(conn, order))
        audit.write(
            conn,
            actor,
            "approved",
            "order",
            order_id,
            f"{order['company']}’s order approved",
            company_id=order["company_id"],
            content_hash=seen_hash,
        )


def decline(conn: db.Conn, actor: Actor, order_id: int) -> None:
    require(actor, "manage")
    _close(conn, actor, order_id, {"draft", "submitted"}, "declined")


def cancel(conn: db.Conn, actor: Actor, order_id: int) -> None:
    """A store can cancel until it's approved. After that it takes the owner, and voids the bill."""
    with db.tx(conn):
        order = get(conn, actor, order_id)
        if order["status"] != "approved":
            if actor.kind != "store":
                require(actor, "enter_orders")
            _close(conn, actor, order_id, {"submitted"}, "canceled")
            return
        if not can(actor, "approve"):
            raise Problem("This order is already approved. Please call to change it.")
        if order["invoice_id"]:
            invoices.void(conn, actor, order["invoice_id"])
        _close(conn, actor, order_id, {"approved"}, "canceled")


def _close(conn: db.Conn, actor: Actor, order_id: int, allowed: set[str], status: str) -> None:
    with db.tx(conn):
        order = get(conn, actor, order_id)
        if order["status"] not in allowed:
            raise Problem("This order can’t be changed any more.")
        db.update(conn, "orders", order_id, status=status, closed_at=clock.stamp())
        audit.write(
            conn,
            actor,
            status,
            "order",
            order_id,
            f"{order['company']}’s order {status}",
            company_id=order["company_id"],
        )


def mark(conn: db.Conn, actor: Actor, order_id: int, step: str, done: bool) -> None:
    """Tick or untick packed and delivered."""
    require(actor, "fulfil")
    if step not in {"packed", "delivered"}:
        raise NotFound
    with db.tx(conn):
        order = get(conn, actor, order_id)
        if order["status"] != "approved":
            raise Problem("Only approved orders can be packed or delivered.")
        if bool(order[f"{step}_at"]) == done:
            return
        fields = {f"{step}_at": clock.stamp() if done else None}
        if step == "delivered" and done and not order["packed_at"]:
            fields["packed_at"] = clock.stamp()
        db.update(conn, "orders", order_id, **fields)
        word = step if done else f"not {step}"
        audit.write(
            conn,
            actor,
            step if done else f"un{step}",
            "order",
            order_id,
            f"{order['company']}’s order marked {word}",
            company_id=order["company_id"],
        )


def history(conn: db.Conn, actor: Actor, company_id: int, limit: int = 50) -> list[db.Row]:
    scope(actor, company_id)
    return db.rows(
        conn,
        "SELECT o.*, l.name location, i.number, i.status bill_status, i.balance_cents, i.due_on,"
        " o.shipping_cents + (SELECT SUM(cases * case_cents) FROM order_lines WHERE order_id = o.id)"
        " AS cents, (SELECT SUM(cases) FROM order_lines WHERE order_id = o.id) AS cases"
        " FROM orders o JOIN locations l ON l.id = o.location_id"
        " LEFT JOIN invoices i ON i.order_id = o.id"
        " WHERE o.company_id = ? AND o.status != 'draft' ORDER BY o.id DESC LIMIT ?",
        company_id,
        limit,
    )


def cart_of(conn: db.Conn, order_id: int) -> dict[int, int]:
    return {
        row["product_id"]: row["cases"]
        for row in db.rows(conn, "SELECT * FROM order_lines WHERE order_id = ?", order_id)
    }
