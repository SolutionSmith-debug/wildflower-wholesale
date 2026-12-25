"""Office sign-in, QuickBooks notices, brand pictures and the practice pay page."""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response

from app import clock, db
from app.actors import NotFound, Problem
from app.integrations.practice_books import PracticeBooks
from app.services import autopilot, connection, passkeys, people
from app.web import core
from app.web.core import ConnDep, OfficeForm, PortalDep

router = APIRouter()
log = logging.getLogger("portal.entry")


@router.get("/")
def home() -> Response:
    return RedirectResponse("/store", 303)


@router.get("/health")
def health(conn: ConnDep) -> dict[str, str]:
    db.value(conn, "SELECT 1")
    return {"status": "ok"}


@router.get("/office/sign-in")
def sign_in(request: Request, conn: ConnDep) -> Response:
    return core.page(request, "office/sign_in.html")


@router.get("/office/join/{token}")
def join(request: Request, conn: ConnDep, token: str) -> Response:
    user = people.invited(conn, token)
    return core.page(request, "office/join.html", 200 if user else 410, user=user, token=token)


def _throttle(request: Request, conn: db.Conn) -> None:
    people.throttle(conn, f"passkey:{core.client_ip(request)}", 40, timedelta(minutes=15))


@router.post("/office/passkey/start")
def passkey_start(request: Request, portal: PortalDep, conn: ConnDep) -> JSONResponse:
    _throttle(request, conn)
    key, options = passkeys.start_sign_in(conn, portal.config)
    return JSONResponse({"key": key, "options": json.loads(options)})


@router.post("/office/passkey/finish")
def passkey_finish(
    request: Request, portal: PortalDep, conn: ConnDep, body: dict[str, Any]
) -> JSONResponse:
    _throttle(request, conn)
    token = passkeys.finish_sign_in(
        conn, portal.config, str(body.get("key", "")), body.get("credential") or {}
    )
    reply = JSONResponse({"go": "/office"})
    core.set_session(request, reply, core.OFFICE_COOKIE, token)
    return reply


@router.post("/office/join/{token}/start")
def join_start(request: Request, portal: PortalDep, conn: ConnDep, token: str) -> JSONResponse:
    _throttle(request, conn)
    user = people.invited(conn, token)
    if not user:
        raise Problem("This link has expired. Ask for a new one.")
    key, options = passkeys.start_adding(conn, portal.config, user)
    return JSONResponse({"key": key, "options": json.loads(options)})


@router.post("/office/join/{token}/finish")
def join_finish(
    request: Request, portal: PortalDep, conn: ConnDep, token: str, body: dict[str, Any]
) -> JSONResponse:
    session = passkeys.finish_adding(
        conn, portal.config, token, str(body.get("key", "")), body.get("credential") or {}
    )
    reply = JSONResponse({"go": "/office"})
    core.set_session(request, reply, core.OFFICE_COOKIE, session)
    return reply


@router.post("/office/sign-out")
def sign_out(request: Request, conn: ConnDep, _form: OfficeForm) -> Response:
    people.sign_out(conn, request.cookies[core.OFFICE_COOKIE])
    reply = core.go("/office/sign-in")
    reply.delete_cookie(core.OFFICE_COOKIE)
    return reply


@router.post("/hooks/quickbooks")
async def quickbooks_notice(request: Request, tasks: BackgroundTasks) -> Response:
    """A notice is only a hint. Check who sent it, then go and read the real record."""
    portal, body = core.portal(request), await request.body()
    header = request.headers.get("intuit-signature", "")
    if not connection.signature_ok(portal.config.qbo_verifier_token, body, header):
        return Response(status_code=401)
    tasks.add_task(_handle_notice, portal, body)
    return Response(status_code=200)


def _handle_notice(portal: core.Portal, body: bytes) -> None:
    conn = db.connect(portal.config.db_path)
    try:
        row = db.one(conn, "SELECT realm_id FROM books_connection WHERE confirmed")
        notices = connection.notice_ids(body)
        fresh = 0
        for realm, notice in notices:
            if row and realm == row["realm_id"]:
                fresh += conn.execute(
                    "INSERT OR IGNORE INTO notices VALUES (?, ?)", (notice, clock.stamp())
                ).rowcount
        if fresh:
            autopilot.check_payments(conn, portal.tools(conn))
            autopilot.work(conn, portal.tools(conn))
    except (KeyError, ValueError, TypeError, AttributeError):
        log.warning("A QuickBooks notice couldn’t be read")
    finally:
        conn.close()


@router.get("/brand/logo")
def logo(request: Request) -> FileResponse:
    if not request.app.state.logo:
        raise NotFound
    return FileResponse(request.app.state.logo, headers={"Cache-Control": "max-age=86400"})


@router.get("/brand/photo/{flavor_id}")
def photo(portal: PortalDep, conn: ConnDep, flavor_id: int) -> FileResponse:
    row = db.one(conn, "SELECT photo FROM flavors WHERE id = ?", flavor_id)
    folder = (portal.config.data_dir / "photos").resolve()
    path = (folder / row["photo"]).resolve() if row and row["photo"] else None
    if not path or path.parent != folder or not path.is_file():
        raise NotFound
    return FileResponse(path, headers={"Cache-Control": "max-age=86400"})


# ---- demo only: these don't exist on a real server

practice = APIRouter()


@practice.get("/practice")
def practice_door(request: Request, conn: ConnDep) -> Response:
    users = db.rows(conn, "SELECT * FROM users WHERE active ORDER BY id")
    contacts = db.rows(
        conn, "SELECT p.*, c.name company FROM contacts p JOIN companies c ON c.id = p.company_id"
        " WHERE p.active ORDER BY c.name LIMIT 4",
    )  # fmt: skip
    return core.page(request, "practice/door.html", users=users, contacts=contacts)


@practice.post("/practice/enter/{kind}/{person}")
def practice_enter(request: Request, conn: ConnDep, kind: str, person: int) -> Response:
    office = kind == "office"
    token = (people.start_office if office else people.start_store)(conn, person)
    reply = core.go("/office" if office else "/store")
    core.set_session(request, reply, core.OFFICE_COOKIE if office else core.STORE_COOKIE, token)
    return reply


@practice.get("/practice/pay/{books_id}")
def practice_pay_page(request: Request, conn: ConnDep, books_id: str) -> Response:
    bill = db.one(
        conn, "SELECT i.*, c.name company FROM invoices i JOIN companies c ON c.id = i.company_id"
        " WHERE i.books_id = ?", books_id,
    )  # fmt: skip
    if not bill:
        raise NotFound
    return core.page(request, "practice/pay.html", bill=bill)


@practice.post("/practice/pay/{books_id}")
def practice_pay(
    portal: PortalDep, conn: ConnDep, books_id: str, tasks: BackgroundTasks, request: Request,
    method: str = "Card",
) -> Response:  # fmt: skip
    bill = db.one(conn, "SELECT * FROM invoices WHERE books_id = ?", books_id)
    books = portal.connection.books(conn)
    if not bill or not isinstance(books, PracticeBooks) or bill["balance_cents"] <= 0:
        raise NotFound
    books.pay(books_id, bill["balance_cents"], method, clock.today())
    autopilot.check_payments(conn, portal.tools(conn))
    core.kick(request, tasks)
    return core.go(f"/store/orders/{bill['order_id']}")
