"""Persistence rules for attribution revisions and scoring snapshots."""
from hashlib import sha256

# Only independently failed questions with all six scores settled can be attributed.
ELIGIBLE = """SELECT q FROM scores WHERE run=? GROUP BY q
              HAVING COUNT(*)=6 AND SUM(state IN ('done','skipped'))=6
                 AND MAX(state='done' AND score=0)=1"""


def migrate(con):
    for table, columns in (("diagnoses", ("version",)), ("runs", ("diagnosis_version", "attribution_parent"))):
        existing = {row["name"] for row in con.execute(f"PRAGMA table_info({table})")}
        for column in columns:
            if column not in existing:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")


def rules_changed(con, run, version):
    row = con.execute("SELECT diagnosis_version FROM runs WHERE id=?", (run,)).fetchone()
    if row and row[0]:
        return row[0] != version
    # A missing version on a saved result cannot be inferred from the score version.
    return bool(con.execute("""SELECT 1 FROM diagnoses WHERE run=? AND version IS NOT ?
                               AND (state='error' OR (state='done' AND issues!='[]')) LIMIT 1""", (run, version)).fetchone())


def rebuild_request(run, version, source, model):
    return "attribution:" + sha256("\0".join((run, version, source, model)).encode()).hexdigest()


def copy_scores(con, parent, new_run, version):
    con.execute("""INSERT INTO scores(run,q,metric,state,score,reason,steps,model,attempts,version,source_run)
                   SELECT ?,q,metric,state,score,reason,steps,model,attempts,version,COALESCE(source_run,run)
                   FROM scores WHERE run=?""", (new_run, parent))
    con.execute(f"""INSERT INTO diagnoses(run,q,state,issues,version)
                    SELECT ?,q,'queued','[]',? FROM ({ELIGIBLE})""", (new_run, version, parent))
    con.execute("UPDATE runs SET diagnosis_only=1,attribution_parent=? WHERE id=?", (parent, new_run))
