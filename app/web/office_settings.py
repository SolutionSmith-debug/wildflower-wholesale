"""Autopilot, house rules, the team, connected tools and the activity log."""

from __future__ import annotations

import secrets
from datetime import date

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import RedirectResponse, Response

from app import db
from app.actors import Problem, require
from app.integrations.books import BooksError
from app.services import jobs, people, rules
from app.web import core
from app.web.core import ConnDep, OfficeDep, OfficeForm, PortalDep

router = APIRouter(prefix="/office")

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
STATE_COOKIE = "wf_qbo_state"


@router.get("/settings")
def autopilot(request: Request, conn: ConnDep, actor: OfficeDep) -> Response:
    require(actor, "manage")
    return core.page(
        request, "office/autopilot.html", tab="today", view="autopilot", steps=rules.AUTOPILOT
    )


@router.post("/settings/autopilot")
def save_autopilot(conn: ConnDep, actor: OfficeDep, form: OfficeForm) -> Response:
    rules.save(conn, actor, {f"auto_{step}": core.text(form, step) for step in rules.AUTOPILOT})
    return core.go("/office/settings", "Saved.")


@router.get("/settings/rules")
def house_rules(request: Request, conn: ConnDep, actor: OfficeDep) -> Response:
    require(actor, "manage")
    return core.page(request, "office/rules.html", tab="today", view="rules", weekdays=WEEKDAYS)


@router.post("/settings/rules")
def save_rules(conn: ConnDep, actor: OfficeDep, form: OfficeForm) -> Response:
    numbers = (
        "min_cases", "delivery_weekday", "cutoff_days_before", "default_terms_days",
        "reminder1_days", "reminder2_days", "hold_days_late",
    )  # fmt: skip
    words = (
        "business_name", "tagline", "phone", "business_address", "website", "mail_from",
        "delivery_area",
    )  # fmt: skip
    try:
        skipped = sorted(
            {date.fromisoformat(day).isoformat() for day in core.text(form, "skip_dates").split()}
        )
    except ValueError as error:
        raise Problem("Write skipped days like 2027-07-02, one per line.") from error
    rules.save(
        conn,
        actor,
        {
            **{name: core.whole(form, name) for name in numbers},
            **{name: core.text(form, name)[:300] for name in words},
            "skip_dates": skipped,
        },
    )
    return core.go("/office/settings/rules", "Saved.")


@router.get("/settings/connections")
def connections(request: Request, conn: ConnDep, actor: OfficeDep) -> Response:
    require(actor, "manage")
    portal = core.portal(request)
    return core.page(
        request, "office/connections.html", tab="today", view="connections", config=portal.config,
        books=db.one(conn, "SELECT * FROM books_connection"), mail=portal.mail.name,
        troubled=jobs.troubled(conn),
    )  # fmt: skip


@router.post("/settings/assistant")
def assistant(conn: ConnDep, actor: OfficeDep, form: OfficeForm) -> Response:
    on = core.text(form, "on") == "1"
    rules.save(conn, actor, {"assistant_enabled": on})
    if not on:
        conn.execute("DELETE FROM assistant_tokens")
    word = "on" if on else "off, and every assistant is signed out"
    return core.go("/office/settings/connections", f"The assistant connection is {word}.")


@router.get("/settings/team")
def team(request: Request, conn: ConnDep, actor: OfficeDep) -> Response:
    require(actor, "manage")
    users = db.rows(
        conn, "SELECT u.*, (SELECT COUNT(*) FROM passkeys WHERE user_id = u.id) devices"
        " FROM users u WHERE active ORDER BY id",
    )  # fmt: skip
    return core.page(request, "office/team.html", tab="today", view="team", users=users)


@router.post("/settings/team")
def add_person(conn: ConnDep, actor: OfficeDep, form: OfficeForm) -> Response:
    people.add_user(
        conn, actor, core.text(form, "name")[:80], core.text(form, "email"), core.text(form, "role")
    )
    return core.go("/office/settings/team", "Added. Now make them a sign-in link.")


@router.post("/settings/team/{user_id}/link")
def make_link(
    request: Request, conn: ConnDep, actor: OfficeDep, _form: OfficeForm, user_id: int
) -> Response:
    token = people.invite(conn, actor, user_id)
    link = f"{core.portal(request).config.base_url}/office/join/{token}"
    return core.page(request, "office/invite.html", tab="today", link=link)


@router.post("/settings/team/{user_id}/remove")
def remove_person(conn: ConnDep, actor: OfficeDep, _form: OfficeForm, user_id: int) -> Response:
    people.remove_user(conn, actor, user_id)
    return core.go("/office/settings/team", "Removed, and signed out everywhere.")


@router.get("/activity")
def activity(request: Request, conn: ConnDep, actor: OfficeDep, before: int = 0) -> Response:
    require(actor, "manage")
    found = db.rows(
        conn, "SELECT * FROM audit_log WHERE id < ? ORDER BY id DESC LIMIT 60",
        before or 2**62,
    )  # fmt: skip
    return core.page(request, "office/activity.html", tab="today", view="activity", log=found)


# ---- connecting QuickBooks


@router.get("/quickbooks/connect")
def connect(portal: PortalDep, actor: OfficeDep) -> Response:
    require(actor, "manage")
    if portal.config.qbo_env == "off":
        raise Problem("Add the QuickBooks keys to the server first.")
    state = secrets.token_urlsafe(24)
    reply = RedirectResponse(portal.connection.sign_in.url(state), 303)
    reply.set_cookie(
        STATE_COOKIE, state, max_age=600, httponly=True, samesite="lax",
        secure=portal.config.secure_cookies,
    )  # fmt: skip
    return reply


@router.get("/quickbooks/return")
def returned(
    request: Request, portal: PortalDep, conn: ConnDep, actor: OfficeDep,
    state: str = "", code: str = "", realmId: str = "",
) -> Response:  # fmt: skip
    expected = request.cookies.get(STATE_COOKIE, "")
    if not expected or not secrets.compare_digest(state, expected) or not realmId.isdigit():
        raise Problem("QuickBooks didn’t finish connecting. Please try again.")
    try:
        portal.connection.connect(conn, actor, realmId, code)
    except BooksError as error:
        raise Problem(str(error)) from error
    reply = core.go("/office/settings/connections", "Now check that this is the right company.")
    reply.delete_cookie(STATE_COOKIE)
    return reply


@router.post("/quickbooks/confirm")
def confirm(
    request: Request, portal: PortalDep, conn: ConnDep, actor: OfficeDep, _form: OfficeForm,
    tasks: BackgroundTasks,
) -> Response:  # fmt: skip
    portal.connection.confirm(conn, actor)
    core.kick(request, tasks)
    return core.go("/office/settings/connections", "QuickBooks is connected.")


@router.post("/quickbooks/disconnect")
def disconnect(portal: PortalDep, conn: ConnDep, actor: OfficeDep, _form: OfficeForm) -> Response:
    portal.connection.disconnect(conn, actor)
    return core.go("/office/settings/connections", "QuickBooks is disconnected.")
