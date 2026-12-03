"""Read persisted per-question results without invoking any model."""
import json
from eval_store import db


def add_evaluations(con, run, rows):
    if rows:
        params = ",".join("?" for _ in rows)
        for r in con.execute(f"SELECT * FROM scores WHERE run=? AND q IN ({params})",(run,*rows)):
            rows[r["q"]]["scores"][r["metric"]] = {**dict(r),"steps":json.loads(r["steps"] or "[]")}
        for r in con.execute(f"SELECT * FROM diagnoses WHERE run=? AND q IN ({params})",(run,*rows)):
            rows[r["q"]]["diagnosis"] = {"state":r["state"],"issues":json.loads(r["issues"]),"error":r["error"],"source_run":r["source_run"]}


def read_case_result(run, question):
    with db() as con:
        con.execute("BEGIN")
        item = con.execute("""SELECT c.id,c.question,r.state AS run_state,r.batch
                              FROM runs r JOIN cases c ON c.batch=r.batch
                              WHERE r.id=? AND c.id=?""", (run, question)).fetchone()
        if item is None:
            return None
        result = {**dict(item), "scores": {}, "diagnosis": None}
        add_evaluations(con, run, {question: result})
        return result
