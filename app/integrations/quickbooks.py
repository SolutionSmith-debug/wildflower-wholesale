"""QuickBooks Online: sign-in, invoices, pay links and payments.

Money is only read here or written against an approved invoice. Every create carries a
request ID made from our own record, so a repeat gives back the first result.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any
from urllib.parse import urlencode

import httpx

from app import money
from app.integrations.books import (
    Bill,
    BillLine,
    BookPayment,
    BooksBusy,
    BooksError,
    BooksOff,
    BookState,
    PaymentEntry,
    Posted,
)

AUTHORIZE = "https://appcenter.intuit.com/connect/oauth2"
TOKEN = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"  # noqa: S105 (an address)
HOSTS = {
    "sandbox": "https://sandbox-quickbooks.api.intuit.com",
    "production": "https://quickbooks.api.intuit.com",
}
MINOR_VERSION = "75"


@dataclass(frozen=True)
class Tokens:
    access: str
    refresh: str
    expires_in: int


@dataclass(frozen=True)
class Access:
    realm_id: str
    token: str


class SignIn:
    """Intuit's OAuth 2.0 steps."""

    def __init__(self, client_id: str, secret: str, redirect: str, http: httpx.Client) -> None:
        self._auth, self._redirect, self._http = (client_id, secret), redirect, http

    def url(self, state: str) -> str:
        query = {
            "client_id": self._auth[0],
            "response_type": "code",
            "redirect_uri": self._redirect,
            "scope": "com.intuit.quickbooks.accounting",
            "state": state,
        }
        return f"{AUTHORIZE}?{urlencode(query)}"

    def exchange(self, code: str) -> Tokens:
        return self._ask(
            {"grant_type": "authorization_code", "code": code, "redirect_uri": self._redirect}
        )

    def refresh(self, refresh_token: str) -> Tokens:
        return self._ask({"grant_type": "refresh_token", "refresh_token": refresh_token})

    def _ask(self, form: dict[str, str]) -> Tokens:
        try:
            reply = self._http.post(
                TOKEN, data=form, auth=self._auth, headers={"Accept": "application/json"}
            )
        except httpx.HTTPError as error:
            raise BooksBusy("QuickBooks couldn’t be reached.") from error
        if reply.status_code in {400, 401}:
            raise BooksOff("QuickBooks was disconnected. Connect it again.")
        if reply.status_code != 200:
            raise BooksBusy(f"QuickBooks sign-in had a problem ({reply.status_code}).")
        body = reply.json()
        return Tokens(body["access_token"], body["refresh_token"], int(body["expires_in"]))


def _quote(text: str) -> str:
    return text.replace("\\", "\\\\").replace("'", "\\'")


