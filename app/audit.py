"""The audit log. Call it inside the same transaction as the change it describes."""

from __future__ import annotations

import json

from app import clock, db
from app.actors import Actor


class NoTransaction(RuntimeError):
    pass


def write(
    conn: db.Conn,
    actor: Actor,
    action: str,
    subject: str,
    subject_id: int,
    summary: str,
    *,
    company_id: int | None = None,
    **detail: object,
) -> None:
    if not conn.in_transaction:
        raise NoTransaction("Audit entries belong in the transaction they describe.")
    db.insert(
        conn,
        "audit_log",
        at=clock.stamp(),
        actor_kind=actor.kind,
        actor=actor.name,
        action=action,
        subject=subject,
        subject_id=subject_id,
        company_id=company_id,
        summary=summary,
        detail=json.dumps(detail, sort_keys=True, default=str),
    )
