"""Every form in the office, pressed once, with a look at what it changed."""

import re

import pytest

from app import db
from app.services import rules


@pytest.fixture
def press(world, office):
    def go(path, page="/office", expect=303, **data):
        reply = office.post(path, page, **data)
        assert reply.status_code == expect, (path, reply.text[:300])
        return reply

    return go


def one(world, sql, *args):
    return db.one(world.conn, sql, *args)


def order_form(world, **changes):
    return {
        "store": 1,
        "location": 1,
        "deliver_on": "2027-03-05",
        "submit_key": "f" * 32,
        f"p{world.product('MAPLE-SMALL')}": 8,
        **changes,
    }


def test_an_order_from_entry_to_delivery(world, office, press):
    press("/office/orders/new", **order_form(world, shipping="nope"), expect=422)
    press("/office/orders/new", **order_form(world))
    press("/office/orders/1/change", **order_form(world, shipping="12.50", po_number="PO-1"))
    order = one(world, "SELECT * FROM orders")
    assert (order["shipping_cents"], order["po_number"], order["status"]) == (
        1250,
        "PO-1",
        "submitted",
    )
    page = "/office/orders/1"
    seen = re.search(r'name="seen" value="(\w+)"', office.get(page).text)[1]
    press("/office/orders/1/approve", page, seen=seen)
    assert one(world, "SELECT * FROM invoices")["total_cents"] == 8 * 4100 + 1250
    assert world.mail.sent[-1].subject.startswith("Invoice")
    press("/office/orders/1/mark", step="delivered", done="1", back="https://evil.example")
    assert one(world, "SELECT * FROM orders")["delivered_at"]
    assert db.value(world.conn, "SELECT COUNT(*) FROM emails WHERE kind = 'delivered'") == 1
    press("/office/orders/1/cancel")
    assert one(world, "SELECT * FROM invoices")["status"] == "void"


def test_declining_and_drafts(world, press):
    from app.actors import Actor
    from app.services import assist

    helper = Actor("assistant", "Helper", 1)
    for _ in range(2):
        assist.draft_order(world.conn, helper, "Poppy Lane Deli", [("MAPLE-SMALL", 2)])
    press("/office/orders/1/accept")
    press("/office/orders/2/decline")
    states = [row["status"] for row in db.rows(world.conn, "SELECT status FROM orders ORDER BY id")]
    assert states == ["submitted", "declined"]


def test_recording_a_check_and_reading_its_papers(world, office, press):
    bill = world.billed()
    at = f"/office/money/{bill['id']}"
    form = {"amount": "82.00", "method": "Check", "reference": "77", "paid_on": "2027-03-01"}
    press(f"{at}/payment", at, **form, entry_key="e" * 24)
    assert one(world, "SELECT * FROM invoices")["status"] == "paid"
    assert office.get(f"{at}/invoice.pdf").content.startswith(b"%PDF")
    assert office.get(f"{at}/receipt/1.pdf").content.startswith(b"%PDF")
    assert office.get(f"{at}/receipt/2.pdf").status_code == 404
    press("/office/money/check-now", "/office/money")


def test_an_invoice_with_no_pay_link(world, press):
    world.books.pay_link = lambda books_id: ""
    world.billed()
    press("/office/money/1/try-again")
    assert not world.mail.sent
    press("/office/money/1/send-anyway")
    assert len(world.mail.sent) == 1


def test_emails_that_wait(world, office, press):
    for subject in ("First", "Second"):
        reply = press("/office/stores/1/note", subject=subject, body="Hi", key=subject)
        assert reply.headers["location"].startswith("/office/emails/")
    assert "Hi" in office.get("/office/emails/1").text
    press("/office/emails/1/send")
    press("/office/emails/2/drop")
    assert world.mail.subjects() == ["First"]


