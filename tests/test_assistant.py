"""The AI assistant: off by default, let in by the owner, and only ever able to draft."""

import base64
import hashlib
import json
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app import db
from app.actors import Actor, NotAllowed
from app.services import assist, orders, payments, people, rules

BACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 60


@pytest.fixture
def http(app, world):
    rules.save(world.conn, world.owner, {"assistant_enabled": True})
    with TestClient(app, base_url="http://localhost", follow_redirects=False) as client:
        yield client


def register(http, back=BACK):
    return http.post("/register", json={
        "client_name": "Claude", "redirect_uris": [back], "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
    })  # fmt: skip


def ask(http, client_id):
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
    )
    return http.get("/authorize", params={
        "client_id": client_id, "redirect_uri": BACK, "response_type": "code", "state": "s1",
        "code_challenge": challenge, "code_challenge_method": "S256", "scope": "wholesale",
        "resource": "http://localhost/assistant/mcp",
    }).headers["location"]  # fmt: skip


def answer(http, world, user, page, word):
    http.cookies.set("wf_office", people.start_office(world.conn, user))
    found = http.get(page)
    if found.status_code != 200:
        return found
    fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', found.text))
    assert "https://claude.ai" in found.headers["content-security-policy"]
    return http.post("/office/assistant/allow", data={**fields, "answer": word})


def connect(http, world):
    client_id = register(http).json()["client_id"]
    reply = answer(http, world, 1, ask(http, client_id), "yes")
    code = parse_qs(urlsplit(reply.headers["location"]).query)["code"][0]
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": BACK,
            "client_id": client_id, "code_verifier": VERIFIER,
            "resource": "http://localhost/assistant/mcp"}  # fmt: skip
    first = http.post("/token", data=form)
    assert http.post("/token", data=form).status_code == 400  # a code works once
    return client_id, first.json()


def call(http, token, method, **params):
    http.cookies.clear()
    return http.post(
        "/assistant/mcp",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
                 "MCP-Protocol-Version": "2025-06-18"},
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )  # fmt: skip


def test_off_until_switched_on(app, world):
    with TestClient(app, base_url="http://localhost") as client:
        assert register(client).status_code == 404
        assert client.post("/assistant/mcp", json={}).status_code == 404
        assert client.get("/.well-known/oauth-authorization-server").status_code == 404


def test_connecting_and_using_it(http, world):
    assert http.post("/assistant/mcp", json={}).status_code == 401
    client_id, tokens = connect(http, world)
    tools = call(http, tokens["access_token"], "tools/list").json()["result"]["tools"]
    names = {tool["name"] for tool in tools}
    assert "draft_order" in names
    assert not [n for n in names if re.search("send|approve|delete|pay|cancel", n)]
    reply = call(http, tokens["access_token"], "tools/call", name="draft_order", arguments={
        "store": "marigold", "location": "main", "items": [{"code": "maple-small", "cases": 2}]})  # fmt: skip
    assert not reply.json()["result"].get("isError"), reply.text
    order = db.one(world.conn, "SELECT * FROM orders")
    assert (order["status"], order["source"]) == ("draft", "assistant")
    assert db.value(world.conn, "SELECT COUNT(*) FROM invoices") == 0
    # Refreshing swaps both tokens.
    form = {
        "grant_type": "refresh_token",
        "refresh_token": tokens["refresh_token"],
        "client_id": client_id,
    }
    assert http.post("/token", data=form).status_code == 200
    assert http.post("/token", data=form).status_code == 400


def test_access_ends_at_once(http, world):
    _, tokens = connect(http, world)
    assert call(http, tokens["access_token"], "tools/list").status_code == 200
    world.clock.forward(minutes=61)
    assert call(http, tokens["access_token"], "tools/list").status_code == 401
    world.clock.forward(minutes=-61)
    world.conn.execute("UPDATE users SET active = 0 WHERE id = 1")
    assert call(http, tokens["access_token"], "tools/list").status_code == 401


def test_only_the_owner_side_can_allow_it(http, world):
    page = ask(http, register(http).json()["client_id"])
    assert answer(http, world, 2, page, "yes").status_code == 403
    assert "error=access_denied" in answer(http, world, 1, page, "no").headers["location"]
    assert db.value(world.conn, "SELECT COUNT(*) FROM assistant_tokens") == 0


def test_only_claude_can_register(http):
    assert register(http, "https://evil.example/cb").status_code == 400


def test_drafts_wait_and_nothing_else_works(world):
    helper = Actor("assistant", "Olive’s assistant", 1)
    made = assist.draft_order(
        world.conn, helper, "Marigold Market", [("MAPLE-SMALL", 2)], location="Main"
    )
    assist.draft_note(world.conn, helper, "Poppy Lane Deli", "Hello", "How are things?")
    world.work()
    assert not world.mail.sent
    assert db.one(world.conn, "SELECT state FROM emails")["state"] == "held"
    order = orders.get(world.conn, world.owner, made["draft"])
    for forbidden in (
        lambda: orders.approve(world.conn, helper, order["id"], "x"),
        lambda: orders.accept_draft(world.conn, helper, order["id"]),
        lambda: orders.decline(world.conn, helper, order["id"]),
        lambda: rules.save(world.conn, helper, {"min_cases": 1}),
        lambda: payments.record(
            world.conn, helper, 1, 1, "Check", "", world.clock.now.date(), "k" * 20
        ),
    ):
        with pytest.raises(NotAllowed):
            forbidden()


def test_lookups(world):
    world.billed("Poppy Lane Deli")
    helper = Actor("assistant", "Olive’s assistant", 1)
    seen = [
        assist.needs_attention(world.conn, helper), assist.list_stores(world.conn, helper),
        assist.store_details(world.conn, helper, "poppy"), assist.open_invoices(world.conn, helper),
        assist.sales(world.conn, helper), assist.bake_list(world.conn, helper),
    ]  # fmt: skip
    assert "@" not in json.dumps(seen)  # no email addresses
    assert seen[3][0]["owed"] == "$82.00"
