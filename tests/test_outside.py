"""QuickBooks, Microsoft 365 and notices, against fake servers that check what we send."""

import base64
import hashlib
import hmac
import json
from dataclasses import replace
from datetime import date

import httpx
import pytest

from app import clock, db, main
from app.integrations.books import Bill, BillLine, BooksBusy, BooksError, BooksOff, PaymentEntry
from app.integrations.mail import Attachment, GraphMail, MailBusy, MailError, MailUnsure, Message
from app.integrations.quickbooks import Access, QuickBooks
from app.services.connection import Connection, notice_ids, signature_ok

BILL = Bill(
    "WF-INV-7", None, "O'Hara's", ["a@shop.example"], "", [BillLine("MAPLE-SMALL", None, "Maple", 2, 4150)],
    1250, date(2027, 3, 1), date(2027, 3, 15), "PO9",
)  # fmt: skip


class Intuit:
    """Just enough of QuickBooks Online, including request IDs that repeat the first answer."""

    def __init__(self):
        self.calls, self.made, self.payments = [], {}, []
        self.fail = []
        self.link = "https://connect.intuit.com/pay/abc"
        self.note = ""

    def __call__(self, request):
        self.calls.append(request)
        if self.fail:
            return self.fail.pop(0)
        path, params = request.url.path.split("/v3/company/99/")[-1], request.url.params
        if path == "query":
            return self._query(params["query"])
        if request.method == "GET":
            invoice = dict(next(iter(self.made.values())))
            if params.get("include") == "invoiceLink" and self.link:
                invoice["InvoiceLink"] = self.link
            return httpx.Response(200, json={"Invoice": invoice})
        body, key = json.loads(request.content), params["requestid"]
        if path == "customer":
            return httpx.Response(200, json={"Customer": {"Id": "55"}})
        if path == "payment":
            return httpx.Response(200, json={"Payment": {"Id": "P1"}})
        if params.get("operation") == "void":
            self.note = "Voided"
            return httpx.Response(200, json={"Invoice": {}})
        total = sum(float(line["Amount"]) for line in body["Line"])
        self.made.setdefault(key, {"Id": "400", "DocNumber": "1055", "TotalAmt": total,
                                   "Balance": total, "SyncToken": "3", "sent": body})  # fmt: skip
        return httpx.Response(200, json={"Invoice": self.made[key]})

    def _query(self, query):
        self.last_query = query
        rows = {}
        if "from Item" in query:
            rows = {"Item": [{"Id": "12"}]}
        elif "from Invoice" in query:
            linked = [{"TxnId": p["Id"], "TxnType": "Payment"} for p in self.payments]
            rows = {
                "Invoice": [
                    {**i, "LinkedTxn": linked, "PrivateNote": self.note} for i in self.made.values()
                ]
            }
        elif "from Payment" in query:
            rows = {"Payment": self.payments}
        return httpx.Response(200, json={"QueryResponse": rows})


@pytest.fixture
def intuit():
    return Intuit()


@pytest.fixture
def quickbooks(intuit):
    http = httpx.Client(transport=httpx.MockTransport(intuit))
    return QuickBooks("sandbox", lambda fresh: Access("99", "new" if fresh else "old"), http)


def test_creating_an_invoice(intuit, quickbooks):
    posted = quickbooks.create_invoice(BILL)
    assert (posted.books_id, posted.number, posted.total_cents) == ("400", "1055", 9550)
    assert posted.pay_link == intuit.link
    sent = intuit.made["WF-INV-7"]["sent"]
    line = sent["Line"][0]["SalesItemLineDetail"]
    assert (line["ItemRef"]["value"], line["Qty"], line["UnitPrice"]) == ("12", 2, "41.50")
    assert sent["DueDate"] == "2027-03-15" and sent["AllowOnlineACHPayment"]
    assert sent["EmailStatus"] == "NotSet"  # the portal sends it, so QuickBooks mustn't
    assert all(call.url.host == "sandbox-quickbooks.api.intuit.com" for call in intuit.calls)


