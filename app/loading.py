"""Loads a setup folder: products, prices, house rules, stores, logo and photos.

The real folder is private and never goes in the repository. `demo/` holds a made-up one.
"""

from __future__ import annotations

import csv
import json
import shutil
from pathlib import Path
from typing import Any

from app import clock, db, money
from app.actors import Problem
from app.services import catalog, resources, rules, stores
from app.services.people import SYSTEM_SETUP as SETUP


def load(conn: db.Conn, folder: Path, data_dir: Path) -> str:
    """Load everything, or nothing. Only for a portal with no products yet."""
    if db.one(conn, "SELECT 1 FROM sizes"):
        raise Problem("This portal is already set up. Change it on screen instead.")
    plan = json.loads((folder / "setup.json").read_text())
    with db.tx(conn):
        rules.save(conn, SETUP, plan.get("rules", {}))
        _products(conn, plan)
        _price_lists(conn, plan["price_lists"])
        count = _stores(conn, folder / "stores.csv")
        _pictures(conn, folder, data_dir, plan["flavors"])
        for item in plan.get("resources", []):
            content = (folder / item["file"]).read_bytes()
            resources.add(conn, SETUP, data_dir, item["title"], content)
    return f"{len(plan['flavors'])} flavors, {len(plan['price_lists'])} price lists, {count} stores"


def _products(conn: db.Conn, plan: dict[str, Any]) -> None:
    for sort, size in enumerate(plan["sizes"]):
        db.insert(
            conn, "sizes", code=size["code"], name=size["name"], sort=sort,
            units_per_case=size["units"], ounces_per_case=size["ounces"],
        )  # fmt: skip
    for sort, flavor in enumerate(plan["flavors"]):
        flavor_id = catalog.add_flavor(
            conn, SETUP, flavor["name"], flavor["code"], flavor.get("seasonal", False)
        )
        db.update(conn, "flavors", flavor_id, sort=sort)
    for code in plan.get("not_sold", []):
        if not conn.execute("UPDATE products SET active = 0 WHERE code = ?", (code,)).rowcount:
            raise Problem(f"not_sold has a code that doesn’t exist: {code}")


def _price_lists(conn: db.Conn, price_lists: list[dict[str, Any]]) -> None:
    sizes = {row["code"]: row["id"] for row in db.rows(conn, "SELECT * FROM sizes")}
    for item in price_lists:
        list_id = db.insert(
            conn, "price_lists", name=item["name"], is_default=int(item.get("default", False))
        )
        for code, price in item["prices"].items():
            catalog.set_list_price(conn, SETUP, list_id, sizes[code], money.parse(price))


def _stores(conn: db.Conn, path: Path) -> int:
    """One row per location. Rows with the same store name belong to one account."""
    if not path.exists():
        return 0
    lists = {row["name"]: row["id"] for row in db.rows(conn, "SELECT * FROM price_lists")}
    known: dict[str, int] = {}
    with path.open(newline="", encoding="utf-8-sig") as file:
        for number, row in enumerate(csv.DictReader(file), start=2):
            row = {key: (value or "").strip() for key, value in row.items() if key}
            try:
                if row["name"] in known:
                    _another(conn, known[row["name"]], row)
                else:
                    known[row["name"]] = _store(conn, lists, row)
            except (KeyError, ValueError) as error:
                raise Problem(f"stores.csv, line {number}: {error}") from error
    return len(known)


def _store(conn: db.Conn, lists: dict[str, int], row: dict[str, str]) -> int:
    company_id = stores.add(
        conn, SETUP, name=row["name"], contact=row["contact"], email=row["email"],
        address=row["address"], price_list_id=lists[row["price_list"]],
        terms_days=int(row["terms_days"] or rules.get(conn, "default_terms_days")),
    )  # fmt: skip
    place = stores.locations(conn, SETUP, company_id)[0]
    stores.change_location(
        conn, SETUP, company_id, place["id"], name=row["location"] or row["name"],
        delivery_note=row["delivery_note"], method=row["method"] or "hand",
    )  # fmt: skip
    year = {"this": clock.today().year, "last": clock.today().year - 1}
    stores.change(
        conn, SETUP, company_id, trusted=int(row["trusted"].lower() == "yes"),
        limit_cents=money.parse(row["limit"]) if row["limit"] else 0,
        cert_number=row["cert_number"], billing_address=row["billing_address"],
        cert_year=(year.get(row["cert_year"]) or int(row["cert_year"])) if row["cert_year"] else None,
    )  # fmt: skip
    return company_id


def _another(conn: db.Conn, company_id: int, row: dict[str, str]) -> None:
    stores.add_location(
        conn, SETUP, company_id, row["location"], row["address"], row["delivery_note"],
        row["method"] or "hand",
    )  # fmt: skip
    if row["email"]:
        stores.add_contact(
            conn, SETUP, company_id, row["contact"], row["email"], can_sign_in=True,
            gets_invoices=False,
        )  # fmt: skip


def _pictures(conn: db.Conn, folder: Path, data_dir: Path, flavors: list[dict[str, Any]]) -> None:
    if (folder / "logo.png").exists():
        shutil.copyfile(folder / "logo.png", data_dir / "logo.png")
    (data_dir / "photos").mkdir(parents=True, exist_ok=True)
    for flavor in flavors:
        if flavor.get("photo"):
            name = f"{flavor['code'].lower()}{Path(flavor['photo']).suffix}"
            shutil.copyfile(folder / flavor["photo"], data_dir / "photos" / name)
            conn.execute("UPDATE flavors SET photo = ? WHERE code = ?", (name, flavor["code"]))
