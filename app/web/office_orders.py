"""Today, orders, the bake list and deliveries."""

from __future__ import annotations

from datetime import date
from typing import Any

import segno
from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response

from app import clock, db
from app.actors import NotFound, Problem, can
from app.services import autopilot, calendar, orders, reports, stores
from app.web import core, order_form
from app.web.core import ConnDep, OfficeDep, OfficeForm

router = APIRouter(prefix="/office")


@router.get("")
def today(request: Request, conn: ConnDep, actor: OfficeDep) -> Response:
    day = calendar.this_week(conn)
    hour = clock.local_now().hour
    return core.page(
        request, "office/today.html", tab="today", today=clock.today(), day=day,
        greeting="Good morning" if hour < 12 else "Good afternoon" if hour < 17 else "Good evening",
        needs=reports.needs_you(conn, actor),
        handled=reports.handled(conn) if can(actor, "see_money") else [],
        ounces=sum(amount for _, amount in reports.bake(conn, day)["approved"]),
        stops=len(reports.stops(conn, actor, day)),
    )  # fmt: skip


@router.get("/orders")
def listing(request: Request, conn: ConnDep, actor: OfficeDep, show: str = "open") -> Response:
    show = show if show in {"open", "all"} else "open"
    return core.page(
        request, "office/orders.html", tab="orders", view="list", show=show,
        orders=reports.order_rows(conn, actor, show), progress=reports.progress,
    )  # fmt: skip


def _day(conn: db.Conn, day: str) -> date:
    try:
        return date.fromisoformat(day) if day else calendar.this_week(conn)
    except ValueError as error:
        raise NotFound from error


@router.get("/orders/bake")
def bake(request: Request, conn: ConnDep, actor: OfficeDep, day: str = "") -> Response:
    chosen = _day(conn, day)
    return core.page(
        request, "office/bake.html", tab="orders", view="bake", day=chosen,
        days=reports.days_with_orders(conn), lists=reports.bake(conn, chosen),
        pack=reports.pack(conn, chosen),
    )  # fmt: skip


@router.get("/orders/deliver")
def deliver(request: Request, conn: ConnDep, actor: OfficeDep, day: str = "") -> Response:
    chosen = _day(conn, day)
    stops = reports.stops(conn, actor, chosen)
    left = [s["address"] for s in stops if s["method"] == "hand" and not s["delivered_at"]]
    return core.page(
        request, "office/deliver.html", tab="orders", view="deliver", day=chosen, stops=stops,
        days=reports.days_with_orders(conn), map_link=reports.map_link(left), left=len(left),
    )  # fmt: skip


@router.get("/orders/slips")
def slips(request: Request, conn: ConnDep, actor: OfficeDep, day: str = "") -> Response:
    chosen = _day(conn, day)
    base = core.portal(request).config.base_url
    found = [
        {
            "order": orders.get(conn, actor, stop["id"]), "lines": orders.lines(conn, stop["id"]),
            "code": segno.make(f"{base}/store/again/{stop['id']}", micro=False),
        }
        for stop in reports.stops(conn, actor, chosen)
    ]  # fmt: skip
    return core.page(request, "office/slips.html", tab="orders", day=chosen, slips=found)


@router.get("/orders/new")
def pick_store(request: Request, conn: ConnDep, actor: OfficeDep, store: int = 0) -> Response:
    if not store:
        found = [row for row in stores.listing(conn, actor) if row["active"]]
        return core.page(request, "office/pick_store.html", tab="orders", stores=found)
    return _form_page(request, conn, actor, store)


def _form_page(
    request: Request, conn: db.Conn, actor: Any, store: int, *, status: int = 200,
    order_id: int = 0, problem: str = "", cart: dict[int, int] | None = None,
    typed: dict[str, str] | None = None,
) -> Response:  # fmt: skip
    return core.page(
        request, "office/order_form.html", status, tab="orders", problem=problem, order_id=order_id,
        **order_form.values(conn, actor, store, cart, typed, skip_order=order_id),
    )  # fmt: skip


@router.post("/orders/new")
def enter(
    request: Request, conn: ConnDep, actor: OfficeDep, form: OfficeForm, tasks: BackgroundTasks
) -> Response:
    store = core.whole(form, "store")
    try:
        order_id = orders.place(conn, actor, order_form.read(form, store, office=True))
    except (Problem, ValueError) as problem:
        return _form_page(
            request, conn, actor, store, status=422, problem=str(problem), cart=core.cart(form),
            typed=order_form.kept(form),
        )  # fmt: skip
    core.kick(request, tasks)
    return core.go(f"/office/orders/{order_id}")