def test_a_new_store_and_its_details(world, press):
    form = {"name": "New Shop", "contact": "Pat", "email": "pat@new.example", "address": "1 New St"}
    press("/office/stores/new", "/office/stores/new", **form, price_list=2, terms=7)
    shop = world.id("New Shop")
    at = f"/office/stores/{shop}"
    press(f"{at}/terms", price_list=1, terms=21, trusted="1", limit="250")
    press(f"{at}/details", billing_address="PO Box 1", cert_number="C1", cert_year=2027, active="1")
    press(f"{at}/locations", name="Annex", address="2 New St", method="hand")
    press(f"{at}/people", name="Lee", email="lee@new.example", can_sign_in="1")
    row = one(world, "SELECT * FROM companies WHERE id = ?", shop)
    assert (row["terms_days"], row["trusted"], row["limit_cents"], row["cert_year"]) == (
        21,
        1,
        25000,
        2027,
    )
    places = db.rows(world.conn, "SELECT * FROM locations WHERE company_id = ?", shop)
    press(f"{at}/locations/{places[1]['id']}", name="Annex 2", address="3 New St", method="ship")
    press(f"{at}/locations/{places[0]['id']}", remove="1")
    lee = one(world, "SELECT id FROM contacts WHERE email = 'lee@new.example'")["id"]
    press(f"{at}/people/{lee}/remove")
    left = db.rows(world.conn, "SELECT * FROM locations WHERE company_id = ? AND active", shop)
    assert [(place["name"], place["method"]) for place in left] == [("Annex 2", "ship")]


def test_a_location_cannot_be_changed_through_another_store(world, press):
    theirs = one(world, "SELECT id FROM locations WHERE company_id = 2")["id"]
    press(f"/office/stores/1/locations/{theirs}", name="X", address="Y", method="hand", expect=404)


def test_prices_flavors_and_batches(world, press):
    press("/office/prices/lists", name="Hotels", copy=1)
    press("/office/prices/3", a1="20", a2="", a3="30.5")
    saved = db.rows(world.conn, "SELECT size_id, cents FROM list_prices WHERE price_list_id = 3")
    assert [tuple(row) for row in saved] == [(1, 2000), (3, 3050)]
    press("/office/flavors", name="Lemon", code="lemon", seasonal="1")
    lemon = one(world, "SELECT * FROM flavors WHERE code = 'LEMON'")
    press("/office/batches", flavor=lemon["id"], ready_on="2027-03-05", pounds="100", label="")
    press("/office/batches/1/announce")
    assert len(world.mail.sent) == 5
    press("/office/batches/1/announce")
    assert len(world.mail.sent) == 5
    press("/office/batches/1/close")
    press(f"/office/flavors/{lemon['id']}/switch", active="0")
    assert one(world, "SELECT active FROM flavors WHERE code = 'LEMON'")["active"] == 0


def test_settings_and_team(world, office, press):
    current = rules.everything(world.conn)
    names = [
        "min_cases",
        "delivery_weekday",
        "cutoff_days_before",
        "default_terms_days",
        "reminder1_days",
        "reminder2_days",
        "hold_days_late",
        "business_name",
        "tagline",
        "phone",
        "business_address",
        "website",
        "mail_from",
        "delivery_area",
    ]
    form = {name: current[name] for name in names}
    press(
        "/office/settings/rules", **{**form, "min_cases": 4, "skip_dates": "2027-07-02\n2027-03-05"}
    )
    assert rules.get(world.conn, "skip_dates") == ["2027-03-05", "2027-07-02"]
    assert rules.get(world.conn, "min_cases") == 4
    press("/office/settings/assistant", on="1")
    press("/office/settings/team", name="Pat", email="pat@wildflower.example", role="staff")
    link = press("/office/settings/team/4/link", expect=200).text
    assert "http://localhost/office/join/" in link
    press("/office/settings/team/4/remove")
    press("/office/jobs/retry")
    assert office.get("/office/quickbooks/connect").status_code == 400
    assert office.get("/office/quickbooks/return?state=x&code=y&realmId=1").status_code == 400


def test_the_practice_payment_page(world, office):
    bill = world.billed()
    page = f"/practice/pay/{bill['books_id']}"
    assert "$82.00" in office.get(page).text
    assert office.http.post(page).status_code == 303
    assert world.invoice(bill["order_id"])["status"] == "paid"
    assert office.http.post(page).status_code == 404
