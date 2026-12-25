"""Flavors, sizes, prices and seasonal batches."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from app import audit, clock, db
from app.actors import Actor, NotFound, Problem, require

_CODE = re.compile(r"^[A-Z0-9]{2,12}$")


@dataclass(frozen=True)
class Offer:
    """One product a company can order, at that company's price."""

    product_id: int
    code: str
    flavor_id: int
    flavor: str
    photo: str
    size_id: int
    size: str
    units_per_case: int
    ounces_per_case: int
    cents: int
    batch_id: int | None = None
    batch_label: str = ""
    ready_on: str = ""
    ounces_left: int | None = None


def prices_for(conn: db.Conn, company_id: int) -> dict[int, int]:
    """Case price by size. A company's own price wins, and a hidden size is left out."""
    prices = {
        row["size_id"]: row["cents"]
        for row in db.rows(
            conn,
            "SELECT p.size_id, p.cents FROM list_prices p"
            " JOIN companies c ON c.price_list_id = p.price_list_id WHERE c.id = ?",
            company_id,
        )
    }
    for row in db.rows(conn, "SELECT * FROM company_prices WHERE company_id = ?", company_id):
        if row["cents"] is None:
            prices.pop(row["size_id"], None)
        else:
            prices[row["size_id"]] = row["cents"]
    return prices


def open_batches(conn: db.Conn, *, skip_order: int = 0) -> dict[int, db.Row]:
    """The batch each seasonal flavor is being sold from now, with what's left of it."""
    found = db.rows(
        conn,
        "SELECT b.*, b.ounces_limit - COALESCE((SELECT SUM(l.cases * s.ounces_per_case)"
        "   FROM order_lines l JOIN orders o ON o.id = l.order_id"
        "   JOIN products p ON p.id = l.product_id JOIN sizes s ON s.id = p.size_id"
        "   WHERE l.batch_id = b.id AND o.id != ? AND o.status IN ('submitted','approved')), 0)"
        " AS ounces_left FROM batches b"
        " WHERE b.closed_at IS NULL AND (b.order_by IS NULL OR b.order_by >= ?)"
        " ORDER BY b.ready_on, b.id",
        skip_order,
        clock.today().isoformat(),
    )
    batches: dict[int, db.Row] = {}
    for row in found:
        if row["ounces_left"] is None or row["ounces_left"] > 0:
            batches.setdefault(row["flavor_id"], row)
    return batches


def offers(conn: db.Conn, company_id: int, *, skip_order: int = 0) -> dict[int, Offer]:
    """Everything this company can order today, by product id."""
    prices = prices_for(conn, company_id)
    batches = open_batches(conn, skip_order=skip_order)
    found: dict[int, Offer] = {}
    for row in db.rows(
        conn,
        "SELECT p.id, p.code, p.flavor_id, p.size_id, f.name flavor, f.photo, f.seasonal,"
        " s.name size, s.units_per_case, s.ounces_per_case FROM products p"
        " JOIN flavors f ON f.id = p.flavor_id JOIN sizes s ON s.id = p.size_id"
        " WHERE p.active AND f.active ORDER BY s.sort, s.id, f.seasonal DESC, f.sort, f.name",
    ):
        batch = batches.get(row["flavor_id"]) if row["seasonal"] else None
        if row["size_id"] not in prices or (row["seasonal"] and not batch):
            continue
        found[row["id"]] = Offer(
            product_id=row["id"],
            code=row["code"],
            flavor_id=row["flavor_id"],
            flavor=row["flavor"],
            photo=row["photo"],
            size_id=row["size_id"],
            size=row["size"],
            units_per_case=row["units_per_case"],
            ounces_per_case=row["ounces_per_case"],
            cents=prices[row["size_id"]],
            batch_id=batch["id"] if batch else None,
            batch_label=batch["label"] if batch else "",
            ready_on=batch["ready_on"] if batch else "",
            ounces_left=batch["ounces_left"] if batch else None,
        )
    return found


def add_flavor(conn: db.Conn, actor: Actor, name: str, code: str, seasonal: bool) -> int:
    """Add a flavor in every size. Sizes nobody sells can be switched off afterwards."""
    require(actor, "manage")
    name, code = name.strip(), code.strip().upper()
    if not name or not _CODE.match(code):
        raise Problem("Give the flavor a name and a code of 2 to 12 letters or numbers.")
    with db.tx(conn):
        if db.one(conn, "SELECT 1 FROM flavors WHERE name = ? OR code = ?", name, code):
            raise Problem("There is already a flavor with that name or code.")
        flavor_id = db.insert(conn, "flavors", name=name, code=code, seasonal=int(seasonal))
        for size in db.rows(conn, "SELECT id, code FROM sizes"):
            db.insert(
                conn,
                "products",
                code=f"{code}-{size['code']}",
                flavor_id=flavor_id,
                size_id=size["id"],
            )
        audit.write(conn, actor, "added", "flavor", flavor_id, f"{name} added to the product list")
    return flavor_id


