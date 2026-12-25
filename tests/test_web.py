"""Pages, sign-in, and the walls between stores."""

import re

import pytest
from conftest import Browser

from app import db
from app.services import people, resources, stores

STAFF_REFUSED = [
    "/office/money", "/office/money/sales", "/office/stores/new", "/office/prices",
    "/office/flavors", "/office/resources", "/office/settings", "/office/settings/rules",
    "/office/settings/connections", "/office/settings/team", "/office/activity",
]  # fmt: skip
STAFF_ALLOWED = [
    "/office", "/office/orders", "/office/orders?show=all", "/office/orders/bake",
    "/office/orders/deliver", "/office/orders/slips", "/office/orders/new",
    "/office/orders/new?store=1", "/office/stores", "/office/stores/1",
]  # fmt: skip


def form(world, **changes):
    place = stores.locations(world.conn, world.owner, 1)[0]["id"]
    return {
        f"p{world.product('MAPLE-SMALL')}": 2, "location": place, "deliver_on": "2027-03-05",
        "submit_key": "w" * 32, **changes,
    }  # fmt: skip


def test_every_office_page_opens(world, office):
    world.billed("Poppy Lane Deli")
    world.post_spice()
    for path in (*STAFF_ALLOWED, *STAFF_REFUSED, "/office/orders/1", "/office/money/1"):
        reply = office.get(path)
        assert reply.status_code == 200, path
        assert "default-src 'none'" in reply.headers["content-security-policy"]
        assert not re.search(r"<[^>]+\sstyle=|<style|<script(?! src)|\son\w+=", reply.text), path


def test_staff_pages(world, helper):
    world.order("Poppy Lane Deli")
    for path in STAFF_ALLOWED:
        assert helper.get(path).status_code == 200, path
    for path in STAFF_REFUSED:
        assert helper.get(path).status_code == 403, path
    page = helper.get("/office/orders/1").text
    assert "Only the owner can approve" in page
    assert helper.post("/office/orders/1/approve", "/office", seen="x").status_code == 403


def test_signed_out_visitors_see_nothing(app, world):
    world.billed()
    visitor = Browser(app)
    for route in app.routes:
        path, methods = getattr(route, "path", ""), getattr(route, "methods", None) or set()
        if (
            not path.startswith(("/office", "/store"))
            or "sign-in" in path
            or "/link/{token}" in path
        ):
            continue
        if "/join/" in path or "/passkey/" in path or path == "/store/check-email":
            continue
        address = re.sub(r"\{\w+\}", "1", path)
        for method in methods - {"HEAD"}:
            reply = visitor.http.request(method, address)
            assert reply.status_code == 303, (method, path)
            assert (
                "sign-in" in reply.headers["location"] or reply.headers["location"] == "/practice"
            )


def test_one_store_cannot_reach_another(app, world, shop):
    bill = world.billed("Poppy Lane Deli")
    world.books.pay(bill["books_id"], bill["total_cents"], "Card", world.clock.now.date())
    world.sync()
    payment = db.value(world.conn, "SELECT id FROM payments")
    order = bill["order_id"]
    theirs = [f"/store/orders/{order}", f"/store/again/{order}",
              f"/store/invoices/{bill['id']}.pdf", f"/store/receipts/{payment}.pdf"]  # fmt: skip
    owner_of_it = Browser(
        app, "wf_store", people.start_store(world.conn, world.buyer("Poppy Lane Deli").id)
    )
    for path in theirs:
        assert owner_of_it.get(path).status_code == 200, path
        assert shop.get(path).status_code == 404, path
    assert shop.post(f"/store/orders/{order}/cancel", "/store").status_code == 404
    assert "Poppy" not in shop.get("/store/orders").text


def test_a_store_session_is_not_an_office_session(app, world):
    token = people.start_store(world.conn, world.buyer().id)
    assert Browser(app, "wf_office", token).get("/office").status_code == 303


def test_prices_from_the_browser_are_ignored(world, shop):
    sent = form(world, shipping="0.01", total="1", cents="1", company_id="2")
    reply = shop.post("/store/orders", "/store", **sent)
    order = db.one(world.conn, "SELECT * FROM orders")
    assert reply.headers["location"] == f"/store/orders/{order['id']}"
    assert (order["company_id"], order["shipping_cents"]) == (1, 0)
    assert db.value(world.conn, "SELECT case_cents FROM order_lines") == 4100


def test_a_mistake_keeps_what_was_typed(world, shop):
    reply = shop.post(
        "/store/orders", "/store", **form(world, po_number="PO-77", deliver_on="2027-03-06")
    )
    assert reply.status_code == 422
    assert "PO-77" in reply.text and "delivery days" in reply.text


def test_one_tap_reorder(world, shop):
    order = world.order(cart={"MAPLE-SMALL": 2, "COCOA-LARGE": 1})
    page = shop.get(f"/store/again/{order}").text
    fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', page))
    fields["location"] = re.search(r'<option value="(\d+)" selected>Main', page)[1]
    reply = shop.http.post("/store/orders", data={**fields, "deliver_on": "2027-03-05"})
    assert reply.status_code == 303
    assert db.value(world.conn, "SELECT COUNT(*) FROM orders") == 2


