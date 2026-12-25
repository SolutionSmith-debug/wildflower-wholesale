"""Stores, prices, flavors, seasonal batches and shared files."""

from __future__ import annotations

import secrets
from datetime import date

from fastapi import APIRouter, BackgroundTasks, Request, UploadFile
from fastapi.responses import Response

from app import clock, db, money
from app.actors import Problem, can, require
from app.services import catalog, invoices, letters, mailer, orders, resources, rules, stores
from app.web import core
from app.web.core import ConnDep, OfficeDep, OfficeForm, PortalDep

router = APIRouter(prefix="/office")


@router.get("/stores")
def listing(request: Request, conn: ConnDep, actor: OfficeDep) -> Response:
    return core.page(
        request, "office/stores.html", tab="stores", view="stores",
        stores=stores.listing(conn, actor), year=clock.today().year,
    )  # fmt: skip


@router.get("/stores/new")
def new_page(request: Request, conn: ConnDep, actor: OfficeDep) -> Response:
    require(actor, "manage")
    return core.page(
        request, "office/new_store.html", tab="stores", lists=_lists(conn),
        terms=rules.get(conn, "default_terms_days"),
    )  # fmt: skip


def _lists(conn: db.Conn) -> list[db.Row]:
    return db.rows(conn, "SELECT * FROM price_lists ORDER BY is_default DESC, name")


@router.post("/stores/new")
def add(conn: ConnDep, actor: OfficeDep, form: OfficeForm) -> Response:
    company_id = stores.add(
        conn, actor, name=core.text(form, "name"), contact=core.text(form, "contact"),
        email=core.text(form, "email"), address=core.text(form, "address"),
        price_list_id=core.whole(form, "price_list"), terms_days=core.whole(form, "terms"),
    )  # fmt: skip
    return core.go(f"/office/stores/{company_id}", "Store added.")


@router.get("/stores/{company_id}")
def one(request: Request, conn: ConnDep, actor: OfficeDep, company_id: int) -> Response:
    company = stores.get(conn, actor, company_id)
    own = {
        row["size_id"]: row["cents"]
        for row in db.rows(conn, "SELECT * FROM company_prices WHERE company_id = ?", company_id)
    }
    listed = {
        row["size_id"]: row["cents"]
        for row in db.rows(
            conn, "SELECT * FROM list_prices WHERE price_list_id = ?", company["price_list_id"]
        )
    }
    return core.page(
        request, "office/one_store.html", tab="stores", company=company, lists=_lists(conn),
        locations=stores.locations(conn, actor, company_id), own=own, listed=listed,
        contacts=stores.contacts(conn, actor, company_id), key=secrets.token_hex(12),
        sizes=db.rows(conn, "SELECT * FROM sizes ORDER BY sort"), year=clock.today().year,
        recent=orders.history(conn, actor, company_id, 6),
        late=invoices.days_late(conn, company_id) if can(actor, "see_money") else 0,
    )  # fmt: skip


@router.post("/stores/{company_id}/terms")
def terms(conn: ConnDep, actor: OfficeDep, form: OfficeForm, company_id: int) -> Response:
    limit = core.text(form, "limit")
    stores.change(
        conn, actor, company_id, price_list_id=core.whole(form, "price_list"),
        terms_days=core.whole(form, "terms"), trusted=int(core.text(form, "trusted") == "1"),
        limit_cents=money.parse(limit) if limit else 0,
    )  # fmt: skip
    return core.go(f"/office/stores/{company_id}", "Saved.")


@router.post("/stores/{company_id}/details")
def details(conn: ConnDep, actor: OfficeDep, form: OfficeForm, company_id: int) -> Response:
    stores.change(
        conn, actor, company_id, billing_address=core.text(form, "billing_address")[:500],
        cert_number=core.text(form, "cert_number")[:40], note=core.text(form, "note")[:1000],
        cert_year=core.whole(form, "cert_year") if core.text(form, "cert_year") else None,
        active=int(core.text(form, "active") == "1"),
    )  # fmt: skip
    return core.go(f"/office/stores/{company_id}", "Saved.")


