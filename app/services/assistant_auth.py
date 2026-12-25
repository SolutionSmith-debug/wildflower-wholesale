"""Signing an AI assistant in, with the owner's OK. Tokens are stored only as hashes."""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from app import audit, clock, db
from app.actors import Actor, Problem, require
from app.services import people, rules

SCOPE = "wholesale"
HOME_HOSTS = {"claude.ai", "claude.com", "localhost", "127.0.0.1"}
CODE_LIFE, ACCESS_LIFE, REFRESH_LIFE = (
    timedelta(minutes=5),
    timedelta(hours=1),
    timedelta(days=60),
)


def _seconds(life: timedelta) -> int:
    return int(life.total_seconds())


class Provider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(self, path: Path, base_url: str) -> None:
        self._path, self._base_url = path, base_url
        self.resource = f"{base_url}/assistant/mcp"

    @contextmanager
    def _open(self) -> Iterator[db.Conn]:
        conn = db.connect(self._path)
        try:
            yield conn
        finally:
            conn.close()

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._open() as conn:
            row = db.one(conn, "SELECT body FROM assistant_clients WHERE id = ?", client_id)
        return OAuthClientInformationFull.model_validate_json(row["body"]) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        hosts = {urlsplit(str(uri)).hostname for uri in client_info.redirect_uris or []}
        if not hosts or hosts - HOME_HOSTS:
            raise RegistrationError("invalid_redirect_uri", "Only Claude can connect here.")
        with self._open() as conn, db.tx(conn):
            people.throttle(conn, "assistant-register", 30, timedelta(hours=1))
            client_info.scope = SCOPE
            db.insert(
                conn,
                "assistant_clients",
                id=client_info.client_id,
                body=client_info.model_dump_json(),
                created_at=clock.stamp(),
            )

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if params.resource and params.resource.rstrip("/") != self.resource:
            raise AuthorizeError("invalid_target", "That isn’t this portal.")
        token = secrets.token_urlsafe(32)
        with self._open() as conn:
            db.insert(
                conn,
                "assistant_requests",
                token_hash=people.digest(token),
                client_id=client.client_id,
                body=params.model_dump_json(),
                expires_at=clock.stamp(timedelta(minutes=10)),
            )
        return f"{self._base_url}/office/assistant/allow?request={token}"

    def _load(self, client_id: str, token: str, kind: str) -> db.Row | None:
        with self._open() as conn:
            return db.one(
                conn,
                "SELECT t.* FROM assistant_tokens t JOIN users u ON u.id = t.user_id AND u.active"
                " WHERE t.token_hash = ? AND t.kind = ? AND t.client_id = ? AND t.expires_at > ?",
                people.digest(token),
                kind,
                client_id,
                clock.stamp(),
            )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        row = self._load(str(client.client_id), authorization_code, "code")
        if not row:
            return None
        body = json.loads(row["body"])
        return AuthorizationCode(code=authorization_code, client_id=row["client_id"], **body)

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        return self._swap(str(client.client_id), authorization_code.code)

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        row = self._load(str(client.client_id), refresh_token, "refresh")
        if not row:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=[SCOPE],
            resource=self.resource,
            subject=str(row["user_id"]),
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        return self._swap(str(client.client_id), refresh_token.token)

    def _swap(self, client_id: str, old: str) -> OAuthToken:
        """Use up a code or refresh token, and hand out a new pair in the same step."""
        from mcp.server.auth.provider import TokenError

        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self._open() as conn, db.tx(conn):
            gone = conn.execute(
                "DELETE FROM assistant_tokens WHERE token_hash = ? RETURNING user_id",
                (people.digest(old),),
            ).fetchone()
            if not gone:
                raise TokenError("invalid_grant", "Already used.")
            for kind, token, life in (
                ("access", access, ACCESS_LIFE),
                ("refresh", refresh, REFRESH_LIFE),
            ):
                _save(conn, kind, token, client_id, gone["user_id"], "{}", life)
        return OAuthToken(
            access_token=access,
            refresh_token=refresh,
            expires_in=_seconds(ACCESS_LIFE),
            scope=SCOPE,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        with self._open() as conn:
            row = db.one(
                conn,
                "SELECT t.* FROM assistant_tokens t JOIN users u ON u.id = t.user_id AND u.active"
                " AND u.role IN ('owner','operator') WHERE t.token_hash = ? AND t.kind = 'access'"
                " AND t.expires_at > ?",
                people.digest(token),
                clock.stamp(),
            )
            if not row or not rules.get(conn, "assistant_enabled"):
                return None
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=[SCOPE],
            resource=self.resource,
            subject=str(row["user_id"]),
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        with self._open() as conn:
            conn.execute(
                "DELETE FROM assistant_tokens WHERE client_id = ? AND user_id = ?",
                (token.client_id, int(token.subject or 0)),
            )


def _save(
    conn: db.Conn, kind: str, token: str, client_id: str, user_id: int, body: str, life: timedelta
) -> None:
    conn.execute("DELETE FROM assistant_tokens WHERE expires_at < ?", (clock.stamp(),))
    db.insert(
        conn,
        "assistant_tokens",
        token_hash=people.digest(token),
        kind=kind,
        client_id=client_id,
        user_id=user_id,
        body=body,
        expires_at=clock.stamp(life),
    )


def waiting(conn: db.Conn, token: str) -> tuple[AuthorizationParams, str, str]:
    """The request on the consent page: its details, the client's ID and the client's name."""
    row = db.one(
        conn,
        "SELECT r.*, c.body client FROM assistant_requests r JOIN assistant_clients c"
        " ON c.id = r.client_id WHERE r.token_hash = ? AND r.expires_at > ?",
        people.digest(token),
        clock.stamp(),
    )
    if not row:
        raise Problem("This request has expired. Start again from Claude.")
    client = OAuthClientInformationFull.model_validate_json(row["client"])
    params = AuthorizationParams.model_validate_json(row["body"])
    return params, row["client_id"], client.client_name or "An assistant"


def answer(conn: db.Conn, actor: Actor, token: str, allowed: bool) -> str:
    """Record the owner's choice and say where to send the browser."""
    require(actor, "manage")
    with db.tx(conn):
        params, client_id, name = waiting(conn, token)
        conn.execute(
            "DELETE FROM assistant_requests WHERE token_hash = ? OR expires_at < ?",
            (people.digest(token), clock.stamp()),
        )
        target = str(params.redirect_uri)
        if not allowed:
            return construct_redirect_uri(target, error="access_denied", state=params.state)
        code = secrets.token_urlsafe(32)
        body = {
            "scopes": [SCOPE],
            "expires_at": time.time() + _seconds(CODE_LIFE),
            "code_challenge": params.code_challenge,
            "redirect_uri": target,
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "resource": params.resource,
            "subject": str(actor.id),
        }
        _save(conn, "code", code, client_id, actor.id, json.dumps(body), CODE_LIFE)
        audit.write(
            conn, actor, "allowed", "assistant", actor.id, f"{name} connected by {actor.name}"
        )
        return construct_redirect_uri(target, code=code, state=params.state)
