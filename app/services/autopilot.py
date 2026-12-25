"""Everything that runs by itself, on a timer. Each step is safe to run again."""

from __future__ import annotations

import logging
from datetime import date

from app import clock, db
from app.actors import SYSTEM
from app.integrations.books import BooksBusy
from app.services import invoices, jobs, letters, mailer, orders, payments, reports, rules

log = logging.getLogger("portal.autopilot")

HANDLERS: dict[str, jobs.Handler] = {
    "post_invoice": invoices.post,
    "void_invoice": invoices.post_void,
    "post_payment": payments.post,
    "send_email": mailer.send,
}


def work(conn: db.Conn, tools: jobs.Tools) -> int:
    return jobs.run_due(conn, tools, HANDLERS)


def check_payments(conn: db.Conn, tools: jobs.Tools) -> None:
    try:
        payments.sync(conn, tools)
    except BooksBusy as error:
        log.info("Payments not checked: %s", error)


def daily(conn: db.Conn, tools: jobs.Tools) -> None:
    """Called often, but each email has a key that only lets it through once."""
    hour = clock.local_now().hour
    if hour >= 6:
        _summary(conn, tools)
    if 9 <= hour < 18:
        _reminders(conn)
        _statements(conn)
        _certificates(conn)


def delivered(conn: db.Conn, order_id: int) -> None:
    """Tell the store its order arrived, once, even if the box is unticked and ticked again."""
    mode = rules.mode(conn, "delivered")
    if mode == rules.OFF:
        return
    order = orders.get(conn, SYSTEM, order_id)
    mailer.queue(
        conn,
        f"delivered:{order_id}",
        "delivered",
        letters.delivered(conn, order),
        held=mode == rules.ASK,
        company_id=order["company_id"],
    )


def _summary(conn: db.Conn, tools: jobs.Tools) -> None:
    owners = [
        row["email"]
        for row in db.rows(conn, "SELECT email FROM users WHERE role='owner' AND active")
    ]
    if rules.mode(conn, "summary") == rules.OFF or not owners:
        return
    today = clock.today()
    letter = letters.summary(conn, tools.config.base_url, reports.morning(conn), today)
    mailer.queue(conn, f"summary:{today}", "summary", letter, to=owners)


def _reminders(conn: db.Conn) -> None:
    first, second = rules.get(conn, "reminder1_days"), rules.get(conn, "reminder2_days")
    today = clock.today()
    for row in db.rows(
        conn,
        "SELECT id, due_on FROM invoices WHERE status = 'open' AND balance_cents > 0"
        " AND problem = '' AND due_on < ?",
        today.isoformat(),
    ):
        late = (today - date.fromisoformat(row["due_on"])).days
        if late >= first:
            _remind(conn, row["id"], second=False)
        if late >= second and _first_is_settled(conn, row["id"], second - first):
            _remind(conn, row["id"], second=True)


def _first_is_settled(conn: db.Conn, invoice_id: int, gap: int) -> bool:
    """Never send both at once: leave the usual gap after the first one went out."""
    if rules.mode(conn, "reminder1") == rules.OFF:
        return True
    sent = db.one(
        conn,
        "SELECT sent_at FROM emails WHERE key = ? AND state = 'sent'",
        f"reminder1:{invoice_id}",
    )
    if not sent:
        return False
    return (clock.today() - clock.to_local(sent["sent_at"]).date()).days >= gap


def _remind(conn: db.Conn, invoice_id: int, *, second: bool) -> None:
    step = "reminder2" if second else "reminder1"
    mode = rules.mode(conn, step)
    if mode == rules.OFF or db.one(
        conn, "SELECT 1 FROM emails WHERE key = ?", f"{step}:{invoice_id}"
    ):
        return
    invoice = invoices.get(conn, SYSTEM, invoice_id)
    mailer.queue(
        conn,
        f"{step}:{invoice_id}",
        step,
        letters.reminder(conn, invoice, second),
        held=mode == rules.ASK,
        company_id=invoice["company_id"],
        invoice_id=invoice_id,
    )


def _statements(conn: db.Conn) -> None:
    today, mode = clock.today(), rules.mode(conn, "statement")
    if mode == rules.OFF or today.day > 3:
        return
    for company in db.rows(conn, "SELECT * FROM companies WHERE active"):
        bills = db.rows(
            conn,
            "SELECT * FROM invoices WHERE company_id = ? AND status = 'open'"
            " AND balance_cents > 0 ORDER BY due_on",
            company["id"],
        )
        if bills:
            mailer.queue(
                conn,
                f"statement:{company['id']}:{today:%Y-%m}",
                "statement",
                letters.statement(conn, company, bills, today),
                held=mode == rules.ASK,
                company_id=company["id"],
            )


def _certificates(conn: db.Conn) -> None:
    today, mode = clock.today(), rules.mode(conn, "certificate")
    if mode == rules.OFF or today.month != 1:
        return
    for company in db.rows(
        conn,
        "SELECT * FROM companies WHERE active AND cert_year IS NOT NULL AND cert_year < ?",
        today.year,
    ):
        mailer.queue(
            conn,
            f"certificate:{company['id']}:{today.year}",
            "certificate",
            letters.certificate(conn, company, today.year),
            held=mode == rules.ASK,
            company_id=company["id"],
        )
