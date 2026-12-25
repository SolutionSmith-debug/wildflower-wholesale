"""Wholesale companies, their delivery locations, people and own prices."""

from __future__ import annotations

import re
from typing import Any

from app import audit, clock, db
from app.actors import Actor, NotFound, Problem, require, scope

EMAIL = re.compile(r"^[^@\s,;<>\"]+@[^@\s,;<>\"]+\.[^@\s,;<>\"]+$")


def clean_email(text: str) -> str:
    email = text.strip().lower()
    if len(email) > 200 or not EMAIL.match(email):
        raise Problem(f"“{text.strip()}” isn’t an email address.")
    return email


def get(conn: db.Conn, actor: Actor, company_id: int) -> db.Row:
    scope(actor, company_id)
    row = db.one(
        conn,
        "SELECT c.*, p.name price_list FROM companies c"
        " JOIN price_lists p ON p.id = c.price_list_id WHERE c.id = ?",
        company_id,
    )
    if not row:
        raise NotFound
    return row


def locations(conn: db.Conn, actor: Actor, company_id: int) -> list[db.Row]:
    scope(actor, company_id)
    return db.rows(
        conn, "SELECT * FROM locations WHERE company_id = ? AND active ORDER BY id", company_id
    )


def contacts(conn: db.Conn, actor: Actor, company_id: int) -> list[db.Row]:
    scope(actor, company_id)
    return db.rows(
        conn, "SELECT * FROM contacts WHERE company_id = ? AND active ORDER BY id", company_id
    )


def invoice_emails(conn: db.Conn, company_id: int) -> list[str]:
    return [
        row["email"]
        for row in db.rows(
            conn,
            "SELECT email FROM contacts WHERE company_id = ? AND active AND gets_invoices"
            " ORDER BY id",
            company_id,
        )
    ]


def listing(conn: db.Conn, actor: Actor) -> list[db.Row]:
    require(actor, "enter_orders")
    return db.rows(
        conn,
        "SELECT c.*, p.name price_list, (SELECT MAX(created_at) FROM orders o"
        "   WHERE o.company_id = c.id AND o.status = 'approved') last_order"
        " FROM companies c JOIN price_lists p ON p.id = c.price_list_id"
        " ORDER BY c.active DESC, c.name",
    )


def add(
    conn: db.Conn,
    actor: Actor,
    *,
    name: str,
    contact: str,
    email: str,
    address: str,
    price_list_id: int,
    terms_days: int,
) -> int:
    require(actor, "manage")
    name, email = name.strip(), clean_email(email)
    if not name or not address.strip() or not contact.strip():
        raise Problem("A store needs a name, a buyer and a delivery address.")
    with db.tx(conn):
        if db.one(conn, "SELECT 1 FROM companies WHERE name = ?", name):
            raise Problem(f"{name} is already on the list.")
        _email_is_free(conn, email)
        if not db.one(conn, "SELECT 1 FROM price_lists WHERE id = ?", price_list_id):
            raise Problem("Pick a price list.")
        company_id = db.insert(
            conn,
            "companies",
            name=name,
            price_list_id=price_list_id,
            terms_days=_terms(terms_days),
            billing_address=address.strip(),
            created_at=clock.stamp(),
        )
        db.insert(conn, "locations", company_id=company_id, name="Main", address=address.strip())
        db.insert(conn, "contacts", company_id=company_id, name=contact.strip(), email=email)
        audit.write(
            conn, actor, "added", "company", company_id, f"{name} added", company_id=company_id
        )
    return company_id


def _terms(days: int) -> int:
    if not 0 <= days <= 120:
        raise Problem("Payment terms must be from 0 to 120 days.")
    return days


def _email_is_free(conn: db.Conn, email: str) -> None:
    if db.one(conn, "SELECT 1 FROM contacts WHERE email = ?", email):
        raise Problem(f"{email} already belongs to a store.")


def change(conn: db.Conn, actor: Actor, company_id: int, **fields: Any) -> None:
    """Change a store's own settings. Only known fields are accepted."""
    require(actor, "manage")
    allowed = {
        "price_list_id",
        "terms_days",
        "trusted",
        "limit_cents",
        "billing_address",
        "cert_number",
        "cert_year",
        "note",
        "active",
    }
    if not fields or set(fields) - allowed:
        raise Problem("That can’t be changed here.")
    if "terms_days" in fields:
        _terms(fields["terms_days"])
    if fields.get("trusted") and fields.get("limit_cents", 1) <= 0:
        raise Problem("Set a dollar limit for a trusted store.")
    with db.tx(conn):
        before = get(conn, actor, company_id)
        changed = {key: value for key, value in fields.items() if before[key] != value}
        if not changed:
            return
        db.update(conn, "companies", company_id, **changed)
        audit.write(
            conn,
            actor,
            "changed",
            "company",
            company_id,
            f"{before['name']} updated",
            company_id=company_id,
            before={key: before[key] for key in changed},
            after=changed,
        )


