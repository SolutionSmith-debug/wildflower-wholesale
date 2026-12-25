"""The wording of every email the portal sends."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from app import db, money
from app.services import rules

_env = Environment(
    loader=FileSystemLoader(Path(__file__).parent.parent / "templates" / "email"),
    autoescape=True,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)


@dataclass(frozen=True)
class Letter:
    subject: str
    html: str
    text: str


def long_day(value: str | date) -> str:
    day = date.fromisoformat(value) if isinstance(value, str) else value
    return f"{day:%A, %B} {day.day}"


def _letter(conn: db.Conn, subject: str, heading: str, **parts: Any) -> Letter:
    """One layout for everything: heading, words, rows, an optional button, closing words."""
    values: dict[str, Any] = {
        "amount": "",
        "words": [],
        "rows": [],
        "button": None,
        "closing": [],
        "business": rules.everything(conn),
        "heading": heading,
        "subject": subject,
        **parts,
    }
    return Letter(
        subject,
        _env.get_template("letter.html").render(values),
        "\n".join(_text(values)).strip() + "\n",
    )


def _text(values: dict[str, Any]) -> list[str]:
    out = [values["heading"], ""]
    if values["amount"]:
        out += [values["amount"], ""]
    out += [line for word in values["words"] for line in (word, "")]
    out += [f"{label}: {value}" for label, value in values["rows"]]
    if values["button"]:
        out += ["", f"{values['button'][0]}: {values['button'][1]}"]
    out += [line for word in values["closing"] for line in ("", word)]
    business = values["business"]
    return [*out, "", business["business_name"], business["phone"]]


def _due(invoice: db.Row) -> str:
    return f"Due {long_day(invoice['due_on'])}"


def _pay_button(invoice: db.Row, cents: int) -> tuple[str, str] | None:
    return (f"Pay {money.show(cents)}", invoice["pay_link"]) if invoice["pay_link"] else None


def invoice(conn: db.Conn, bill: db.Row, lines: list[db.Row]) -> Letter:
    business = rules.get(conn, "business_name")
    rows = [
        (f"{line['cases']} × {line['flavor']}, {line['size']}", money.show(line["cents"]))
        for line in lines
    ]
    if bill["shipping_cents"]:
        rows.append(("Shipping", money.show(bill["shipping_cents"])))
    button = _pay_button(bill, bill["balance_cents"])
    pay = "Pay by bank or card on QuickBooks’ secure page." if button else "Please pay by check."
    return _letter(
        conn,
        f"Invoice {bill['number']} from {business}",
        f"Invoice {bill['number']} for {bill['company']}",
        amount=money.show(bill["total_cents"]),
        words=[_due(bill)],
        button=button,
        rows=rows,
        closing=[pay, f"Delivery: {long_day(bill['deliver_on'])}."],
    )


def receipt(conn: db.Conn, bill: db.Row, payment: db.Row) -> Letter:
    rows = [
        ("Invoice", bill["number"]),
        ("Paid by", payment["method"]),
        ("Paid", money.show(payment["cents"])),
        ("Still owed", money.show(payment["balance_after"])),
    ]
    return _letter(
        conn,
        f"Receipt for your {money.show(payment['cents'])} payment",
        f"Thank you, {bill['company']}!",
        words=[f"We received your payment on {long_day(payment['paid_on'])}."],
        rows=rows,
    )


def reminder(conn: db.Conn, bill: db.Row, second: bool) -> Letter:
    owed = money.show(bill["balance_cents"])
    words = (
        ["This invoice is still open. If something is holding it up, just reply and tell us."]
        if second
        else ["This one may have slipped by. If you’ve already paid, thank you, and ignore this."]
    )
    return _letter(
        conn,
        f"{'Second reminder' if second else 'Reminder'}: invoice {bill['number']}",
        f"Invoice {bill['number']} for {bill['company']}",
        amount=owed,
        words=[_due(bill), *words],
        button=_pay_button(bill, bill["balance_cents"]),
    )


def statement(conn: db.Conn, company: db.Row, bills: list[db.Row], today: date) -> Letter:
    rows = [
        (
            f"Invoice {bill['number']}, due {long_day(bill['due_on'])}",
            money.show(bill["balance_cents"]),
        )
        for bill in bills
    ]
    return _letter(
        conn,
        f"Your {today:%B} statement",
        f"Statement for {company['name']}",
        amount=money.show(sum(bill["balance_cents"] for bill in bills)),
        words=["This is what’s open on your account today."],
        rows=rows,
    )


def certificate(conn: db.Conn, company: db.Row, year: int) -> Letter:
    return _letter(
        conn,
        f"Your {year} resale certificate",
        f"Hello, {company['name']}",
        words=[
            f"The resale certificate we have for you is from {company['cert_year']}.",
            f"Please reply with your {year} certificate when you have it.",
        ],
    )


def delivered(conn: db.Conn, order: db.Row) -> Letter:
    return _letter(
        conn,
        "Your granola has arrived",
        f"Delivered to {order['location']}",
        words=[f"{order['company']}’s order for {long_day(order['deliver_on'])} is there now."],
    )


def sign_in(conn: db.Conn, name: str, link: str) -> Letter:
    business = rules.get(conn, "business_name")
    return _letter(
        conn,
        f"Your {business} sign-in link",
        f"Hello, {name}",
        words=["Tap the button to sign in. The link works once, for 15 minutes."],
        button=("Sign in", link),
        closing=["If you didn’t ask for this, you can ignore it."],
    )


def summary(conn: db.Conn, base_url: str, rows: list[tuple[str, str]], today: date) -> Letter:
    return _letter(
        conn,
        f"Wholesale for {long_day(today)}",
        f"Good morning. It’s {long_day(today)}.",
        rows=rows,
        button=("Open the portal", f"{base_url}/office"),
    )


def batch(conn: db.Conn, base_url: str, row: db.Row) -> Letter:
    words = [f"You can order it now. The first delivery is {long_day(row['ready_on'])}."]
    if row["order_by"]:
        words.append(f"Order by {long_day(row['order_by'])}.")
    if row["note"]:
        words.append(row["note"])
    return _letter(
        conn,
        f"{row['flavor']} is back",
        f"{row['flavor']}: {row['label']}",
        words=words,
        button=("Order now", f"{base_url}/store"),
    )


def note(conn: db.Conn, subject: str, company: str, body: str) -> Letter:
    words = [part.strip() for part in body.split("\n") if part.strip()]
    return _letter(conn, subject, f"Hello, {company}", words=words)
