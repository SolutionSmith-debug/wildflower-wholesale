"""The outbox. An email is saved with a unique key first, so it can never go out twice."""

from __future__ import annotations

import json

from app import audit, clock, db
from app.actors import Actor, NotFound, Problem, require
from app.integrations.mail import Attachment, MailBusy, MailError, MailUnsure, Message
from app.services import jobs, papers, rules, stores
from app.services.letters import Letter


def queue(
    conn: db.Conn,
    key: str,
    kind: str,
    letter: Letter,
    *,
    held: bool = False,
    to: list[str] | None = None,
    company_id: int | None = None,
    invoice_id: int | None = None,
    payment_id: int | None = None,
    written_by: str = "portal",
) -> int | None:
    """Save an email once per key. Gives back its id, or None if it already exists."""
    recipients = to if to is not None else stores.invoice_emails(conn, company_id or 0)
    with db.tx(conn):
        if db.one(conn, "SELECT 1 FROM emails WHERE key = ?", key):
            return None
        state = "failed" if not recipients else "held" if held else "queued"
        email_id = db.insert(
            conn,
            "emails",
            key=key,
            kind=kind,
            company_id=company_id,
            invoice_id=invoice_id,
            payment_id=payment_id,
            recipients=json.dumps(recipients),
            subject=letter.subject,
            html=letter.html,
            text=letter.text,
            state=state,
            written_by=written_by,
            error="" if recipients else "Nobody at this store is set to get invoices.",
            created_at=clock.stamp(),
        )
        if state == "queued":
            jobs.add(conn, "send_email", email_id)
        return email_id


def get(conn: db.Conn, actor: Actor, email_id: int) -> db.Row:
    require(actor, "manage")
    row = db.one(
        conn,
        "SELECT e.*, c.name company FROM emails e LEFT JOIN companies c"
        " ON c.id = e.company_id WHERE e.id = ?",
        email_id,
    )
    if not row:
        raise NotFound
    return row


def release(conn: db.Conn, actor: Actor, email_id: int) -> None:
    """The owner's OK on a held email, or a resend of a failed one."""
    require(actor, "send")
    with db.tx(conn):
        email = get(conn, actor, email_id)
        if email["state"] not in {"held", "failed"}:
            raise Problem("This email was already handled.")
        recipients = json.loads(email["recipients"])
        if not recipients and email["company_id"]:
            recipients = stores.invoice_emails(conn, email["company_id"])
        if not recipients:
            raise Problem("Add someone at this store who gets invoices, then send it.")
        db.update(
            conn, "emails", email_id, state="queued", error="", recipients=json.dumps(recipients)
        )
        jobs.add(conn, "send_email", email_id)
        audit.write(
            conn,
            actor,
            "released",
            "email",
            email_id,
            f"Sent: {email['subject']}",
            company_id=email["company_id"],
        )


def drop(conn: db.Conn, actor: Actor, email_id: int) -> None:
    require(actor, "manage")
    with db.tx(conn):
        email = get(conn, actor, email_id)
        if email["state"] not in {"held", "failed"}:
            raise Problem("This email was already handled.")
        db.update(conn, "emails", email_id, state="dropped")
        audit.write(
            conn,
            actor,
            "dropped",
            "email",
            email_id,
            f"Not sent: {email['subject']}",
            company_id=email["company_id"],
        )


def drop_for_invoice(conn: db.Conn, invoice_id: int) -> None:
    conn.execute(
        "UPDATE emails SET state = 'dropped' WHERE invoice_id = ?"
        " AND kind != 'receipt' AND state IN ('held','queued','failed')",
        (invoice_id,),
    )


def drop_reminders(conn: db.Conn, invoice_id: int) -> None:
    conn.execute(
        "UPDATE emails SET state = 'dropped' WHERE invoice_id = ? AND kind LIKE 'reminder%'"
        " AND state IN ('held','queued','failed')",
        (invoice_id,),
    )


def send(conn: db.Conn, tools: jobs.Tools, email_id: int) -> None:
    """Job: hand one email to the mail service."""
    email = db.one(conn, "SELECT * FROM emails WHERE id = ?", email_id)
    assert email is not None
    if email["kind"].startswith("reminder") and email["state"] == "queued":
        from app.services import payments

        invoice = db.one(conn, "SELECT books_id FROM invoices WHERE id = ?", email["invoice_id"])
        assert invoice is not None
        payments.refresh(conn, tools, [invoice["books_id"]])
    if not _start(conn, email_id):
        return
    email = db.one(conn, "SELECT * FROM emails WHERE id = ?", email_id)
    assert email is not None
    try:
        tools.mail.send(_message(conn, email))
    except MailBusy:
        db.update(conn, "emails", email_id, state="queued")
        raise
    except MailUnsure as error:
        note = f"{error} It may have gone out, so check Sent mail before sending again."
        db.update(conn, "emails", email_id, state="failed", error=note)
    except MailError as error:
        db.update(conn, "emails", email_id, state="failed", error=str(error))
    else:
        db.update(conn, "emails", email_id, state="sent", sent_at=clock.stamp())
        if email["kind"] == "sign_in":  # the body holds a working link, so don't keep it
            db.update(conn, "emails", email_id, html="", text="")


def _start(conn: db.Conn, email_id: int) -> bool:
    """Mark it as going out. If a crash left it half-sent, ask a person instead of guessing."""
    with db.tx(conn):
        row = db.one(conn, "SELECT state FROM emails WHERE id = ?", email_id)
        if row and row["state"] == "sending":
            note = "The portal stopped while sending this. Check Sent mail before sending again."
            db.update(conn, "emails", email_id, state="failed", error=note)
        if not row or row["state"] != "queued":
            return False
        db.update(conn, "emails", email_id, state="sending")
        return True


def _message(conn: db.Conn, email: db.Row) -> Message:
    settings = rules.everything(conn)
    attachments = [Attachment(name, content) for name, content in papers.for_email(conn, email)]
    return Message(
        sender=settings["mail_from"],
        sender_name=settings["business_name"],
        to=json.loads(email["recipients"]),
        subject=email["subject"],
        html=email["html"],
        text=email["text"],
        attachments=attachments,
    )