@router.post("/stores/{company_id}/prices")
def own_prices(conn: ConnDep, actor: OfficeDep, form: OfficeForm, company_id: int) -> Response:
    with db.tx(conn):
        for size in db.rows(conn, "SELECT id, name FROM sizes"):
            choice, amount = core.text(form, f"c{size['id']}"), core.text(form, f"a{size['id']}")
            if choice == "own" and not amount:
                raise Problem(f"Type a price for {size['name']}.")
            cents = money.parse(amount) if choice == "own" else None
            stores.set_own_price(conn, actor, company_id, size["id"], choice, cents)
    return core.go(f"/office/stores/{company_id}", "Prices saved.")


@router.post("/stores/{company_id}/locations")
def add_location(conn: ConnDep, actor: OfficeDep, form: OfficeForm, company_id: int) -> Response:
    stores.add_location(
        conn, actor, company_id, core.text(form, "name")[:80], core.text(form, "address")[:300],
        core.text(form, "delivery_note")[:300], core.text(form, "method"),
    )  # fmt: skip
    return core.go(f"/office/stores/{company_id}", "Location added.")


@router.post("/stores/{company_id}/locations/{location_id}")
def change_location(
    conn: ConnDep, actor: OfficeDep, form: OfficeForm, company_id: int, location_id: int
) -> Response:
    if core.text(form, "remove") == "1":
        stores.change_location(conn, actor, company_id, location_id, active=0)
        return core.go(f"/office/stores/{company_id}", "Location removed.")
    name, address = core.text(form, "name")[:80], core.text(form, "address")[:300]
    if not name or not address or core.text(form, "method") not in {"hand", "ship"}:
        raise Problem("A location needs a name and an address.")
    stores.change_location(
        conn, actor, company_id, location_id, name=name, address=address,
        delivery_note=core.text(form, "delivery_note")[:300], method=core.text(form, "method"),
    )  # fmt: skip
    return core.go(f"/office/stores/{company_id}", "Saved.")


@router.post("/stores/{company_id}/people")
def add_person(conn: ConnDep, actor: OfficeDep, form: OfficeForm, company_id: int) -> Response:
    stores.add_contact(
        conn, actor, company_id, core.text(form, "name")[:80], core.text(form, "email"),
        can_sign_in=core.text(form, "can_sign_in") == "1",
        gets_invoices=core.text(form, "gets_invoices") == "1",
    )  # fmt: skip
    return core.go(f"/office/stores/{company_id}", "Added.")


@router.post("/stores/{company_id}/people/{contact_id}/remove")
def remove_person(
    conn: ConnDep, actor: OfficeDep, _form: OfficeForm, company_id: int, contact_id: int
) -> Response:
    stores.remove_contact(conn, actor, company_id, contact_id)
    return core.go(f"/office/stores/{company_id}", "Removed, and signed out everywhere.")


@router.get("/prices")
def prices(request: Request, conn: ConnDep, actor: OfficeDep) -> Response:
    require(actor, "manage")
    cents = {
        (row["price_list_id"], row["size_id"]): row["cents"]
        for row in db.rows(conn, "SELECT * FROM list_prices")
    }
    return core.page(
        request, "office/prices.html", tab="stores", view="prices", lists=_lists(conn),
        sizes=db.rows(conn, "SELECT * FROM sizes ORDER BY sort"), cents=cents,
    )  # fmt: skip


@router.post("/prices/lists")
def add_list(conn: ConnDep, actor: OfficeDep, form: OfficeForm) -> Response:
    catalog.add_price_list(conn, actor, core.text(form, "name")[:60], core.whole(form, "copy"))
    return core.go("/office/prices", "Price list added.")


@router.post("/prices/{list_id}")
def save_prices(conn: ConnDep, actor: OfficeDep, form: OfficeForm, list_id: int) -> Response:
    with db.tx(conn):
        for size in db.rows(conn, "SELECT id FROM sizes"):
            amount = core.text(form, f"a{size['id']}")
            cents = money.parse(amount) if amount else None
            catalog.set_list_price(conn, actor, list_id, size["id"], cents)
    return core.go("/office/prices", "Prices saved. Orders already placed keep their price.")


@router.get("/flavors")
def flavors(request: Request, conn: ConnDep, actor: OfficeDep) -> Response:
    require(actor, "manage")
    batches = db.rows(
        conn, "SELECT b.*, f.name flavor, (SELECT COALESCE(SUM(l.cases * s.ounces_per_case), 0)"
        " FROM order_lines l JOIN orders o ON o.id = l.order_id JOIN products p"
        " ON p.id = l.product_id JOIN sizes s ON s.id = p.size_id WHERE l.batch_id = b.id"
        " AND o.status IN ('submitted','approved')) sold FROM batches b"
        " JOIN flavors f ON f.id = b.flavor_id WHERE b.closed_at IS NULL ORDER BY b.ready_on",
    )  # fmt: skip
    found = db.rows(conn, "SELECT * FROM flavors ORDER BY active DESC, seasonal, sort, name")
    return core.page(
        request, "office/flavors.html", tab="stores", view="flavors", flavors=found,
        batches=batches, today=clock.today(),
    )  # fmt: skip


