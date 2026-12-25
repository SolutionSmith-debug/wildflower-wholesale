"""The order form. Stores and the office fill in the same one."""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from itertools import groupby
from typing import Any

from starlette.datastructures import FormData

from app import db, money
from app.actors import Actor
from app.services import calendar, catalog, orders, rules, stores
from app.web import core


def read(form: FormData, company_id: int, *, office: bool = False) -> orders.Request:
    shipping = core.text(form, "shipping") if office else ""
    return orders.Request(
        company_id=company_id,
        location_id=core.whole(form, "location"),
        deliver_on=core.a_day(form, "deliver_on"),
        cart=core.cart(form),
        submit_key=core.text(form, "submit_key"),
        po_number=core.text(form, "po_number"),
        note=core.text(form, "note"),
        shipping_cents=money.parse(shipping) if shipping else 0,
    )


def kept(form: FormData) -> dict[str, str]:
    """What the person typed, so a mistake doesn't cost them the whole form."""
    names = ("location", "deliver_on", "submit_key", "po_number", "note", "shipping")
    return {name: core.text(form, name) for name in names}


def values(
    conn: db.Conn,
    actor: Actor,
    company_id: int,
    cart: Mapping[int, int] | None = None,
    typed: Mapping[str, Any] | None = None,
    *,
    skip_order: int = 0,
) -> dict[str, Any]:
    """Everything the order form shows."""
    cart = cart or {}
    offers = list(catalog.offers(conn, company_id, skip_order=skip_order).values())
    sizes = [(size, list(group)) for size, group in groupby(offers, key=lambda offer: offer.size)]
    chosen = [size for size, group in sizes if any(cart.get(o.product_id) for o in group)]
    return {
        "company": stores.get(conn, actor, company_id),
        "sizes": sizes,
        "first_size": chosen[0] if chosen else (sizes[0][0] if sizes else ""),
        "cart": cart,
        "days": calendar.upcoming(conn),
        "locations": stores.locations(conn, actor, company_id),
        "min_cases": rules.get(conn, "min_cases"),
        "typed": {"submit_key": secrets.token_hex(16), **(typed or {})},
    }
