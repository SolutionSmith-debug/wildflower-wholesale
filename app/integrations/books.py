"""What the portal needs from an accounting system. QuickBooks and the stand-in both fit it."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Protocol


class BooksError(RuntimeError):
    """The books refused. Trying again without a change won't help."""


class BooksBusy(BooksError):
    """The books couldn't be reached, or asked us to wait. Safe to try again."""


class BooksOff(BooksBusy):
    """Nothing is connected yet. Work waits until it is."""


@dataclass(frozen=True)
class BillLine:
    code: str
    item_id: str | None
    description: str
    cases: int
    case_cents: int


@dataclass(frozen=True)
class Bill:
    marker: str
    customer_id: str | None
    customer_name: str
    emails: list[str]
    billing_address: str
    lines: list[BillLine]
    shipping_cents: int
    issued_on: date
    due_on: date
    po_number: str

    @property
    def total_cents(self) -> int:
        return sum(line.cases * line.case_cents for line in self.lines) + self.shipping_cents


@dataclass(frozen=True)
class Posted:
    books_id: str
    customer_id: str
    number: str
    total_cents: int
    pay_link: str


@dataclass(frozen=True)
class BookPayment:
    books_id: str
    cents: int
    paid_on: date
    method: str
    reference: str = ""
    marker: str = ""


@dataclass(frozen=True)
class BookState:
    books_id: str
    total_cents: int
    balance_cents: int
    void: bool = False
    payments: list[BookPayment] = field(default_factory=list)


@dataclass(frozen=True)
class PaymentEntry:
    marker: str
    customer_id: str
    invoice_books_id: str
    cents: int
    method: str
    reference: str
    paid_on: date


class Books(Protocol):
    name: str

    def create_invoice(self, bill: Bill) -> Posted:
        """Must be safe to repeat: the same marker always gives back the same invoice."""

    def pay_link(self, books_id: str) -> str: ...

    def void_invoice(self, books_id: str, marker: str) -> None: ...

    def record_payment(self, entry: PaymentEntry) -> str:
        """Must be safe to repeat, like create_invoice."""

    def states(self, books_ids: list[str]) -> list[BookState]: ...


class NoBooks:
    """Used until QuickBooks is connected. Orders still work, and invoices wait their turn."""

    name = "Not connected"

    def _off(self) -> BooksOff:
        return BooksOff("QuickBooks isn’t connected yet.")

    def create_invoice(self, bill: Bill) -> Posted:
        raise self._off()

    def pay_link(self, books_id: str) -> str:
        raise self._off()

    def void_invoice(self, books_id: str, marker: str) -> None:
        raise self._off()

    def record_payment(self, entry: PaymentEntry) -> str:
        raise self._off()

    def states(self, books_ids: list[str]) -> list[BookState]:
        raise self._off()
