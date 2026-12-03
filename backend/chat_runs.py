"""Bind a DSH conversation to a workbench run in the same queue transaction."""
import re
from eval_store import db
from run_service import queue_action, start_in_queue


def valid_digest(value):
    return re.fullmatch(r"[0-9a-f]{64}", value) is not None


def start(session, digest, request_id, rerun):
    return queue_action(select_or_start, session, digest, request_id, rerun)


def select_or_start(con, catalog, session, digest, request_id, rerun):
    batch = con.execute("""SELECT b.id,b.name FROM batches b LEFT JOIN runs r ON r.batch=b.id
                           WHERE b.sha=? ORDER BY (r.id IS NOT NULL) DESC,r.rowid DESC,b.rowid DESC LIMIT 1""",
                        (digest,)).fetchone()
    if batch is None:
        return {"needs_upload": True}
    prior = con.execute("SELECT id FROM runs WHERE batch=? ORDER BY rowid DESC LIMIT 1",
                        (batch["id"],)).fetchone()
    if prior and not rerun:
        run = prior["id"]
    else:
        run = start_in_queue(con, catalog, batch["id"], request_id, "full")["id"]
    con.execute("""INSERT INTO chat_selection(session,run) VALUES(?,?)
                   ON CONFLICT(session) DO UPDATE SET run=excluded.run""", (session, run))
    state = con.execute("SELECT state FROM runs WHERE id=?", (run,)).fetchone()[0]
    return {"run": run, "batch": batch["id"], "file": batch["name"], "state": state}


def find_run(session, digest=None):
    with db() as con:
        if digest:
            row = con.execute("""SELECT r.id AS run,b.id AS batch,b.name AS file
                FROM batches b JOIN runs r ON r.batch=b.id
                LEFT JOIN chat_selection c ON c.session=? AND c.run=r.id
                WHERE b.sha=? ORDER BY (c.run IS NOT NULL) DESC,r.rowid DESC LIMIT 1""",
                              (session, digest)).fetchone()
        else:
            row = con.execute("""SELECT r.id AS run,b.id AS batch,b.name AS file FROM chat_selection c
                JOIN runs r ON c.run=r.id JOIN batches b ON b.id=r.batch WHERE c.session=?""",
                              (session,)).fetchone()
        return dict(row) if row else None
