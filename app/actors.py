"""Who is doing something, and what each kind of person may do."""

from __future__ import annotations

from dataclasses import dataclass


class NotAllowed(PermissionError):
    """This person can't do that."""


class NotFound(LookupError):
    """No such record, or it belongs to someone else. The two look the same on purpose."""


class Problem(ValueError):
    """Something the person can fix. The message is shown to them."""


@dataclass(frozen=True)
class Actor:
    kind: str  # owner | staff | operator | store | system | assistant
    name: str
    id: int = 0
    company_id: int | None = None


SYSTEM = Actor("system", "Autopilot")

_ALLOWED: dict[str, set[str]] = {
    "enter_orders": {"owner", "staff", "operator", "assistant"},
    "fulfil": {"owner", "staff", "operator"},
    "approve": {"owner", "system"},
    "see_money": {"owner", "operator", "system", "assistant"},
    "record_payment": {"owner"},
    "send": {"owner", "system"},
    "manage": {"owner", "operator"},
    "draft": {"owner", "operator", "assistant"},
}


def can(actor: Actor, action: str) -> bool:
    return actor.kind in _ALLOWED[action]


def require(actor: Actor, action: str) -> None:
    if not can(actor, action):
        raise NotAllowed(f"{actor.kind} can’t {action.replace('_', ' ')}")


def scope(actor: Actor, company_id: int) -> None:
    """A store only ever reaches its own company. Everyone else is on the inside."""
    if actor.kind == "store" and actor.company_id != company_id:
        raise NotFound
