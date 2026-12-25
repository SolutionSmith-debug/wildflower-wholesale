"""Shared web plumbing: connections, sessions, form safety and page rendering."""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import date, datetime
from typing import Annotated, Any
from urllib.parse import quote, unquote

from fastapi import BackgroundTasks, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.datastructures import FormData

from app import clock, db, money
from app.actors import Actor, Problem, can
from app.config import Config
from app.integrations.mail import Mail
from app.services import autopilot, jobs, people, rules
from app.services.connection import Connection

OFFICE_COOKIE, STORE_COOKIE, FLASH_COOKIE = "wf_office", "wf_store", "wf_flash"


@dataclass(frozen=True)
class Portal:
    """Everything the server set up once, at the start."""

    config: Config
    connection: Connection
    mail: Mail
    templates: Jinja2Templates

    def tools(self, conn: db.Conn) -> jobs.Tools:
        return jobs.Tools(self.config, self.connection.books(conn), self.mail)

    def work(self) -> None:
        conn = db.connect(self.config.db_path)
        try:
            autopilot.work(conn, self.tools(conn))
        finally:
            conn.close()


class SignInNeeded(Exception):
    def __init__(self, kind: str, next_path: str = "") -> None:
        self.kind, self.next_path = kind, next_path


class BadForm(Exception):
    """The form is old, or it came from somewhere else."""


def portal(request: Request) -> Portal:
    found: Portal = request.app.state.portal
    return found


def _conn(request: Request) -> Iterator[db.Conn]:
    conn = db.connect(portal(request).config.db_path)
    request.state.conn = conn
    try:
        yield conn
    finally:
        conn.close()


PortalDep = Annotated[Portal, Depends(portal)]
ConnDep = Annotated[db.Conn, Depends(_conn, scope="function")]


def client_ip(request: Request) -> str:
    """Behind the tunnel the real address is in a header the tunnel sets."""
    header = portal(request).config.client_ip_header
    address = request.headers.get(header) if header else None
    return address or (request.client.host if request.client else "unknown")


def _session(request: Request, conn: db.Conn, kind: str, cookie: str) -> people.Session:
    token = request.cookies.get(cookie, "")
    found = people.session(conn, kind, token) if token else None
    if not found:
        raise SignInNeeded(kind, request.url.path if request.method == "GET" else "")
    request.state.session = found
    return found


def _office(request: Request, conn: ConnDep) -> Actor:
    return _session(request, conn, "office", OFFICE_COOKIE).actor


def _store(request: Request, conn: ConnDep) -> Actor:
    return _session(request, conn, "store", STORE_COOKIE).actor


OfficeDep = Annotated[Actor, Depends(_office)]
StoreDep = Annotated[Actor, Depends(_store)]


async def _form(request: Request) -> AsyncIterator[FormData]:
    """A posted form whose hidden token matches the session it came from."""
    async with request.form(max_files=1, max_fields=400) as form:
        session: people.Session = request.state.session
        if not secrets.compare_digest(str(form.get("csrf", "")), session.csrf):
            raise BadForm
        yield form


async def _office_form(request: Request, _actor: OfficeDep) -> AsyncIterator[FormData]:
    async for form in _form(request):
        yield form


async def _store_form(request: Request, _actor: StoreDep) -> AsyncIterator[FormData]:
    async for form in _form(request):
        yield form


OfficeForm = Annotated[FormData, Depends(_office_form)]
StoreForm = Annotated[FormData, Depends(_store_form)]


def text(form: FormData, name: str) -> str:
    value = form.get(name, "")
    return value.strip() if isinstance(value, str) else ""


def whole(form: FormData, name: str, default: int | None = None) -> int:
    value = text(form, name)
    if not value and default is not None:
        return default
    try:
        number = int(value)
    except ValueError as error:
        raise Problem(f"“{value}” isn’t a whole number.") from error
    if abs(number) > 1_000_000_000:
        raise Problem("That number is too big.")
    return number


def a_day(form: FormData, name: str) -> date:
    try:
        return date.fromisoformat(text(form, name))
    except ValueError as error:
        raise Problem("Pick a date.") from error


def cart(form: FormData) -> dict[int, int]:
    """Product counts from an order form. Anything that isn't a count is refused."""
    found: dict[int, int] = {}
    for key in form:
        if key.startswith("p") and key[1:].isascii() and key[1:].isdigit() and len(key) < 12:
            found[int(key[1:])] = whole(form, key, 0)
    return found


def page(request: Request, name: str, status: int = 200, **values: Any) -> HTMLResponse:
    session: people.Session | None = getattr(request.state, "session", None)
    with_defaults = {
        "actor": session.actor if session else None,
        "csrf": session.csrf if session else "",
        "business": rules.everything(request.state.conn) if hasattr(request.state, "conn") else {},
        "flash": unquote(request.cookies.get(FLASH_COOKIE, "")),
        "demo": portal(request).config.demo,
        "has_logo": request.app.state.logo is not None,
        **values,
    }
    reply = portal(request).templates.TemplateResponse(request, name, with_defaults, status)
    if with_defaults["flash"]:
        reply.delete_cookie(FLASH_COOKIE)
    return reply


def go(path: str, flash: str = "") -> Response:
    reply = RedirectResponse(path, 303)
    if flash:
        reply.set_cookie(
            FLASH_COOKIE, quote(flash[:400]), max_age=60, httponly=True, samesite="lax"
        )
    return reply


def set_session(request: Request, reply: Response, cookie: str, token: str) -> None:
    life = people.OFFICE_SESSION if cookie == OFFICE_COOKIE else people.STORE_SESSION
    reply.set_cookie(
        cookie,
        token,
        max_age=int(life.total_seconds()),
        httponly=True,
        samesite="lax",
        secure=portal(request).config.secure_cookies,
    )


def kick(request: Request, tasks: BackgroundTasks) -> None:
    """Do queued work right after the page is sent, instead of waiting for the timer."""
    tasks.add_task(portal(request).work)


def add_filters(templates: Jinja2Templates) -> None:
    def as_day(value: str | date) -> date:
        return date.fromisoformat(value[:10]) if isinstance(value, str) else value

    def when(value: str) -> str:
        local: datetime = clock.to_local(value)
        if local.date() == clock.today():
            return f"{local:%I:%M %p}".lstrip("0").lower()
        return f"{local:%b} {local.day}"

    templates.env.filters.update(
        money=money.show,
        short=money.short,
        plain=money.plain,
        when=when,
        on=lambda value: f"{clock.to_local(value):%B} {clock.to_local(value).day}",
        day=lambda value: f"{as_day(value):%A, %B} {as_day(value).day}",
        md=lambda value: f"{as_day(value):%B} {as_day(value).day}",
        lb=lambda ounces: (
            f"{ounces / 16:,.0f} lb" if ounces % 16 == 0 else f"{ounces / 16:,.1f} lb"
        ),
    )
    templates.env.globals.update(can=can)
