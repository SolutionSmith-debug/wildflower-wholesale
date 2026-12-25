"""A small work queue in the database, for anything that talks to an outside service."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

from app import clock, db
from app.config import Config
from app.integrations.books import Books, BooksBusy
from app.integrations.mail import Mail, MailBusy

log = logging.getLogger("portal.jobs")

LEASE = timedelta(minutes=10)


@dataclass(frozen=True)
class Tools:
    """The outside services a job may use."""

    config: Config
    books: Books
    mail: Mail


Handler = Callable[[db.Conn, Tools, int], None]


def add(conn: db.Conn, kind: str, ref: int) -> None:
    """Queue work, or wake up the same work if it's already there."""
    conn.execute(
        "INSERT INTO jobs (kind, ref, run_after) VALUES (?, ?, ?) ON CONFLICT (kind, ref)"
        " DO UPDATE SET state = 'waiting', run_after = excluded.run_after, attempts = 0, error = ''"
        " WHERE jobs.state != 'running'",
        (kind, ref, clock.stamp()),
    )


def _claim(conn: db.Conn) -> db.Row | None:
    """Take one due job. A job whose worker died is picked up again after its lease."""
    with db.tx(conn):
        job = db.one(
            conn,
            "SELECT * FROM jobs WHERE state IN ('waiting','running') AND run_after <= ?"
            " ORDER BY run_after, id LIMIT 1",
            clock.stamp(),
        )
        if job:
            db.update(
                conn,
                "jobs",
                job["id"],
                state="running",
                attempts=job["attempts"] + 1,
                run_after=clock.stamp(LEASE),
            )
        return job


def run_due(conn: db.Conn, tools: Tools, handlers: dict[str, Handler], limit: int = 100) -> int:
    done = 0
    while done < limit and (job := _claim(conn)):
        _run(conn, tools, handlers, job)
        done += 1
    return done


def _run(conn: db.Conn, tools: Tools, handlers: dict[str, Handler], job: db.Row) -> None:
    attempts = job["attempts"] + 1
    try:
        handlers[job["kind"]](conn, tools, job["ref"])
    except (BooksBusy, MailBusy) as error:
        wait = timedelta(minutes=min(2 ** (attempts - 1), 60))
        db.update(
            conn, "jobs", job["id"], state="waiting", run_after=clock.stamp(wait), error=str(error)
        )
    except Exception as error:
        log.exception("Job %s %s failed", job["kind"], job["ref"])
        db.update(conn, "jobs", job["id"], state="failed", error=str(error)[:500])
    else:
        db.update(conn, "jobs", job["id"], state="done", error="")


def retry(conn: db.Conn, job_id: int) -> None:
    conn.execute(
        "UPDATE jobs SET state = 'waiting', attempts = 0, run_after = ? WHERE id = ?"
        " AND state IN ('failed','waiting')",
        (clock.stamp(), job_id),
    )


def troubled(conn: db.Conn) -> list[db.Row]:
    """Work that has failed, or has been trying for a while."""
    return db.rows(
        conn,
        "SELECT * FROM jobs WHERE state = 'failed' OR (state = 'waiting' AND attempts >= 3)"
        " ORDER BY id",
    )
