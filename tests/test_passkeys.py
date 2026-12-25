"""Office sign-in, with a small software passkey standing in for a phone."""

import base64
import hashlib
import json
import secrets

import cbor2
import pytest
from conftest import Browser
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from app import db
from app.services import people


def b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class Phone:
    def __init__(self):
        self.key, self.id, self.count = (
            ec.generate_private_key(ec.SECP256R1()),
            secrets.token_bytes(16),
            0,
        )

    def _client(self, kind, options, origin):
        return json.dumps(
            {"type": f"webauthn.{kind}", "challenge": options["challenge"], "origin": origin}
        ).encode()

    def _facts(self, checked, extra=b""):
        self.count += 1
        flags = (0x05 if checked else 0x01) | (0x40 if extra else 0)
        return (
            hashlib.sha256(b"localhost").digest()
            + bytes([flags])
            + self.count.to_bytes(4, "big")
            + extra
        )

    def create(self, options, origin="http://localhost", checked=True):
        point = self.key.public_key().public_numbers()
        key = cbor2.dumps(
            {1: 2, 3: -7, -1: 1, -2: point.x.to_bytes(32, "big"), -3: point.y.to_bytes(32, "big")}
        )
        extra = bytes(16) + len(self.id).to_bytes(2, "big") + self.id + key
        made = {"fmt": "none", "attStmt": {}, "authData": self._facts(checked, extra)}
        client = self._client("create", options, origin)
        return self._reply(clientDataJSON=client, attestationObject=cbor2.dumps(made))

    def get(self, options, origin="http://localhost", checked=True):
        client, facts = self._client("get", options, origin), self._facts(checked)
        signature = self.key.sign(
            facts + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256())
        )
        return self._reply(clientDataJSON=client, authenticatorData=facts, signature=signature)

    def _reply(self, **response):
        return {"id": b64(self.id), "rawId": b64(self.id), "type": "public-key",
                "response": {name: b64(value) for name, value in response.items()}}  # fmt: skip


@pytest.fixture
def visitor(app, world):
    return Browser(app)


def run(visitor, path, act, **how):
    start = visitor.http.post(f"{path}/start", json={}).json()
    if "problem" in start:
        return None
    body = {"key": start["key"], "credential": act(start["options"], **how)}
    return body, visitor.http.post(f"{path}/finish", json=body)


def joined(world, visitor, user=1):
    phone, link = Phone(), f"/office/join/{people.invite(world.conn, world.owner, user)}"
    _, reply = run(visitor, link, phone.create)
    assert reply.json() == {"go": "/office"}
    return phone, link


def test_joining_then_signing_in(app, world, visitor):
    phone, link = joined(world, visitor)
    assert visitor.get("/office").status_code == 200
    assert run(visitor, link, Phone().create) is None  # the link works once
    assert visitor.get(link).status_code == 410
    fresh = Browser(app)
    body, reply = run(fresh, "/office/passkey", phone.get)
    assert reply.status_code == 200 and fresh.get("/office").status_code == 200
    assert fresh.http.post("/office/passkey/finish", json=body).status_code == 422  # no replays


@pytest.mark.parametrize("how", [{"origin": "https://evil.example"}, {"checked": False}])
def test_bad_passkeys_are_refused(app, world, visitor, how):
    link = f"/office/join/{people.invite(world.conn, world.owner, 1)}"
    assert run(visitor, link, Phone().create, **how)[1].status_code == 422
    assert db.value(world.conn, "SELECT COUNT(*) FROM passkeys") == 0
    phone, _ = joined(world, visitor)
    assert run(Browser(app), "/office/passkey", phone.get, **how)[1].status_code == 422


def test_someone_elses_key_is_refused(app, world, visitor):
    phone, _ = joined(world, visitor)
    thief = Phone()
    thief.id, thief.count = phone.id, 50
    assert run(Browser(app), "/office/passkey", thief.get)[1].status_code == 422
    assert run(Browser(app), "/office/passkey", Phone().get)[1].status_code == 422


def test_removed_people_cannot_sign_in(app, world, visitor):
    phone, _ = joined(world, visitor, 2)
    people.remove_user(world.conn, world.owner, 2)
    assert run(Browser(app), "/office/passkey", phone.get)[1].status_code == 422


def test_old_links_do_not_work(world, visitor):
    link = f"/office/join/{people.invite(world.conn, world.owner, 1)}"
    world.clock.forward(days=4)
    assert visitor.get(link).status_code == 410
    assert run(visitor, link, Phone().create) is None
