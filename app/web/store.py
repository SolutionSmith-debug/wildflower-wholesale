"""The store side. Every route here is limited to the signed-in store's own company."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import FileResponse, Response

from app import clock, db
from app.actors import Actor, NotFound, Problem
from app.integrations.books import BooksError
from app.services import invoices, orders, papers, payments, people, reports, resources
from app.web import core, order_form
from app.web.core import ConnDep, PortalDep, StoreDep, StoreForm

router = APIRouter(prefix="/store")


@router.get("/sign-in")
def sign_in(request: Request, conn: ConnDep, next: str = "") -> Response:
    return core.page(request, "store/sign_in.html", next=next)


@router.post("/sign-in")
async def ask_for_link(request: Request, tasks: BackgroundTasks) -> Response:
    form = await request.form(max_files=0, max_fields=5)
    email, next_path = core.text(form, "email")[:200], core.text(form, "next")[:200]
    # The lookup runs after the reply, so its timing says nothing about who has an account.
    tasks.add_task(_send_link, core.portal(request), core.client_ip(request), email, next_path)
    return core.go("/store/check-email")


def _send_link(portal: core.Portal, ip: str, email: str, next_path: str) -> None:
    conn = db.connect(portal.config.db_path)
    try:
        people.throttle(conn, f"link-ip:{ip}", 20, timedelta(hours=1))
        people.throttle(conn, f"link:{email.lower()}", 5, timedelta(hours=1))
        people.send_store_link(conn, portal.config.base_url, email, next_path)
    except people.TooMany:
        return
    finally:
        conn.close()
    portal.work()


@router.get("/check-email")
def check_email(request: Request, conn: ConnDep) -> Response:
    return core.page(request, "store/check_email.html")


@router.get("/link/{token}")
def open_link(request: Request, conn: ConnDep, token: str) -> Response:
    """Only shows a button. Mail scanners open links, and that must not use this one up."""
    return core.page(request, "store/link.html", token=token)


@router.post("/link/{token}")
def use_link(request: Request, conn: ConnDep, token: str) -> Response:
    done = people.use_store_link(conn, token)
    if not done:
        return core.go("/store/sign-in", "That link has been used or has expired. Get a new one.")
    session, next_path = done
    reply = core.go(next_path or "/store")
    core.set_session(request, reply, core.STORE_COOKIE, session)
    return reply


@router.post("/sign-out")
def sign_out(request: Request, conn: ConnDep, _form: StoreForm) -> Response:
    people.sign_out(conn, request.cookies[core.STORE_COOKIE])
    reply = core.go("/store/sign-in")
    reply.delete_cookie(core.STORE_COOKIE)
    return reply


@router.get("")
def order_page(request: Request, conn: ConnDep, actor: StoreDep) -> Response:
    return _order_page(request, conn, actor)


def _order_page(
    request: Request, conn: db.Conn, actor: Actor, status: int = 200, **changes: Any
) -> Response:
    company_id = _company(actor)
    recent = [row for row in orders.history(conn, actor, company_id, 10) if row["cents"]]
    last = next((row for row in recent if row["status"] in {"approved", "submitted"}), None)
    values = order_form.values(
        conn, actor, company_id, changes.pop("cart", None), changes.pop("typed", None)
    )
    return core.page(
        request, "store/order.html", status, tab="order", last=last, **values, **changes
    )


def _company(actor: Actor) -> int:
    if actor.company_id is None:
        raise NotFound
    return actor.company_id


@router.post("/orders")
def send_order(
    request: Request, conn: ConnDep, actor: StoreDep, form: StoreForm, tasks: BackgroundTasks
) -> Response:
    try:
        people.throttle(conn, f"order:{actor.company_id}", 30, timedelta(hours=1))
        order_id = orders.place(conn, actor, order_form.read(form, _company(actor)))
    except Problem as problem:
        typed, cart = order_form.kept(form), core.cart(form)
        again = core.text(form, "again")
        if again.isdigit():
            return _again(request, conn, actor, int(again), 422, str(problem), typed)
        return _order_page(request, conn, actor, 422, problem=str(problem), cart=cart, typed=typed)
    core.kick(request, tasks)
    return core.go(f"/store/orders/{order_id}", "Thank you! Your order is in.")


@router.get("/again/{order_id}")
def again(request: Request, conn: ConnDep, actor: StoreDep, order_id: int) -> Response:
    """An earlier order, filled in at today's prices, one tap from being sent."""
    return _again(request, conn, actor, order_id)


