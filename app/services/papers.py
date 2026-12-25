"""Invoice and receipt PDFs, drawn from the database each time so they never drift from it."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from fpdf import FPDF
from fpdf.enums import XPos, YPos

from app import clock, db, money
from app.actors import SYSTEM
from app.services import invoices, rules

FONTS = Path(__file__).parent.parent / "static" / "fonts"
PURPLE, INK, GRAY, LINE = (141, 49, 146), (30, 24, 34), (102, 95, 108), (222, 214, 228)
_logo: Path | None = None


def use_logo(path: Path) -> None:
    global _logo
    _logo = path if path.exists() else None


def _day(value: str) -> str:
    day = date.fromisoformat(value)
    return f"{day:%B} {day.day}, {day.year}"


class _Page(FPDF):
    def __init__(self, conn: db.Conn, title: str, issued: str) -> None:
        super().__init__(format="Letter", unit="pt")
        self.business = rules.everything(conn)
        self.set_creation_date(clock.to_local(issued))
        self.set_title(title)
        self.set_margins(54, 54, 54)
        self.set_auto_page_break(True, 72)
        self.add_font("Figtree", "", FONTS / "Figtree-Regular.ttf")
        self.add_font("Figtree", "B", FONTS / "Figtree-Bold.ttf")
        self.add_font("Bricolage", "", FONTS / "Bricolage-Bold.ttf")
        self.add_page()
        self._letterhead()

    def _letterhead(self) -> None:
        if _logo:
            self.image(_logo, x=54, y=44, h=64)
        else:
            self.set_xy(54, 54)
            self.words(self.business["business_name"], size=20, family="Bricolage", color=PURPLE)
        self.set_xy(54, 50)
        details = ("business_name", "business_address", "phone", "website")
        for text in (self.business[key] for key in details):
            for part in filter(None, text.splitlines()):
                self.words(part, size=9.5, color=GRAY, align="R")
        self.set_y(max(self.get_y(), 122))

    def words(
        self,
        text: str,
        *,
        size: float = 10.5,
        family: str = "Figtree",
        style: str = "",
        color: tuple[int, int, int] = INK,
        align: str = "L",
        width: float = 0,
        stay: bool = False,
    ) -> None:
        self.set_font(family, style, size)
        self.set_text_color(*color)
        self.cell(
            width,
            size * 1.4,
            text,
            align=align,
            new_x=XPos.RIGHT if stay else XPos.LMARGIN,
            new_y=YPos.TOP if stay else YPos.NEXT,
        )

    def pair(self, label: str, value: str, *, bold: bool = False) -> None:
        self.words(label, color=GRAY, width=110, stay=True)
        self.words(value, style="B" if bold else "")

    def rule(self) -> None:
        self.set_draw_color(*LINE)
        self.line(54, self.get_y() + 4, self.w - 54, self.get_y() + 4)
        self.ln(9)

    def table_row(self, cells: tuple[str, str, str, str], *, head: bool = False) -> None:
        widths, color = (270, 70, 80, 84), GRAY if head else INK
        for index, (text, width) in enumerate(zip(cells, widths, strict=True)):
            self.words(
                text,
                width=width,
                align="L" if index == 0 else "R",
                color=color,
                size=9.5 if head else 10.5,
                stay=index < 3,
            )
        self.rule()

    def totals(self, label: str, value: str, *, strong: bool = False) -> None:
        self.words(
            label,
            width=420,
            align="R",
            stay=True,
            color=INK if strong else GRAY,
            style="B" if strong else "",
        )
        self.words(value, width=84, align="R", style="B" if strong else "")


def invoice_pdf(conn: db.Conn, invoice_id: int) -> bytes:
    bill = invoices.get(conn, SYSTEM, invoice_id)
    page = _Page(conn, f"Invoice {bill['number']}", bill["created_at"])
    page.words(f"Invoice {bill['number']}", size=24, family="Bricolage", color=PURPLE)
    page.ln(6)
    page.pair("Bill to", bill["company"], bold=True)
    for part in filter(None, bill["billing_address"].splitlines()):
        page.pair("", part)
    page.pair("Deliver to", f"{bill['location']}, {_day(bill['deliver_on'])}")
    page.pair("Invoice date", _day(bill["issued_on"]))
    page.pair("Due", _day(bill["due_on"]), bold=True)
    if bill["po_number"]:
        page.pair("PO number", bill["po_number"])
    page.ln(14)
    page.table_row(("Item", "Cases", "Per case", "Amount"), head=True)
    for line in invoices.lines(conn, bill["order_id"]):
        page.table_row(
            (
                f"{line['flavor']}, {line['size']}",
                str(line["cases"]),
                money.show(line["case_cents"]),
                money.show(line["cents"]),
            )
        )
    _invoice_totals(page, bill)
    return bytes(page.output())


def _invoice_totals(page: _Page, bill: db.Row) -> None:
    if bill["shipping_cents"]:
        page.totals("Shipping", money.show(bill["shipping_cents"]))
    page.totals("Total", money.show(bill["total_cents"]), strong=True)
    if bill["status"] == "void":
        page.totals("This invoice was voided", "$0.00", strong=True)
        return
    if bill["balance_cents"] != bill["total_cents"]:
        page.totals("Paid so far", money.show(bill["total_cents"] - bill["balance_cents"]))
        page.totals("Still owed", money.show(bill["balance_cents"]), strong=True)
    if bill["pay_link"] and bill["balance_cents"] > 0:
        page.ln(18)
        page.set_font("Figtree", "B", 11)
        page.set_fill_color(*PURPLE)
        page.set_text_color(255, 255, 255)
        label = f"Pay {money.show(bill['balance_cents'])} online"
        page.cell(180, 32, label, align="C", fill=True, link=bill["pay_link"])


def receipt_pdf(conn: db.Conn, payment_id: int) -> bytes:
    payment = db.one(conn, "SELECT * FROM payments WHERE id = ?", payment_id)
    assert payment is not None
    bill = invoices.get(conn, SYSTEM, payment["invoice_id"])
    page = _Page(conn, f"Receipt for invoice {bill['number']}", payment["created_at"])
    page.words("Receipt", size=24, family="Bricolage", color=PURPLE)
    page.ln(6)
    page.pair("Received from", bill["company"], bold=True)
    page.pair("Date", _day(payment["paid_on"]))
    page.pair("For", f"Invoice {bill['number']}")
    page.pair("Paid by", " ".join(filter(None, (payment["method"], payment["reference"]))))
    page.ln(10)
    page.rule()
    page.totals("Paid", money.show(payment["cents"]), strong=True)
    page.totals("Still owed on this invoice", money.show(payment["balance_after"]))
    page.ln(16)
    page.words("Thank you!", size=14, family="Bricolage", color=PURPLE)
    return bytes(page.output())


def for_email(conn: db.Conn, email: db.Row) -> list[tuple[str, bytes]]:
    if email["kind"] == "receipt":
        bill = invoices.get(conn, SYSTEM, email["invoice_id"])
        return [(f"Receipt {bill['number']}.pdf", receipt_pdf(conn, email["payment_id"]))]
    if email["kind"] == "invoice" or email["kind"].startswith("reminder"):
        bill = invoices.get(conn, SYSTEM, email["invoice_id"])
        return [(f"Invoice {bill['number']}.pdf", invoice_pdf(conn, bill["id"]))]
    return []
