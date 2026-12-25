"""A pretend QuickBooks for the demo and the tests. It moves no money and calls nobody."""

from __future__ import annotations

import json
import threading
from datetime import date
from pathlib import Path
from typing import Any

from app.integrations.books import Bill, BookPayment, BookState, PaymentEntry, Posted


class PracticeBooks:
    name = "Practice books"

    def __init__(self, path: Path, base_url: str) -> None:
        self._path, self._base_url = path, base_url
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {"next": 1001, "invoices": {}}
        if path.exists():
            self._data = json.loads(path.read_text())

    def _save(self) -> None:
        self._path.write_text(json.dumps(self._data))

    def _next(self) -> int:
        self._data["next"] += 1
        return int(self._data["next"]) - 1

    def create_invoice(self, bill: Bill) -> Posted:
        with self._lock:
            for books_id, saved in self._data["invoices"].items():
                if saved["marker"] == bill.marker:
                    return self._posted(books_id, saved)
            number = self._next()
            saved = {
                "marker": bill.marker,
                "customer": bill.customer_id or f"C-{bill.customer_name}",
                "number": str(number),
                "total": bill.total_cents,
                "void": False,
                "payments": [],
            }
            self._data["invoices"][f"P{number}"] = saved
            self._save()
            return self._posted(f"P{number}", saved)

    def _posted(self, books_id: str, saved: dict[str, Any]) -> Posted:
        return Posted(
            books_id, saved["customer"], saved["number"], saved["total"], self.pay_link(books_id)
        )

    def pay_link(self, books_id: str) -> str:
        return f"{self._base_url}/practice/pay/{books_id}"

    def void_invoice(self, books_id: str, marker: str) -> None:
        with self._lock:
            self._data["invoices"][books_id]["void"] = True
            self._save()

    def record_payment(self, entry: PaymentEntry) -> str:
        with self._lock:
            payments = self._data["invoices"][entry.invoice_books_id]["payments"]
            for saved in payments:
                if saved["marker"] and saved["marker"] == entry.marker:
                    return str(saved["id"])
            return self.pay(
                entry.invoice_books_id,
                entry.cents,
                entry.method,
                entry.paid_on,
                marker=entry.marker,
                reference=entry.reference,
            )

    def pay(
        self,
        books_id: str,
        cents: int,
        method: str,
        paid_on: date,
        *,
        marker: str = "",
        reference: str = "",
    ) -> str:
        """What a store paying on the real QuickBooks page would do."""
        with self._lock:
            payment_id = f"PAY{self._next()}"
            self._data["invoices"][books_id]["payments"].append(
                {
                    "id": payment_id,
                    "cents": cents,
                    "method": method,
                    "marker": marker,
                    "reference": reference,
                    "paid_on": paid_on.isoformat(),
                }
            )
            self._save()
            return payment_id

    def reverse(self, books_id: str, payment_id: str) -> None:
        """A bank payment that bounced."""
        with self._lock:
            saved = self._data["invoices"][books_id]
            saved["payments"] = [p for p in saved["payments"] if p["id"] != payment_id]
            self._save()

    def states(self, books_ids: list[str]) -> list[BookState]:
        with self._lock:
            return [
                self._state(books_id, self._data["invoices"][books_id])
                for books_id in books_ids
                if books_id in self._data["invoices"]
            ]

    def _state(self, books_id: str, saved: dict[str, Any]) -> BookState:
        payments = [
            BookPayment(
                p["id"],
                p["cents"],
                date.fromisoformat(p["paid_on"]),
                p["method"],
                p["reference"],
                p["marker"],
            )
            for p in saved["payments"]
        ]
        total = 0 if saved["void"] else saved["total"]
        balance = 0 if saved["void"] else total - sum(p.cents for p in payments)
        return BookState(books_id, total, balance, saved["void"], payments)
