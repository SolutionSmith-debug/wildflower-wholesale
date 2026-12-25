"""Setup, backup and restore."""

import csv
import json
import shutil
import zipfile

import pytest
from conftest import HERE

from app import db, demo, loading, manage
from app.actors import Problem
from app.services import people


@pytest.fixture
def env(monkeypatch, tmp_path, settings):
    monkeypatch.setenv("WF_BASE_URL", "http://localhost:8000")
    monkeypatch.setenv("WF_SECRET", "s" * 40)
    monkeypatch.setenv("WF_DATA_DIR", str(settings.data_dir))
    return monkeypatch


def test_backup_and_restore(world, env, tmp_path, capsys):
    world.billed()
    people.start_office(world.conn, 1)
    (world.settings.data_dir / "photos" / "maple.jpg").write_bytes(b"picture")
    saved = manage.backup(tmp_path / "backups")
    env.setenv("WF_DATA_DIR", str(tmp_path / "new"))
    assert manage.main(["restore", str(saved)]) == 0
    assert "1 orders" in capsys.readouterr().out
    conn = db.connect(tmp_path / "new" / "portal.db")
    assert db.value(conn, "SELECT total_cents FROM invoices") == 8200
    assert db.value(conn, "SELECT COUNT(*) FROM sessions") == 0
    assert (tmp_path / "new" / "photos" / "maple.jpg").read_bytes() == b"picture"
    assert manage.main(["restore", str(saved)]) == 1  # never over a portal that's there


def test_restore_refuses_other_zips(env, tmp_path):
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as archive:
        archive.writestr("../evil.txt", "x")
    env.setenv("WF_DATA_DIR", str(tmp_path / "other"))
    assert manage.main(["restore", str(bad)]) == 1
    assert not (tmp_path / "evil.txt").exists()


def test_adding_the_owner_prints_a_link(world, env, capsys):
    assert manage.main(["add-user", "New", "new@wildflower.example"]) == 0
    token = capsys.readouterr().out.strip().rsplit("/", 1)[-1]
    assert people.invited(world.conn, token)["role"] == "owner"
    assert manage.main(["new-link", "nobody@wildflower.example"]) == 1


def test_the_demo_command_needs_demo_mode(env):
    assert manage.main(["demo"]) == 1


def test_setup_is_all_or_nothing(app, settings, tmp_path):
    folder = tmp_path / "pack"
    shutil.copytree(HERE / "demo", folder)
    rows = list(csv.reader((folder / "stores.csv").open(encoding="utf-8")))
    rows[3][5] = "not an email"
    rows[3][4] = "nope"
    with (folder / "stores.csv").open("w", newline="", encoding="utf-8") as file:
        csv.writer(file).writerows(rows)
    conn = db.connect(settings.db_path)
    with pytest.raises(Problem, match="line 4"):
        loading.load(conn, folder, settings.data_dir)
    assert db.value(conn, "SELECT COUNT(*) FROM sizes") == 0
    shutil.copyfile(HERE / "demo" / "stores.csv", folder / "stores.csv")
    loading.load(conn, folder, settings.data_dir)
    with pytest.raises(Problem, match="already set up"):
        loading.load(conn, folder, settings.data_dir)


def test_the_demo_fills_itself(app, settings, monkeypatch):
    conn = db.connect(settings.db_path)
    demo.fill(conn, settings)
    assert db.value(conn, "SELECT COUNT(*) FROM orders") > 25
    assert db.value(conn, "SELECT COUNT(*) FROM jobs WHERE state != 'done'") == 0


def test_demo_data_is_made_up():
    json.loads((HERE / "demo" / "setup.json").read_text())
    with (HERE / "demo" / "stores.csv").open(encoding="utf-8") as file:
        for row in csv.DictReader(file):
            assert not row["email"] or row["email"].endswith(".example")


def test_the_quickbooks_check_only_touches_a_sandbox(world, env):
    assert manage.main(["check-books"]) == 1


def test_the_quickbooks_check(world, env, capsys, monkeypatch):
    env.setenv("WF_QBO_ENV", "sandbox")
    env.setenv("WF_QBO_CLIENT_ID", "id")
    env.setenv("WF_QBO_CLIENT_SECRET", "secret")
    monkeypatch.setattr(manage.Connection, "books", lambda self, conn: world.books)
    assert manage.main(["check-books"]) == 0
    assert "NO" not in capsys.readouterr().out
    monkeypatch.setattr(world.books, "pay_link", lambda books_id: "")
    assert manage.main(["check-books"]) == 1