def test_names_with_quotes_are_escaped(intuit, quickbooks):
    quickbooks._customer(BILL)
    query = next(c.url.params["query"] for c in intuit.calls if "query" in c.url.params)
    assert "O\\'Hara\\'s" in query


def test_a_product_must_match_exactly_one_code(intuit, quickbooks):
    intuit._query = lambda query: httpx.Response(200, json={"QueryResponse": {}})
    with pytest.raises(BooksError, match="MAPLE-SMALL"):
        quickbooks.create_invoice(replace(BILL, customer_id="55"))
    assert not intuit.made


def test_an_expired_token_is_refreshed_once(intuit, quickbooks):
    quickbooks.create_invoice(BILL)
    intuit.calls.clear()
    intuit.fail = [httpx.Response(401)]
    assert quickbooks.pay_link("400")
    assert [c.headers["authorization"] for c in intuit.calls] == ["Bearer old", "Bearer new"]
    intuit.fail = [httpx.Response(401), httpx.Response(401)]
    with pytest.raises(BooksOff):
        quickbooks.pay_link("400")


@pytest.mark.parametrize(("reply", "error"), [
    (httpx.Response(429), BooksBusy), (httpx.Response(503), BooksBusy),
    (httpx.Response(200, text="<html>"), BooksBusy),
    (httpx.Response(400, json={"Fault": {"Error": [{"Detail": "Bad date"}]}}), BooksError),
])  # fmt: skip
def test_quickbooks_problems(intuit, quickbooks, reply, error):
    intuit.fail = [reply]
    with pytest.raises(error) as caught:
        quickbooks.pay_link("400")
    assert type(caught.value) is error


def test_odd_pay_links_are_dropped(intuit, quickbooks):
    quickbooks.create_invoice(BILL)
    for link in ("", "javascript:alert(1)", "http://pay.example"):
        intuit.link = link
        assert quickbooks.pay_link("400") == ""


def test_reading_payments(intuit, quickbooks):
    quickbooks.create_invoice(BILL)
    link = [{"TxnId": "400", "TxnType": "Invoice"}]
    other = [{"TxnId": "401", "TxnType": "Invoice"}]
    intuit.payments = [
        {"Id": "P1", "TxnDate": "2027-03-02", "CreditCardPayment": {"x": 1},
         "Line": [{"Amount": 20.5, "LinkedTxn": link}, {"Amount": 99, "LinkedTxn": other}]},
        {"Id": "P2", "TxnDate": "2027-03-03", "PaymentRefNum": "1234",
         "PrivateNote": "Check. WF-PAY-abc", "Line": [{"Amount": 5, "LinkedTxn": link}]},
    ]  # fmt: skip
    [state] = quickbooks.states(["400"])
    assert [(p.cents, p.method, p.reference, p.marker) for p in state.payments] == [
        (2050, "Card", "", ""), (500, "Check", "1234", "WF-PAY-abc")]  # fmt: skip


def test_recording_and_voiding(intuit, quickbooks):
    quickbooks.create_invoice(BILL)
    entry = PaymentEntry("WF-PAY-abc", "55", "400", 500, "Check", "1234", date(2027, 3, 2))
    assert quickbooks.record_payment(entry) == "P1"
    sent = json.loads(intuit.calls[-1].content)
    assert sent["TotalAmt"] == "5.00" and "WF-PAY-abc" in sent["PrivateNote"]
    quickbooks.void_invoice("400", "WF-VOID-7")
    assert intuit.calls[-1].url.params["operation"] == "void"
    assert json.loads(intuit.calls[-1].content) == {"Id": "400", "SyncToken": "3"}


# ---- the saved connection