def test_text_from_stores_is_escaped(world, office):
    order = world.order("Poppy Lane Deli", note="<script>alert(1)</script>")
    page = office.get(f"/office/orders/{order}").text
    assert "<script>alert" not in page and "&lt;script&gt;" in page


def test_forms_need_their_own_token(world, office, shop):
    order = world.order("Poppy Lane Deli")
    assert (
        office.http.post(f"/office/orders/{order}/decline", data={"csrf": "x"}).status_code == 403
    )
    assert shop.http.post("/store/orders", data=form(world)).status_code == 403


def test_forms_from_other_sites_are_refused(world, office):
    for headers in ({"origin": "https://evil.example"}, {"sec-fetch-site": "cross-site"}):
        reply = office.http.post("/office/sign-out", headers=headers)
        assert reply.status_code == 403


def test_store_sign_in(app, world):
    visitor = Browser(app)
    known = visitor.http.post(
        "/store/sign-in", data={"email": "ROBIN@marigold.example", "next": "/store/orders"}
    )
    unknown = visitor.http.post("/store/sign-in", data={"email": "nobody@nowhere.example"})
    assert known.headers["location"] == unknown.headers["location"]
    assert len(world.mail.sent) == 1
    path = re.search(r"http://localhost(/store/link/\S+)", world.mail.sent[0].text)[1]
    assert "Sign in" in visitor.get(path).text  # a mail scanner opening it doesn't use it up
    reply = visitor.http.post(path)
    assert reply.headers["location"] == "/store/orders"
    assert visitor.get("/store").status_code == 200
    assert "sign-in" in Browser(app).http.post(path).headers["location"]
    saved = db.one(world.conn, "SELECT * FROM emails WHERE kind = 'sign_in'")
    assert not saved["html"] and not saved["text"]


def test_old_links_and_open_redirects(app, world):
    people.send_store_link(
        world.conn, "http://localhost", "robin@marigold.example", "//evil.example"
    )
    world.work()
    path = re.search(r"/store/link/\S+", world.mail.sent[0].text)[0]
    assert db.one(world.conn, "SELECT next_path FROM login_links")["next_path"] == ""
    world.clock.forward(minutes=16)
    assert "sign-in" in Browser(app).http.post(path).headers["location"]


def test_sign_in_links_are_limited(app, world):
    visitor = Browser(app)
    for _ in range(8):
        visitor.http.post("/store/sign-in", data={"email": "robin@marigold.example"})
    assert len(world.mail.sent) == 5


def test_removing_someone_signs_them_out(world, shop, helper):
    assert shop.get("/store").status_code == 200
    stores.remove_contact(world.conn, world.owner, 1, world.buyer().id)
    assert shop.get("/store").status_code == 303
    people.remove_user(world.conn, world.owner, 2)
    assert helper.get("/office").status_code == 303


def test_sessions_run_out(world, shop):
    world.clock.forward(days=61)
    assert shop.get("/store").status_code == 303


def test_files_are_checked_by_their_contents(world, office, shop):
    def share(content):
        data = {"csrf": office.csrf("/office/resources"), "title": "Flyer"}
        office.http.post("/office/resources", data=data, files={"file": ("a.pdf", content)})
        return len(resources.listing(world.conn))

    assert share(b"<html>not a pdf</html>") == 0
    assert share(b"%PDF-1.4 test") == 1
    reply = shop.get("/store/resources/1")
    assert reply.status_code == 200 and "attachment" in reply.headers["content-disposition"]


def test_practice_pages_only_exist_in_practice(tmp_path, now):
    from fastapi.testclient import TestClient

    from app import config, main

    real = main.create(
        config.Config("https://orders.example.com", tmp_path, "s" * 40, worker=False)
    )
    http = TestClient(real, base_url="https://orders.example.com", follow_redirects=False)
    assert http.get("/practice").status_code == 404
    assert http.post("/practice/enter/office/1").status_code == 404
    assert http.get("/office").headers["location"] == "/office/sign-in"
    assert "max-age" in http.get("/store/sign-in").headers["strict-transport-security"]


def test_settings_forms_save(world, office):
    page = "/office/settings"
    office.post("/office/settings/autopilot", page, **{
        "approve": "ask", "invoice": "auto", "receipt": "auto", "reminder1": "auto",
        "reminder2": "ask", "statement": "off", "certificate": "ask", "delivered": "auto",
        "summary": "auto"})  # fmt: skip
    from app.services import rules

    assert rules.mode(world.conn, "approve") == "ask"
    office.post(
        "/office/stores/1/prices", "/office/stores/1", c1="own", a1="33.10", c2="hidden", c3="list"
    )
    from app.services import catalog

    assert catalog.prices_for(world.conn, 1) == {1: 3310}
    reply = office.post(
        "/office/stores/1/prices", "/office/stores/1", c1="own", a1="", c2="list", c3="list"
    )
    assert reply.status_code == 303 and catalog.prices_for(world.conn, 1) == {1: 3310}


@pytest.mark.parametrize("path", ["/office/orders/999", "/office/orders/bake?day=never", "/nope"])
def test_missing_pages(office, path):
    assert office.get(path).status_code == 404
