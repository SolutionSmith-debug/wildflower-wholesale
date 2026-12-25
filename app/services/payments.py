"""Payments. The books decide what's been paid; the portal only repeats what they say."""

from __future__ import annotations

import secrets
from datetime import date, timedelta

from app import audit, clock, db, money
from app.actors import SYSTEM, Actor, Problem, require
from app.integrations.books import BookPayment, BookState, PaymentEntry
from app.services import invoices, jobs, letters, mailer, rules

METHODS = ("Check", "Cash", "Bank transfer")
WATCH_PAID = timedelta(days=90)  # long enough to notice a returned bank payment


def record(
    conn: db.Conn,
    actor: Actor,
    invoice_id: int,
    cents: int,
    method: str,
    reference: str,
    paid_on: date,
    entry_key: str,
) -> None:
    """Enter a check or cash. It counts once the books have it."""
    require(actor, "record_payment")
    if method not in METHODS or paid_on > clock.today() or len(entry_key) < 16:
        raise Problem("Check the payment type and date.")
    with db.tx(conn):
        if db.one(conn, "SELECT 1 FROM payments WHERE entry_key = ?", f"WF-PAY-{entry_key}"):
            return
        invoice = invoices.get(conn, actor, invoice_id)
        if invoice["status"] != "open" or not invoice["books_id"]:
            raise Problem("This invoice isn’t open for payment.")
        waiting = db.value(
            conn,
            "SELECT SUM(cents) FROM payments WHERE invoice_id = ? AND books_id IS NULL"
            " AND removed_at IS NULL",
            invoice_id,
        )
        if not 0 < cents <= invoice["balance_cents"] - waiting:
            owed = money.show(invoice["balance_cents"] - waiting)
            raise Problem(f"The amount has to be between $0.01 and {owed}.")
        payment_id = db.insert(
            conn,
            "payments",
            invoice_id=invoice_id,
            cents=cents,
            method=method,
            reference=reference.strip()[:40],
            paid_on=paid_on.isoformat(),
            entry_key=f"WF-PAY-{entry_key}",
            recorded_by=actor.name,
            balance_after=invoice["balance_cents"] - waiting - cents,
            created_at=clock.stamp(),
        )
        jobs.add(conn, "post_payment", payment_id)
        audit.write(
            conn,
            actor,
            "recorded",
            "payment",
            payment_id,
            f"{method} for {money.show(cents)} from {invoice['company']}",
            company_id=invoice["company_id"],
            invoice_id=invoice_id,
        )


def new_entry_key() -> str:
    return secrets.token_hex(12)


def post(conn: db.Conn, tools: jobs.Tools, payment_id: int) -> None:
    """Job: put a hand-entered payment in the books, then read the invoice back."""
    payment = db.one(conn, "SELECT * FROM payments WHERE id = ?", payment_id)
    assert payment is not None
    invoice = invoices.get(conn, SYSTEM, payment["invoice_id"])
    if not payment["books_id"]:
        tools.books.record_payment(
            PaymentEntry(
                marker=payment["entry_key"],
                customer_id=invoice["qbo_customer_id"],
                invoice_books_id=invoice["books_id"],
                cents=payment["cents"],
                method=payment["method"],
                reference=payment["reference"],
                paid_on=date.fromisoformat(payment["paid_on"]),
            )
        )
    refresh(conn, tools, [invoice["books_id"]])


def sync(conn: db.Conn, tools: jobs.Tools) -> None:
    """Ask the books about every invoice that could still change."""
    since = clock.stamp(-WATCH_PAID)
    ids = [
        row["books_id"]
        for row in db.rows(
            conn,
            "SELECT books_id FROM invoices WHERE books_id IS NOT NULL"
            " AND (status = 'open' OR (status = 'paid' AND paid_at >= ?))",
            since,
        )
    ]
    for start in range(0, len(ids), 30):
        refresh(conn, tools, ids[start : start + 30])


def refresh(conn: db.Conn, tools: jobs.Tools, books_ids: list[str]) -> None:
    for state in tools.books.states(books_ids):
        apply(conn, state)


