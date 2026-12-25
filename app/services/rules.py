"""House rules and autopilot switches. The owner can change all of them on screen.

The defaults are deliberately bland. A business's real rules are loaded privately.
"""

from __future__ import annotations

import json
from typing import Any

from app import audit, db
from app.actors import Actor, Problem, require

AUTO, ASK, OFF = "auto", "ask", "off"

# step: (label, when it runs, default)
AUTOPILOT: dict[str, tuple[str, str, str]] = {
    "approve": (
        "Approve orders",
        "Only for trusted stores, and only under each store’s limit",
        AUTO,
    ),
    "invoice": ("Send the invoice", "As soon as an order is approved", AUTO),
    "receipt": ("Send the receipt", "As soon as the payment is confirmed", AUTO),
    "reminder1": ("First reminder", "A set number of days after the due date", AUTO),
    "reminder2": ("Second reminder", "If the invoice is still unpaid later on", ASK),
    "statement": ("Monthly statements", "On the 1st, to stores with an open balance", OFF),
    "certificate": ("Certificate requests", "Each January, to stores with last year’s", ASK),
    "delivered": ("Delivery note", "When a stop is ticked off", AUTO),
    "summary": ("Morning summary", "6 am, to the owner", AUTO),
}

DEFAULTS: dict[str, Any] = {
    "business_name": "Wildflower Granola",
    "tagline": "",
    "phone": "",
    "business_address": "",
    "website": "",
    "mail_from": "orders@wildflower.example",
    "min_cases": 1,
    "delivery_weekday": 4,  # Monday is 0, so 4 is Friday
    "cutoff_days_before": 1,
    "skip_dates": [],
    "delivery_area": "",
    "default_terms_days": 0,
    "reminder1_days": 7,
    "reminder2_days": 14,
    "hold_days_late": 30,
    "assistant_enabled": False,
    **{f"auto_{step}": spec[2] for step, spec in AUTOPILOT.items()},
}

_RANGES = {
    "min_cases": (1, 50),
    "delivery_weekday": (0, 6),
    "cutoff_days_before": (0, 14),
    "default_terms_days": (0, 120),
    "reminder1_days": (1, 60),
    "reminder2_days": (2, 120),
    "hold_days_late": (1, 365),
}


def everything(conn: db.Conn) -> dict[str, Any]:
    saved = {
        row["key"]: json.loads(row["value"]) for row in db.rows(conn, "SELECT * FROM settings")
    }
    return {**DEFAULTS, **{key: value for key, value in saved.items() if key in DEFAULTS}}


def get(conn: db.Conn, key: str) -> Any:
    row = db.one(conn, "SELECT value FROM settings WHERE key = ?", key)
    return json.loads(row["value"]) if row else DEFAULTS[key]


def mode(conn: db.Conn, step: str) -> str:
    return str(get(conn, f"auto_{step}"))


def _checked(key: str, value: Any) -> Any:
    if key not in DEFAULTS:
        raise Problem(f"There is no setting called {key}.")
    if key.startswith("auto_") and value not in {AUTO, ASK, OFF}:
        raise Problem("Pick Automatic, Ask me first or Off.")
    if key in _RANGES:
        low, high = _RANGES[key]
        if not isinstance(value, int) or not low <= value <= high:
            raise Problem(f"{key.replace('_', ' ').capitalize()} must be from {low} to {high}.")
    elif type(value) is not type(DEFAULTS[key]):
        raise Problem(f"{key.replace('_', ' ').capitalize()} has the wrong kind of value.")
    return value.strip() if isinstance(value, str) else value


def save(conn: db.Conn, actor: Actor, changes: dict[str, Any]) -> None:
    require(actor, "manage")
    with db.tx(conn):
        before = everything(conn)
        changed = {k: _checked(k, v) for k, v in changes.items() if before.get(k) != v}
        merged = {**before, **changed}
        if merged["reminder2_days"] <= merged["reminder1_days"]:
            raise Problem("The second reminder has to come after the first.")
        for key, value in changed.items():
            conn.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, json.dumps(value)))
        if changed:
            names = ", ".join(sorted(changed))
            audit.write(conn, actor, "changed", "settings", 0, "Settings changed", names=names)