def switch_flavor(conn: db.Conn, actor: Actor, flavor_id: int, active: bool) -> None:
    require(actor, "manage")
    with db.tx(conn):
        row = db.one(conn, "SELECT name FROM flavors WHERE id = ?", flavor_id)
        if not row:
            raise NotFound
        db.update(conn, "flavors", flavor_id, active=int(active))
        word = "shown to" if active else "hidden from"
        audit.write(conn, actor, "changed", "flavor", flavor_id, f"{row['name']} {word} stores")


def set_list_price(
    conn: db.Conn, actor: Actor, list_id: int, size_id: int, cents: int | None
) -> None:
    """Orders already placed keep the price they were placed at."""
    require(actor, "manage")
    with db.tx(conn):
        name = db.one(conn, "SELECT name FROM price_lists WHERE id = ?", list_id)
        old = db.one(
            conn,
            "SELECT cents FROM list_prices WHERE price_list_id=? AND size_id=?",
            list_id,
            size_id,
        )
        if not name:
            raise NotFound
        if (old["cents"] if old else None) == cents:
            return
        conn.execute(
            "DELETE FROM list_prices WHERE price_list_id = ? AND size_id = ?", (list_id, size_id)
        )
        if cents is not None:
            db.insert(conn, "list_prices", price_list_id=list_id, size_id=size_id, cents=cents)
        audit.write(
            conn,
            actor,
            "priced",
            "price_list",
            list_id,
            f"Prices changed on {name['name']}",
            size_id=size_id,
            before=old["cents"] if old else None,
            after=cents,
        )


def add_price_list(conn: db.Conn, actor: Actor, name: str, copy_from: int) -> int:
    require(actor, "manage")
    name = name.strip()
    with db.tx(conn):
        if not name or db.one(conn, "SELECT 1 FROM price_lists WHERE name = ?", name):
            raise Problem("Give the price list a name that isn’t taken.")
        list_id = db.insert(conn, "price_lists", name=name)
        conn.execute(
            "INSERT INTO list_prices SELECT ?, size_id, cents FROM list_prices"
            " WHERE price_list_id = ?",
            (list_id, copy_from),
        )
        audit.write(conn, actor, "added", "price_list", list_id, f"Price list {name} added")
    return list_id


def post_batch(
    conn: db.Conn,
    actor: Actor,
    flavor_id: int,
    label: str,
    ready_on: date,
    *,
    order_by: date | None = None,
    pounds: int | None = None,
    note: str = "",
) -> int:
    """Put a seasonal batch on sale. Stores see it the next time they open the order page."""
    require(actor, "manage")
    if order_by and order_by > ready_on:
        raise Problem("The last day to order can’t be after the batch is ready.")
    if pounds is not None and not 1 <= pounds <= 100_000:
        raise Problem("Give the batch size in whole pounds, or leave it blank.")
    with db.tx(conn):
        flavor = db.one(conn, "SELECT * FROM flavors WHERE id = ? AND seasonal", flavor_id)
        if not flavor:
            raise NotFound
        batch_id = db.insert(
            conn,
            "batches",
            flavor_id=flavor_id,
            label=label.strip() or f"{ready_on:%B %Y} batch",
            ready_on=ready_on.isoformat(),
            order_by=order_by.isoformat() if order_by else None,
            ounces_limit=pounds * 16 if pounds else None,
            note=note.strip(),
            created_at=clock.stamp(),
        )
        audit.write(conn, actor, "posted", "batch", batch_id, f"{flavor['name']} batch posted")
    return batch_id


def close_batch(conn: db.Conn, actor: Actor, batch_id: int) -> None:
    require(actor, "manage")
    with db.tx(conn):
        if not db.one(conn, "SELECT 1 FROM batches WHERE id = ? AND closed_at IS NULL", batch_id):
            raise NotFound
        db.update(conn, "batches", batch_id, closed_at=clock.stamp())
        audit.write(conn, actor, "closed", "batch", batch_id, "Seasonal batch closed")