def test_connecting_needs_a_person_to_confirm_the_company(world):
    def answer(request):
        if "tokens" in request.url.path:
            body = {
                "access_token": "access-token-1",
                "refresh_token": "refresh-token-1",
                "expires_in": 3600,
            }
            return httpx.Response(200, json=body)
        return httpx.Response(200, json={"CompanyInfo": {"CompanyName": "Sample Co"}})

    settings = replace(
        world.settings, demo=False, qbo_env="sandbox", qbo_client_id="id", qbo_client_secret="x"
    )
    link = Connection(settings, httpx.Client(transport=httpx.MockTransport(answer)))
    assert link.connect(world.conn, world.owner, "99", "code") == "Sample Co"
    with pytest.raises(BooksOff):
        link.access(world.conn, False)
    link.confirm(world.conn, world.owner)
    assert link.access(world.conn, False) == Access("99", "access-token-1")
    saved = db.one(world.conn, "SELECT * FROM books_connection")
    assert (
        "access-token-1" not in saved["access_token"]
        and "refresh-token-1" not in saved["refresh_token"]
    )
    # Once invoices exist, a different company is refused.
    world.billed()
    with pytest.raises(BooksOff, match="isn’t the company"):
        link.connect(world.conn, world.owner, "100", "code")
    link.disconnect(world.conn, world.owner)
    with pytest.raises(BooksOff):
        link.access(world.conn, False)


def signed(secret, body):
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


def test_notices_must_be_signed(world):
    from fastapi.testclient import TestClient

    app = main.create(replace(world.settings, qbo_verifier_token="verify"))
    http = TestClient(app, base_url="http://localhost")
    body = json.dumps([{"id": "n1", "intuitaccountid": "99", "type": "x"}]).encode()
    assert http.post("/hooks/quickbooks", content=body).status_code == 401
    bad = {"intuit-signature": signed("wrong", body)}
    assert http.post("/hooks/quickbooks", content=body, headers=bad).status_code == 401
    good = {"intuit-signature": signed("verify", body)}
    assert http.post("/hooks/quickbooks", content=body, headers=good).status_code == 200
    assert not signature_ok("", body, signed("", body))


def test_both_notice_formats():
    new = b'[{"id":"n1","intuitaccountid":"99"}]'
    old = json.dumps({"eventNotifications": [{"realmId": "99", "dataChangeEvent": {"entities": [
        {"name": "Payment", "id": "5", "lastUpdated": "t"}]}}]}).encode()  # fmt: skip
    assert notice_ids(new) == [("99", "n1")]
    assert notice_ids(old) == [("99", "Payment:5:t")]


# ---- Microsoft 365

MESSAGE = Message(
    "orders@w.example",
    "W",
    ["a@b.example"],
    "Hi",
    "<p>Hi</p>",
    "Hi",
    [Attachment("a.pdf", b"%PDF")],
)


def graph(send):
    def answer(request):
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "T", "expires_in": 3600})
        return send(request)

    return GraphMail("tenant", "id", "secret", httpx.Client(transport=httpx.MockTransport(answer)))


def test_sending_through_microsoft():
    seen = []
    graph(lambda request: (seen.append(request), httpx.Response(202))[1]).send(MESSAGE)
    assert seen[0].url.path == "/v1.0/users/orders@w.example/sendMail"
    body = json.loads(seen[0].content)["message"]
    assert base64.b64decode(body["attachments"][0]["contentBytes"]) == b"%PDF"


@pytest.mark.parametrize(
    ("status", "error"), [(429, MailBusy), (500, MailUnsure), (400, MailError)]
)
def test_microsoft_problems(status, error):
    with pytest.raises(error) as caught:
        graph(lambda request: httpx.Response(status)).send(MESSAGE)
    assert type(caught.value) is error


def test_a_lost_answer_is_not_retried():
    def lost(request):
        raise httpx.ReadTimeout("slow")

    with pytest.raises(MailUnsure):
        graph(lost).send(MESSAGE)


def test_time_moves_only_when_told(world):
    assert clock.today() == date(2027, 3, 1)