def _again(
    request: Request, conn: db.Conn, actor: Actor, order_id: int, status: int = 200,
    problem: str = "", typed: dict[str, str] | None = None,
) -> Response:  # fmt: skip
    old = orders.get(conn, actor, order_id)
    quote_now = orders.quote(conn, old["company_id"], orders.cart_of(conn, order_id))
    then = {line["product_id"]: line["case_cents"] for line in orders.lines(conn, order_id)}
    filled = {"location": str(old["location_id"]), "po_number": "", "note": "", **(typed or {})}
    cart = {line.offer.product_id: line.cases for line in quote_now.lines}
    return core.page(
        request, "store/again.html", status, tab="orders", old=old, quote=quote_now, then=then,
        problem=problem, **order_form.values(conn, actor, old["company_id"], cart, filled),
    )  # fmt: skip


@router.get("/orders")
def my_orders(request: Request, conn: ConnDep, actor: StoreDep) -> Response:
    found = orders.history(conn, actor, _company(actor))
    return core.page(
        request, "store/orders.html", tab="orders", orders=found, progress=reports.progress,
        today=clock.today().isoformat(),
    )  # fmt: skip


@router.get("/orders/{order_id}")
def one_order(
    request: Request, conn: ConnDep, actor: StoreDep, order_id: int, tasks: BackgroundTasks
) -> Response:
    order = orders.get(conn, actor, order_id)
    paid = []
    if order["invoice_id"]:
        paid = payments.for_invoice(conn, order["invoice_id"])
        if order["bill_status"] == "open" and order["number"]:
            tasks.add_task(_look_for_payment, core.portal(request), order["invoice_id"])
    return core.page(
        request, "store/one_order.html", tab="orders", order=order, payments=paid,
        lines=orders.lines(conn, order_id), total=orders.total(conn, order),
        steps=reports.progress(order),
    )  # fmt: skip


def _look_for_payment(portal: core.Portal, invoice_id: int) -> None:
    """Coming back from the payment page proves nothing, so ask the books. Once a minute at most."""
    conn = db.connect(portal.config.db_path)
    try:
        people.throttle(conn, f"look:{invoice_id}", 1, timedelta(minutes=1))
        row = db.one(conn, "SELECT books_id FROM invoices WHERE id = ?", invoice_id)
        if row and row["books_id"]:
            payments.refresh(conn, portal.tools(conn), [row["books_id"]])
            portal.work()
    except (people.TooMany, BooksError):
        return
    finally:
        conn.close()


@router.post("/orders/{order_id}/cancel")
def cancel(conn: ConnDep, actor: StoreDep, _form: StoreForm, order_id: int) -> Response:
    orders.cancel(conn, actor, order_id)
    return core.go(f"/store/orders/{order_id}", "Your order is canceled.")


def pdf(content: bytes, name: str) -> Response:
    headers = {"Content-Disposition": f"inline; filename*=UTF-8''{quote(name)}"}
    return Response(content, media_type="application/pdf", headers=headers)


@router.get("/invoices/{invoice_id}.pdf")
def invoice_pdf(conn: ConnDep, actor: StoreDep, invoice_id: int) -> Response:
    bill = invoices.get(conn, actor, invoice_id)
    if not bill["number"]:
        raise NotFound
    return pdf(papers.invoice_pdf(conn, invoice_id), f"Invoice {bill['number']}.pdf")


@router.get("/receipts/{payment_id}.pdf")
def receipt_pdf(conn: ConnDep, actor: StoreDep, payment_id: int) -> Response:
    row = db.one(
        conn, "SELECT invoice_id FROM payments WHERE id = ? AND books_id IS NOT NULL"
        " AND removed_at IS NULL", payment_id,
    )  # fmt: skip
    if not row:
        raise NotFound
    bill = invoices.get(conn, actor, row["invoice_id"])
    return pdf(papers.receipt_pdf(conn, payment_id), f"Receipt {bill['number']}.pdf")


@router.get("/resources")
def store_resources(request: Request, conn: ConnDep, actor: StoreDep) -> Response:
    return core.page(
        request, "store/resources.html", tab="resources", files=resources.listing(conn)
    )


@router.get("/resources/{resource_id}")
def one_resource(
    portal: PortalDep, conn: ConnDep, actor: StoreDep, resource_id: int
) -> FileResponse:
    path, row = resources.find(conn, portal.config.data_dir, resource_id)
    return FileResponse(path, media_type=row["mime"], filename=row["filename"])
