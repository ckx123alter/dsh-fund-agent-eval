"""Read-only evaluation reports shared by the workbench and DSH tools."""
import diagnosis_history
from failure_diagnosis import DIAGNOSIS_VERSION
from eval_store import METRICS, db, require_record, run_model, run_summary, score_versions, source_id
from run_service import requires_new_run


def snapshot(reader, run, **options):
    with db() as con:
        con.execute("BEGIN")
        return reader(con, run, **options)


def progress(con, run):
    info = require_record(con, """SELECT r.*, b.name AS batch_name,b.n FROM runs r
                                  JOIN batches b ON b.id=r.batch WHERE r.id=?""", (run,))
    counts = {key: {"done": 0, "skipped": 0, "error": 0, "blocked": 0} for key in METRICS}
    for key, state, amount in con.execute("""SELECT metric,state,count(*) FROM scores
            WHERE run=? AND state!='pending' GROUP BY metric,state""", (run,)):
        counts[key][state] = amount
    done = con.execute("""SELECT COUNT(*) FROM (SELECT q FROM scores WHERE run=? AND state IN ('done','skipped')
                         GROUP BY q HAVING COUNT(*)=?)""", (run, len(METRICS))).fetchone()[0]
    return {**info, "diagnosis_rules_changed": diagnosis_history.rules_changed(con, run, DIAGNOSIS_VERSION),
            "finished_cases": done, "counts": counts, "metrics": METRICS,
            "source_changed": info["source_id"] != source_id() or info["model"] != run_model()}


def summary(con, run):
    info = require_record(con, "SELECT * FROM runs WHERE id=?", (run,))
    cases = con.execute("SELECT id,elapsed,tokens,status FROM cases WHERE batch=?", (info["batch"],)).fetchall()
    scores = con.execute("SELECT q,metric,state,score,reason FROM scores WHERE run=?", (run,)).fetchall()
    diagnoses = con.execute("SELECT q,issues FROM diagnoses WHERE run=? AND state='done'", (run,)).fetchall()
    versions = score_versions(con, run)
    errors = con.execute("SELECT COUNT(*) FROM diagnoses WHERE run=? AND state='error'", (run,)).fetchone()[0]
    return {**run_summary(info, cases, scores, diagnoses), "score_versions": versions, "state": info["state"],
            "diagnosis_rules_changed": diagnosis_history.rules_changed(con, run, DIAGNOSIS_VERSION),
            "diagnosis_errors": errors, "requires_new_run": requires_new_run(info, versions)}


def chat_progress(con, run):
    report = progress(con, run)
    return {key: report[key] for key in ("state", "n", "finished_cases", "counts")}