class QuickBooks:
    name = "QuickBooks"

    def __init__(
        self, env: str, access: Callable[[bool], Access], http: httpx.Client | None = None
    ) -> None:
        """`access(True)` must give a newly refreshed token."""
        self._host, self._access = HOSTS[env], access
        self._http = http or httpx.Client(timeout=30)
        self._items: dict[str, str] = {}
        self._lock = threading.Lock()

    # ---- plumbing

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        for fresh in (False, True):
            access = self._access(fresh)
            try:
                reply = self._http.request(
                    method,
                    f"{self._host}/v3/company/{access.realm_id}/{path}",
                    params={"minorversion": MINOR_VERSION, **(params or {})},
                    json=body,
                    headers={
                        "Authorization": f"Bearer {access.token}",
                        "Accept": "application/json",
                    },
                )
            except httpx.HTTPError as error:
                raise BooksBusy("QuickBooks couldn’t be reached.") from error
            if reply.status_code != 401:
                return self._read(reply)
        raise BooksOff("QuickBooks was disconnected. Connect it again.")

    @staticmethod
    def _read(reply: httpx.Response) -> dict[str, Any]:
        if reply.status_code == 429 or reply.status_code >= 500:
            raise BooksBusy(f"QuickBooks asked us to wait ({reply.status_code}).")
        try:
            body: dict[str, Any] = reply.json()
        except ValueError as error:
            raise BooksBusy("QuickBooks sent an answer we couldn’t read.") from error
        faults = body.get("Fault", {}).get("Error", [])
        if reply.status_code >= 400 or faults:
            first = faults[0] if faults else {}
            words = first.get("Detail") or first.get("Message") or f"error {reply.status_code}"
            raise BooksError(f"QuickBooks refused: {words}")
        return body

    def _find(self, kind: str, where: str) -> list[dict[str, Any]]:
        query = f"select * from {kind} where {where} maxresults 200"
        found = self._call("GET", "query", params={"query": query})["QueryResponse"]
        rows: list[dict[str, Any]] = found.get(kind, [])
        return rows

    def company_name(self) -> str:
        access = self._access(False)
        info = self._call("GET", f"companyinfo/{access.realm_id}")
        return str(info["CompanyInfo"]["CompanyName"])

    # ---- customers and items

    def _customer(self, bill: Bill) -> str:
        if bill.customer_id:
            return bill.customer_id
        found = self._find("Customer", f"DisplayName = '{_quote(bill.customer_name)}'")
        if found:
            return str(found[0]["Id"])
        body = {
            "DisplayName": bill.customer_name,
            "CompanyName": bill.customer_name,
            "PrimaryEmailAddr": {"Address": bill.emails[0]} if bill.emails else None,
        }
        made = self._call(
            "POST",
            "customer",
            params={"requestid": f"{bill.marker}-C"},
            body={key: value for key, value in body.items() if value},
        )
        return str(made["Customer"]["Id"])

    def _item(self, line: BillLine) -> str:
        """Match by the saved ID, then by product code. Never guess by name."""
        if line.item_id:
            return line.item_id
        with self._lock:
            if line.code not in self._items:
                found = self._find("Item", f"Sku = '{_quote(line.code)}'")
                if len(found) != 1:
                    raise BooksError(
                        f"QuickBooks needs exactly one product with the SKU {line.code}"
                        f" ({line.description}). It has {len(found)}."
                    )
                self._items[line.code] = str(found[0]["Id"])
            return self._items[line.code]

    # ---- invoices

    def _line(self, line: BillLine) -> dict[str, Any]:
        return {
            "DetailType": "SalesItemLineDetail",
            "Amount": money.plain(line.cases * line.case_cents),
            "Description": line.description,
            "SalesItemLineDetail": {
                "ItemRef": {"value": self._item(line)},
                "Qty": line.cases,
                "UnitPrice": money.plain(line.case_cents),
                "TaxCodeRef": {"value": "NON"},
            },
        }

    def create_invoice(self, bill: Bill) -> Posted:
        customer = self._customer(bill)
        lines = [self._line(line) for line in bill.lines]
        if bill.shipping_cents:
            lines.append(
                {
                    "DetailType": "SalesItemLineDetail",
                    "Amount": money.plain(bill.shipping_cents),
                    "SalesItemLineDetail": {"ItemRef": {"value": "SHIPPING_ITEM_ID"}},
                }
            )
        note = f"PO {bill.po_number}. " if bill.po_number else ""
        body: dict[str, Any] = {
            "CustomerRef": {"value": customer},
            "Line": lines,
            "TxnDate": bill.issued_on.isoformat(),
            "DueDate": bill.due_on.isoformat(),
            "PrivateNote": f"{note}{bill.marker}",
            "EmailStatus": "NotSet",
            "AllowOnlineCreditCardPayment": True,
            "AllowOnlineACHPayment": True,
        }
        if bill.emails:
            body["BillEmail"] = {"Address": bill.emails[0]}
        made = self._call("POST", "invoice", params={"requestid": bill.marker}, body=body)[
            "Invoice"
        ]
        books_id = str(made["Id"])
        return Posted(
            books_id,
            customer,
            str(made.get("DocNumber") or books_id),
            money.from_api(made["TotalAmt"]),
            self.pay_link(books_id),
        )

    def _invoice(self, books_id: str, **params: str) -> dict[str, Any]:
        found: dict[str, Any] = self._call("GET", f"invoice/{books_id}", params=params)["Invoice"]
        return found

    def pay_link(self, books_id: str) -> str:
        """Empty when QuickBooks gives none, such as when QuickBooks Payments is off."""
        link = str(self._invoice(books_id, include="invoiceLink").get("InvoiceLink") or "")
        return link if link.startswith("https://") else ""

    def void_invoice(self, books_id: str, marker: str) -> None:
        found = self._invoice(books_id)
        if "Voided" in str(found.get("PrivateNote", "")):
            return
        self._call(
            "POST",
            "invoice",
            params={"operation": "void", "requestid": marker},
            body={"Id": books_id, "SyncToken": found["SyncToken"]},
        )

    # ---- payments

    def record_payment(self, entry: PaymentEntry) -> str:
        body = {
            "CustomerRef": {"value": entry.customer_id},
            "TotalAmt": money.plain(entry.cents),
            "TxnDate": entry.paid_on.isoformat(),
            "PaymentRefNum": entry.reference[:21] or None,
            "PrivateNote": f"{entry.method}. {entry.marker}",
            "Line": [
                {
                    "Amount": money.plain(entry.cents),
                    "LinkedTxn": [{"TxnId": entry.invoice_books_id, "TxnType": "Invoice"}],
                }
            ],
        }
        made = self._call(
            "POST",
            "payment",
            params={"requestid": entry.marker},
            body={key: value for key, value in body.items() if value},
        )
        return str(made["Payment"]["Id"])

    def states(self, books_ids: list[str]) -> list[BookState]:
        if not books_ids:
            return []
        ids = ", ".join(f"'{_quote(books_id)}'" for books_id in books_ids)
        found = self._find("Invoice", f"Id in ({ids})")
        linked = {
            link["TxnId"]
            for invoice in found
            for link in invoice.get("LinkedTxn", [])
            if link["TxnType"] == "Payment"
        }
        payments = self._payments(sorted(linked))
        return [self._state(invoice, payments) for invoice in found]

    def _payments(self, ids: list[str]) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for start in range(0, len(ids), 50):
            chunk = ", ".join(f"'{_quote(item)}'" for item in ids[start : start + 50])
            found += self._find("Payment", f"Id in ({chunk})")
        return found

    @staticmethod
    def _state(invoice: dict[str, Any], payments: list[dict[str, Any]]) -> BookState:
        books_id, total = str(invoice["Id"]), money.from_api(invoice["TotalAmt"])
        applied = []
        for payment in payments:
            cents = sum(
                money.from_api(line["Amount"])
                for line in payment.get("Line", [])
                if any(
                    link["TxnType"] == "Invoice" and str(link["TxnId"]) == books_id
                    for link in line.get("LinkedTxn", [])
                )
            )
            if cents > 0:
                applied.append(_payment(payment, cents))
        void = total == 0 and "Voided" in str(invoice.get("PrivateNote", ""))
        return BookState(books_id, total, money.from_api(invoice["Balance"]), void, applied)


def _payment(payment: dict[str, Any], cents: int) -> BookPayment:
    note = str(payment.get("PrivateNote", ""))
    marker = next((word for word in note.split() if word.startswith("WF-PAY-")), "")
    method = note.split(". ")[0] if marker else ""
    if not method:
        card = payment.get("CreditCardPayment")
        method = "Card" if card else "Online payment"
    return BookPayment(
        str(payment["Id"]),
        cents,
        date.fromisoformat(payment["TxnDate"]),
        method,
        str(payment.get("PaymentRefNum", "")) if marker else "",
        marker,
    )
