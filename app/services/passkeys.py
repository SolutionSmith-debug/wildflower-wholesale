"""Passkeys: Face ID, a fingerprint or a device PIN instead of a password."""

from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Any

import webauthn
from webauthn.helpers import structs

from app import audit, clock, db
from app.actors import Actor, Problem
from app.config import Config
from app.services import people, rules

_LIFE = timedelta(minutes=5)


def _remember(conn: db.Conn, challenge: bytes, user_id: int | None) -> str:
    key = secrets.token_urlsafe(24)
    conn.execute("DELETE FROM challenges WHERE expires_at < ?", (clock.stamp(),))
    db.insert(
        conn,
        "challenges",
        id=key,
        challenge=challenge,
        user_id=user_id,
        expires_at=clock.stamp(_LIFE),
    )
    return key


def _recall(conn: db.Conn, key: str) -> db.Row:
    """Each challenge works once."""
    with db.tx(conn):
        row = db.one(
            conn, "SELECT * FROM challenges WHERE id = ? AND expires_at > ?", key, clock.stamp()
        )
        conn.execute("DELETE FROM challenges WHERE id = ?", (key,))
    if not row:
        raise Problem("That took too long. Please try again.")
    return row


def start_adding(conn: db.Conn, config: Config, user: db.Row) -> tuple[str, str]:
    options = webauthn.generate_registration_options(
        rp_id=config.host,
        rp_name=rules.get(conn, "business_name"),
        user_id=str(user["id"]).encode(),
        user_name=user["email"],
        user_display_name=user["name"],
        authenticator_selection=structs.AuthenticatorSelectionCriteria(
            resident_key=structs.ResidentKeyRequirement.REQUIRED,
            user_verification=structs.UserVerificationRequirement.REQUIRED,
        ),
    )
    return _remember(conn, options.challenge, user["id"]), webauthn.options_to_json(options)


def finish_adding(
    conn: db.Conn, config: Config, invite: str, key: str, credential: dict[str, Any]
) -> str:
    """Save the new passkey and sign the person in."""
    user, saved = people.invited(conn, invite), _recall(conn, key)
    if not user or saved["user_id"] != user["id"]:
        raise Problem("This link has expired. Ask for a new one.")
    try:
        result = webauthn.verify_registration_response(
            credential=credential,
            expected_challenge=saved["challenge"],
            expected_rp_id=config.host,
            expected_origin=config.origin,
            require_user_verification=True,
        )
    except webauthn.helpers.exceptions.WebAuthnException as error:
        raise Problem("That passkey didn’t work. Please try again.") from error
    with db.tx(conn):
        used = conn.execute(
            "UPDATE enroll_links SET used_at = ? WHERE token_hash = ? AND used_at IS NULL",
            (clock.stamp(), people.digest(invite)),
        )
        if used.rowcount != 1:
            raise Problem("This link has been used. Ask for a new one.")
        db.insert(
            conn,
            "passkeys",
            user_id=user["id"],
            credential_id=result.credential_id,
            public_key=result.credential_public_key,
            sign_count=result.sign_count,
            created_at=clock.stamp(),
        )
        actor = Actor(user["role"], user["name"], user["id"])
        audit.write(conn, actor, "enrolled", "user", user["id"], f"{user['name']} added a passkey")
        return people.start_office(conn, user["id"])


def start_sign_in(conn: db.Conn, config: Config) -> tuple[str, str]:
    options = webauthn.generate_authentication_options(
        rp_id=config.host, user_verification=structs.UserVerificationRequirement.REQUIRED
    )
    return _remember(conn, options.challenge, None), webauthn.options_to_json(options)


def finish_sign_in(conn: db.Conn, config: Config, key: str, credential: dict[str, Any]) -> str:
    saved = _recall(conn, key)
    try:
        raw_id = webauthn.base64url_to_bytes(str(credential["rawId"]))
        row = db.one(
            conn,
            "SELECT p.*, u.name, u.role FROM passkeys p JOIN users u"
            " ON u.id = p.user_id AND u.active WHERE p.credential_id = ?",
            raw_id,
        )
        if not row:
            raise Problem("This device isn’t set up here. Ask for a sign-in link.")
        result = webauthn.verify_authentication_response(
            credential=credential,
            expected_challenge=saved["challenge"],
            expected_rp_id=config.host,
            expected_origin=config.origin,
            credential_public_key=row["public_key"],
            credential_current_sign_count=row["sign_count"],
            require_user_verification=True,
        )
    except (KeyError, ValueError, webauthn.helpers.exceptions.WebAuthnException) as error:
        if isinstance(error, Problem):
            raise
        raise Problem("That didn’t work. Please try again.") from error
    with db.tx(conn):
        db.update(conn, "passkeys", row["id"], sign_count=result.new_sign_count)
        actor = Actor(row["role"], row["name"], row["user_id"])
        audit.write(conn, actor, "signed_in", "user", row["user_id"], f"{row['name']} signed in")
        return people.start_office(conn, row["user_id"])