@router.post("/flavors")
def add_flavor(conn: ConnDep, actor: OfficeDep, form: OfficeForm) -> Response:
    catalog.add_flavor(
        conn, actor, core.text(form, "name")[:60], core.text(form, "code"),
        core.text(form, "seasonal") == "1",
    )  # fmt: skip
    return core.go("/office/flavors", "Flavor added.")


@router.post("/flavors/{flavor_id}/switch")
def switch(conn: ConnDep, actor: OfficeDep, form: OfficeForm, flavor_id: int) -> Response:
    catalog.switch_flavor(conn, actor, flavor_id, core.text(form, "active") == "1")
    return core.go("/office/flavors", "Saved.")


@router.post("/batches")
def post_batch(conn: ConnDep, actor: OfficeDep, form: OfficeForm) -> Response:
    last_day: date | None = core.a_day(form, "order_by") if core.text(form, "order_by") else None
    catalog.post_batch(
        conn, actor, core.whole(form, "flavor"), core.text(form, "label")[:60],
        core.a_day(form, "ready_on"), order_by=last_day, note=core.text(form, "note")[:300],
        pounds=core.whole(form, "pounds") if core.text(form, "pounds") else None,
    )  # fmt: skip
    return core.go("/office/flavors", "Posted. Stores can order it now.")


@router.post("/batches/{batch_id}/close")
def close_batch(conn: ConnDep, actor: OfficeDep, _form: OfficeForm, batch_id: int) -> Response:
    catalog.close_batch(conn, actor, batch_id)
    return core.go("/office/flavors", "Closed. Orders already placed still stand.")


@router.post("/batches/{batch_id}/announce")
def announce(
    request: Request, conn: ConnDep, actor: OfficeDep, _form: OfficeForm, batch_id: int,
    tasks: BackgroundTasks,
) -> Response:  # fmt: skip
    """Email every store that can order it. Once per batch, and only when the owner asks."""
    require(actor, "send")
    row = db.one(
        conn, "SELECT b.*, f.name flavor FROM batches b JOIN flavors f ON f.id = b.flavor_id"
        " WHERE b.id = ? AND b.closed_at IS NULL", batch_id,
    )  # fmt: skip
    if not row:
        raise Problem("That batch is closed.")
    letter, sent = letters.batch(conn, core.portal(request).config.base_url, row), 0
    for company in db.rows(conn, "SELECT id FROM companies WHERE active"):
        people = [
            c["email"] for c in stores.contacts(conn, actor, company["id"]) if c["can_sign_in"]
        ]
        if people:
            sent += mailer.queue(
                conn, f"batch:{batch_id}:{company['id']}", "batch", letter, to=people,
                company_id=company["id"],
            ) is not None  # fmt: skip
    core.kick(request, tasks)
    return core.go("/office/flavors", f"Emailed {sent} stores." if sent else "Already announced.")


@router.get("/resources")
def files(request: Request, conn: ConnDep, actor: OfficeDep) -> Response:
    require(actor, "manage")
    return core.page(
        request, "office/resources.html", tab="stores", view="files", files=resources.listing(conn)
    )


@router.post("/resources")
def add_file(portal: PortalDep, conn: ConnDep, actor: OfficeDep, form: OfficeForm) -> Response:
    upload = form.get("file")
    if not isinstance(upload, UploadFile) and not hasattr(upload, "file"):
        raise Problem("Pick a file.")
    content = upload.file.read(resources.MAX_BYTES + 1)  # type: ignore[union-attr]
    resources.add(conn, actor, portal.config.data_dir, core.text(form, "title"), content)
    return core.go("/office/resources", "Shared with stores.")


@router.post("/resources/{resource_id}/remove")
def remove_file(conn: ConnDep, actor: OfficeDep, _form: OfficeForm, resource_id: int) -> Response:
    resources.remove(conn, actor, resource_id)
    return core.go("/office/resources", "Removed.")