@router.get("/orders/{order_id}")
def one(request: Request, conn: ConnDep, actor: OfficeDep, order_id: int) -> Response:
    order = orders.get(conn, actor, order_id)
    lines = orders.lines(conn, order_id)
    return core.page(
        request, "office/one_order.html", tab="orders", order=order, lines=lines,
        total=orders.total(conn, order), seen=orders.content_hash(conn, order),
        ounces=sum(line["ounces"] for line in lines), steps=reports.progress(order),
        log=db.rows(
            conn, "SELECT * FROM audit_log WHERE subject = 'order' AND subject_id = ? ORDER BY id",
            order_id,
        ),
    )  # fmt: skip


@router.get("/orders/{order_id}/change")
def change_page(request: Request, conn: ConnDep, actor: OfficeDep, order_id: int) -> Response:
    order = orders.get(conn, actor, order_id)
    shipping = order["shipping_cents"]
    typed = {
        "location": str(order["location_id"]), "deliver_on": order["deliver_on"],
        "po_number": order["po_number"], "note": order["note"],
        "shipping": f"{shipping // 100}.{shipping % 100:02d}" if shipping else "",
    }  # fmt: skip
    return _form_page(
        request, conn, actor, order["company_id"], order_id=order_id,
        cart=orders.cart_of(conn, order_id), typed=typed,
    )  # fmt: skip


@router.post("/orders/{order_id}/change")
def change(
    request: Request, conn: ConnDep, actor: OfficeDep, form: OfficeForm, order_id: int
) -> Response:
    store = orders.get(conn, actor, order_id)["company_id"]
    try:
        orders.edit(conn, actor, order_id, order_form.read(form, store, office=True))
    except (Problem, ValueError) as problem:
        return _form_page(
            request, conn, actor, store, status=422, order_id=order_id, problem=str(problem),
            cart=core.cart(form), typed=order_form.kept(form),
        )  # fmt: skip
    return core.go(f"/office/orders/{order_id}", "Order changed.")


@router.post("/orders/{order_id}/approve")
def approve(
    request: Request, conn: ConnDep, actor: OfficeDep, form: OfficeForm, order_id: int,
    tasks: BackgroundTasks,
) -> Response:  # fmt: skip
    orders.approve(conn, actor, order_id, core.text(form, "seen"))
    core.kick(request, tasks)
    return core.go("/office", "Approved. The invoice is on its way.")


@router.post("/orders/{order_id}/accept")
def accept(
    request: Request, conn: ConnDep, actor: OfficeDep, _form: OfficeForm, order_id: int,
    tasks: BackgroundTasks,
) -> Response:  # fmt: skip
    orders.accept_draft(conn, actor, order_id)
    core.kick(request, tasks)
    return core.go(f"/office/orders/{order_id}", "The draft is now an order.")


@router.post("/orders/{order_id}/decline")
def decline(conn: ConnDep, actor: OfficeDep, _form: OfficeForm, order_id: int) -> Response:
    orders.decline(conn, actor, order_id)
    return core.go("/office", "Declined. The store isn’t emailed, so let them know why.")


@router.post("/orders/{order_id}/cancel")
def cancel(
    request: Request, conn: ConnDep, actor: OfficeDep, _form: OfficeForm, order_id: int,
    tasks: BackgroundTasks,
) -> Response:  # fmt: skip
    orders.cancel(conn, actor, order_id)
    core.kick(request, tasks)
    return core.go(f"/office/orders/{order_id}", "Order canceled.")


@router.post("/orders/{order_id}/mark")
def mark(
    request: Request, conn: ConnDep, actor: OfficeDep, form: OfficeForm, order_id: int,
    tasks: BackgroundTasks,
) -> Response:  # fmt: skip
    step, done = core.text(form, "step"), core.text(form, "done") == "1"
    orders.mark(conn, actor, order_id, step, done)
    if step == "delivered" and done:
        autopilot.delivered(conn, order_id)
        core.kick(request, tasks)
    back = core.text(form, "back")
    return core.go(back if back.startswith("/office/") else f"/office/orders/{order_id}")
