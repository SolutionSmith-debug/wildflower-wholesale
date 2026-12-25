"""Money owed, recorded checks, sales, and emails that wait for an OK."""

from __future__ import annotations

import json

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response

from app import clock, db, money
from app.actors import NotFound, Problem, require
from app.integrations.books import BooksError
from app.services import invoices, jobs, letters, mailer, papers, payments, reports, stores
from app.web import core
from app.web.core import ConnDep, OfficeDep, OfficeForm, PortalDep
from app.web.store import pdf

router = APIRouter(prefix="/office")


@router.get("/money")
def owed(request: Request, conn: ConnDep, actor: OfficeDep) -> Response:
    return core.page(
        request, "office/owed.html", tab="money", view="owed", owed=reports.owed(conn, actor),
        bills=invoices.open_list(conn, actor),
    )  # fmt: skip


@router.get("/money/sales")
def sales(request: Request, conn: ConnDep, actor: OfficeDep) -> Response:
    return core.page(
        request, "office/sales.html", tab="money", view="sales", today=clock.today(),
        months=reports.sales_by_month(conn, actor), sellers=reports.best_sellers(conn, actor),
        quiet=reports.quiet_stores(conn, actor),
    )  # fmt: skip


@router.get("/money/{invoice_id}")
def one(request: Request, conn: ConnDep, actor: OfficeDep, invoice_id: int) -> Response:
    bill = invoices.get(conn, actor, invoice_id)
    return core.page(
        request, "office/invoice.html", tab="money", bill=bill, today=clock.today(),
        lines=invoices.lines(conn, bill["order_id"]), methods=payments.METHODS,
        payments=payments.for_invoice(conn, invoice_id), entry_key=payments.new_entry_key(),
        emails=db.rows(
            conn, "SELECT * FROM emails WHERE invoice_id = ? AND state != 'dropped' ORDER BY id",
            invoice_id,
        ),
    )  # fmt: skip


@router.get("/money/{invoice_id}/invoice.pdf")
def invoice_pdf(conn: ConnDep, actor: OfficeDep, invoice_id: int) -> Response:
    bill = invoices.get(conn, actor, invoice_id)
    return pdf(papers.invoice_pdf(conn, invoice_id), f"Invoice {bill['number'] or 'draft'}.pdf")


@router.get("/money/{invoice_id}/receipt/{payment_id}.pdf")
def receipt_pdf(conn: ConnDep, actor: OfficeDep, invoice_id: int, payment_id: int) -> Response:
    bill = invoices.get(conn, actor, invoice_id)
    if payment_id not in {row["id"] for row in payments.for_invoice(conn, invoice_id)}:
        raise NotFound
    return pdf(papers.receipt_pdf(conn, payment_id), f"Receipt {bill['number']}.pdf")


@router.post("/money/{invoice_id}/payment")
def record(
    request: Request, conn: ConnDep, actor: OfficeDep, form: OfficeForm, invoice_id: int,
    tasks: BackgroundTasks,
) -> Response:  # fmt: skip
    payments.record(
        conn, actor, invoice_id, money.parse(core.text(form, "amount")), core.text(form, "method"),
        core.text(form, "reference"), core.a_day(form, "paid_on"), core.text(form, "entry_key"),
    )  # fmt: skip
    core.kick(request, tasks)
    return core.go("/office/money", "Payment recorded. The receipt goes out by itself.")


@router.post("/money/{invoice_id}/send-anyway")
def send_anyway(
    request: Request, conn: ConnDep, actor: OfficeDep, _form: OfficeForm, invoice_id: int,
    tasks: BackgroundTasks,
) -> Response:  # fmt: skip
    invoices.send_without_link(conn, actor, invoice_id)
    core.kick(request, tasks)
    return core.go(f"/office/money/{invoice_id}", "Sent without a Pay button.")


@router.post("/money/{invoice_id}/try-again")
def try_again(
    request: Request, conn: ConnDep, actor: OfficeDep, _form: OfficeForm, invoice_id: int,
    tasks: BackgroundTasks,
) -> Response:  # fmt: skip
    invoices.look_again(conn, actor, invoice_id)
    core.kick(request, tasks)
    return core.go(f"/office/money/{invoice_id}", "Checking with QuickBooks.")


@router.post("/money/check-now")
def check_now(
    portal: PortalDep, conn: ConnDep, actor: OfficeDep, _form: OfficeForm, request: Request,
    tasks: BackgroundTasks,
) -> Response:  # fmt: skip
    require(actor, "see_money")
    try:
        payments.sync(conn, portal.tools(conn))
    except BooksError as error:
        raise Problem(str(error)) from error
    core.kick(request, tasks)
    return core.go("/office/money", "Checked for new payments.")


@router.get("/emails/{email_id}")
def email(request: Request, conn: ConnDep, actor: OfficeDep, email_id: int) -> Response:
    found = mailer.get(conn, actor, email_id)
    to = json.loads(found["recipients"])
    return core.page(request, "office/email.html", tab="today", email=found, to=to)


@router.post("/emails/{email_id}/send")
def release(
    request: Request, conn: ConnDep, actor: OfficeDep, _form: OfficeForm, email_id: int,
    tasks: BackgroundTasks,
) -> Response:  # fmt: skip
    mailer.release(conn, actor, email_id)
    core.kick(request, tasks)
    return core.go("/office", "Sent.")


@router.post("/emails/{email_id}/drop")
def drop(conn: ConnDep, actor: OfficeDep, _form: OfficeForm, email_id: int) -> Response:
    mailer.drop(conn, actor, email_id)
    return core.go("/office", "It won’t be sent.")


@router.post("/stores/{company_id}/note")
def note(
    request: Request, conn: ConnDep, actor: OfficeDep, form: OfficeForm, company_id: int
) -> Response:
    """Save a note to a store. It waits under Needs you, where it can be read once more."""
    require(actor, "manage")
    company = stores.get(conn, actor, company_id)
    subject, body = core.text(form, "subject"), core.text(form, "body")
    if not subject or not body:
        raise Problem("Write a subject and a note.")
    letter = letters.note(conn, subject[:150], company["name"], body[:4000])
    email_id = mailer.queue(
        conn, f"note:{core.text(form, 'key')}", "note", letter, held=True, company_id=company_id,
        written_by=actor.name,
    )  # fmt: skip
    return core.go(f"/office/emails/{email_id}" if email_id else "/office")


@router.post("/jobs/retry")
def retry(
    request: Request, conn: ConnDep, actor: OfficeDep, _form: OfficeForm, tasks: BackgroundTasks
) -> Response:
    require(actor, "manage")
    for job in jobs.troubled(conn):
        jobs.retry(conn, job["id"])
    core.kick(request, tasks)
    return core.go("/office/settings/connections", "Trying again now.")
