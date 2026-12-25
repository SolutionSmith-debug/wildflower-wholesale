"""Money is whole cents. No floats, ever."""

from __future__ import annotations

import re
from decimal import Decimal

_AMOUNT = re.compile(r"[0-9]{1,7}(\.[0-9]{1,2})?")


class BadAmount(ValueError):
    pass


def parse(text: str) -> int:
    cleaned = text.strip().replace("$", "").replace(",", "")
    if not _AMOUNT.fullmatch(cleaned):
        raise BadAmount(f"“{text}” isn’t a dollar amount.")
    return int(Decimal(cleaned) * 100)


def from_api(value: object) -> int:
    """Turn a JSON number from QuickBooks into cents, refusing part-cents."""
    cents = Decimal(str(value)) * 100
    if cents != cents.to_integral_value():
        raise BadAmount(f"{value} has part of a cent.")
    return int(cents)


def plain(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    return f"{sign}{abs(cents) // 100}.{abs(cents) % 100:02d}"


def show(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    return f"{sign}${abs(cents) // 100:,}.{abs(cents) % 100:02d}"


def short(cents: int) -> str:
    """$240 rather than $240.00, for lists."""
    return show(cents)[:-3] if cents % 100 == 0 else show(cents)