def add_location(
    conn: db.Conn, actor: Actor, company_id: int, name: str, address: str, note: str, method: str
) -> int:
    require(actor, "manage")
    if not name.strip() or not address.strip() or method not in {"hand", "ship"}:
        raise Problem("A location needs a name and an address.")
    with db.tx(conn):
        company = get(conn, actor, company_id)
        location_id = db.insert(
            conn,
            "locations",
            company_id=company_id,
            name=name.strip(),
            address=address.strip(),
            delivery_note=note.strip(),
            method=method,
        )
        audit.write(
            conn,
            actor,
            "added",
            "location",
            location_id,
            f"{name.strip()} added to {company['name']}",
            company_id=company_id,
        )
    return location_id


def change_location(
    conn: db.Conn, actor: Actor, company_id: int, location_id: int, **fields: Any
) -> None:
    require(actor, "manage")
    if set(fields) - {"name", "address", "delivery_note", "method", "active"}:
        raise Problem("That can’t be changed here.")
    with db.tx(conn):
        found = db.one(
            conn, "SELECT * FROM locations WHERE id = ? AND company_id = ?", location_id, company_id
        )
        if not found:
            raise NotFound
        others = db.value(
            conn,
            "SELECT COUNT(*) FROM locations WHERE company_id = ? AND active AND id != ?",
            company_id,
            location_id,
        )
        if fields.get("active") == 0 and not others:
            raise Problem("A store needs at least one delivery location.")
        db.update(conn, "locations", location_id, **fields)
        audit.write(
            conn,
            actor,
            "changed",
            "location",
            location_id,
            f"{found['name']} updated",
            company_id=company_id,
        )


def add_contact(
    conn: db.Conn,
    actor: Actor,
    company_id: int,
    name: str,
    email: str,
    *,
    can_sign_in: bool,
    gets_invoices: bool,
) -> int:
    require(actor, "manage")
    email = clean_email(email)
    if not name.strip():
        raise Problem("Give the person a name.")
    with db.tx(conn):
        get(conn, actor, company_id)
        _email_is_free(conn, email)
        contact_id = db.insert(
            conn,
            "contacts",
            company_id=company_id,
            name=name.strip(),
            email=email,
            can_sign_in=int(can_sign_in),
            gets_invoices=int(gets_invoices),
        )
        audit.write(
            conn,
            actor,
            "added",
            "contact",
            contact_id,
            f"{name.strip()} added",
            company_id=company_id,
        )
    return contact_id


def remove_contact(conn: db.Conn, actor: Actor, company_id: int, contact_id: int) -> None:
    """Sign them out everywhere and free the address for another store."""
    require(actor, "manage")
    with db.tx(conn):
        found = db.one(
            conn,
            "SELECT * FROM contacts WHERE id = ? AND company_id = ? AND active",
            contact_id,
            company_id,
        )
        if not found:
            raise NotFound
        conn.execute("DELETE FROM sessions WHERE contact_id = ?", (contact_id,))
        conn.execute("DELETE FROM login_links WHERE contact_id = ?", (contact_id,))
        db.update(
            conn, "contacts", contact_id, active=0, email=f"{found['email']}#removed{contact_id}"
        )
        audit.write(
            conn,
            actor,
            "removed",
            "contact",
            contact_id,
            f"{found['name']} removed",
            company_id=company_id,
        )


def set_own_price(
    conn: db.Conn,
    actor: Actor,
    company_id: int,
    size_id: int,
    choice: str,
    cents: int | None = None,
) -> None:
    """choice: 'list' follows the price list, 'own' uses cents, 'hidden' hides the size."""
    require(actor, "manage")
    if choice not in {"list", "own", "hidden"} or (choice == "own" and not cents):
        raise Problem("Pick the list price, a price of its own, or hidden.")
    with db.tx(conn):
        company = get(conn, actor, company_id)
        key = (company_id, size_id)
        old = db.one(
            conn, "SELECT cents FROM company_prices WHERE company_id = ? AND size_id = ?", *key
        )
        new = None if choice == "hidden" else cents
        if (old is None and choice == "list") or (old and choice != "list" and old["cents"] == new):
            return
        conn.execute("DELETE FROM company_prices WHERE company_id = ? AND size_id = ?", key)
        if choice != "list":
            db.insert(conn, "company_prices", company_id=company_id, size_id=size_id, cents=new)
        audit.write(
            conn,
            actor,
            "priced",
            "company",
            company_id,
            f"{company['name']}’s prices changed",
            company_id=company_id,
            size_id=size_id,
            choice=choice,
            cents=new,
            before=old["cents"] if old else "list",
        )