def apply(conn: db.Conn, state: BookState) -> None:
    """Make our copy match the books, and send a receipt for each payment that's new."""
    with db.tx(conn):
        row = db.one(conn, "SELECT id FROM invoices WHERE books_id = ?", state.books_id)
        if not row:
            return
        invoice = invoices.get(conn, SYSTEM, row["id"])
        if invoice["status"] == "void":
            return
        if state.void:
            _voided_in_books(conn, invoice)
            return
        _remove_missing(conn, invoice, state)
        fresh = _save_new(conn, invoice, state)
        paid = state.balance_cents <= 0
        db.update(
            conn,
            "invoices",
            invoice["id"],
            total_cents=state.total_cents or invoice["total_cents"],
            balance_cents=state.balance_cents,
            status="paid" if paid else "open",
            paid_at=(invoice["paid_at"] or clock.stamp()) if paid else None,
        )
        if paid:
            mailer.drop_reminders(conn, invoice["id"])
        for payment_id in fresh:
            _receipt(conn, payment_id)


def _voided_in_books(conn: db.Conn, invoice: db.Row) -> None:
    db.update(conn, "invoices", invoice["id"], status="void", balance_cents=0)
    mailer.drop_for_invoice(conn, invoice["id"])
    audit.write(
        conn,
        SYSTEM,
        "voided",
        "invoice",
        invoice["id"],
        f"Invoice {invoice['number']} was voided in the books",
        company_id=invoice["company_id"],
    )


def _remove_missing(conn: db.Conn, invoice: db.Row, state: BookState) -> None:
    """A bounced bank payment disappears from the books, so it stops counting here too."""
    known = {payment.books_id for payment in state.payments}
    for row in db.rows(
        conn,
        "SELECT * FROM payments WHERE invoice_id = ? AND books_id IS NOT NULL"
        " AND removed_at IS NULL",
        invoice["id"],
    ):
        if row["books_id"] in known:
            continue
        db.update(conn, "payments", row["id"], removed_at=clock.stamp())
        db.update(
            conn,
            "invoices",
            invoice["id"],
            problem=f"A {money.show(row['cents'])} payment was taken back out of the books.",
        )
        audit.write(
            conn,
            SYSTEM,
            "reversed",
            "payment",
            row["id"],
            f"{money.show(row['cents'])} payment from {invoice['company']} was reversed",
            company_id=invoice["company_id"],
        )


def _save_new(conn: db.Conn, invoice: db.Row, state: BookState) -> list[int]:
    """Save payments we haven't seen. Hand-entered ones are matched by their marker."""
    fresh: list[tuple[int, BookPayment]] = []
    for payment in sorted(state.payments, key=lambda item: (item.paid_on, item.books_id)):
        if db.one(
            conn,
            "SELECT 1 FROM payments WHERE invoice_id = ? AND books_id = ?",
            invoice["id"],
            payment.books_id,
        ):
            continue
        ours = payment.marker and db.one(
            conn,
            "SELECT id FROM payments WHERE invoice_id = ? AND entry_key = ?",
            invoice["id"],
            payment.marker,
        )
        if ours:
            payment_id = int(ours["id"])
            db.update(conn, "payments", payment_id, books_id=payment.books_id)
        else:
            payment_id = db.insert(
                conn,
                "payments",
                invoice_id=invoice["id"],
                cents=payment.cents,
                method=payment.method,
                reference=payment.reference,
                books_id=payment.books_id,
                paid_on=payment.paid_on.isoformat(),
                recorded_by="QuickBooks",
                balance_after=0,
                created_at=clock.stamp(),
            )
        fresh.append((payment_id, payment))
    balance = state.balance_cents
    for payment_id, payment in reversed(fresh):
        db.update(conn, "payments", payment_id, balance_after=balance)
        balance += payment.cents
        audit.write(
            conn,
            SYSTEM,
            "paid",
            "payment",
            payment_id,
            f"{invoice['company']} paid {money.show(payment.cents)}",
            company_id=invoice["company_id"],
            invoice_id=invoice["id"],
            books_id=payment.books_id,
        )
    return [payment_id for payment_id, _ in fresh]


def _receipt(conn: db.Conn, payment_id: int) -> None:
    mode = rules.mode(conn, "receipt")
    if mode == rules.OFF:
        return
    payment = db.one(conn, "SELECT * FROM payments WHERE id = ?", payment_id)
    assert payment is not None
    invoice = invoices.get(conn, SYSTEM, payment["invoice_id"])
    mailer.queue(
        conn,
        f"receipt:{payment_id}",
        "receipt",
        letters.receipt(conn, invoice, payment),
        held=mode == rules.ASK,
        company_id=invoice["company_id"],
        invoice_id=invoice["id"],
        payment_id=payment_id,
    )


def for_invoice(conn: db.Conn, invoice_id: int) -> list[db.Row]:
    return db.rows(
        conn,
        "SELECT * FROM payments WHERE invoice_id = ? AND removed_at IS NULL ORDER BY paid_on, id",
        invoice_id,
    )
