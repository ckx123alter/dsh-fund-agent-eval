"""Selection and source-file history owned by one DSH conversation."""
import re

from eval_store import MissingRecord, db
from run_service import queue_action, start_in_queue


def valid_digest(value):
    return re.fullmatch(r"[0-9a-f]{64}", value) is not None


RUN_FILES = """SELECT r.id AS run,b.id AS batch,b.name AS file,r.state
               FROM runs r JOIN batches b ON b.id=r.batch"""


def remember_run(con, session, run):
    con.execute("""INSERT INTO chat_selection(session,run) VALUES(?,?)
                   ON CONFLICT(session) DO UPDATE SET run=excluded.run""", (session, run))


def bind_path(con, session, path_key, batch, *, replace):
    con.execute("""INSERT INTO chat_paths(session,path_key,batch) VALUES(?,?,?)
                   ON CONFLICT(session,path_key) DO UPDATE SET batch=excluded.batch WHERE ?""",
                (session, path_key, batch, replace))


def start(session, digest, request_id, rerun, path_key=None):
    return queue_action(select_or_start, session, digest, request_id, rerun, path_key)


def select_or_start(con, catalog, session, digest, request_id, rerun, path_key):
    batch = con.execute("""SELECT b.id FROM batches b LEFT JOIN runs r ON r.batch=b.id
                           WHERE b.sha=? ORDER BY (r.id IS NOT NULL) DESC,r.rowid DESC,b.rowid DESC LIMIT 1""",
                        (digest,)).fetchone()
    if batch is None:
        return {"needs_upload": True}
    result = start_in_queue(con, catalog, batch["id"], request_id, "full",
                            scope=f"chat:{session}:{digest}", reuse_latest=not rerun)
    selected = dict(con.execute(RUN_FILES + " WHERE r.id=?", (result.run,)).fetchone())
    if not result.replayed:
        remember_run(con, session, result.run)
    if path_key:
        bind_path(con, session, path_key, selected["batch"], replace=not result.replayed)
    return selected


def lookup(con, session, digest=None, batch=None):
    if digest or batch:
        condition, value = ("b.id=?", batch) if batch else ("b.sha=?", digest)
        row = con.execute(RUN_FILES + f"""
            LEFT JOIN chat_selection c ON c.session=? AND c.run=r.id WHERE {condition}
            ORDER BY (c.run IS NOT NULL) DESC,r.rowid DESC LIMIT 1""", (session, value)).fetchone()
    else:
        row = con.execute(RUN_FILES + " JOIN chat_selection c ON c.run=r.id WHERE c.session=?",
                          (session,)).fetchone()
    return dict(row) if row else None


def find_run(session, digest=None):
    with db() as con:
        return lookup(con, session, digest)


def lookup_by_filename(con, filename, run_choice):
    rows = con.execute("""SELECT b.id AS batch, b.name AS file, b.created AS imported, b.n AS questions,
                                 r.id AS run, r.created AS evaluated, r.state
                          FROM batches b LEFT JOIN runs r ON r.batch=b.id
                          WHERE b.name = ? COLLATE NOCASE
                          ORDER BY b.created DESC, b.id, r.created DESC, r.id""", (filename,))
    options = []
    for row in rows:
        option = dict(row)
        option["run_choice"] = f"{row['batch']}:{row['run'] or 'none'}"
        options.append(option)
    if run_choice is not None:
        options = [item for item in options if item["run_choice"] == run_choice]
        if not options:
            raise MissingRecord("这项选择已失效，请用原文件名重新查询。")
    if not options:
        raise MissingRecord("工作台没有与此文件名匹配的批次，请核对完整文件名和扩展名。")
    if len(options) > 1:
        for number, option in enumerate(options, 1):
            option["choice"] = number
        return {"status": "choose_run", "candidates": options,
                "message": "有同名批次或多轮评测。按候选序号列出导入时间、评测时间、题数和状态，"
                           "未评测的批次请标明。等用户选择后，带上原文件名、run_choice 和原问题再查。"}
    selected = options[0]
    if selected["run"] is None:
        raise MissingRecord("该批次已导入工作台，但还没有评测轮次。")
    return selected


def read_selected(session, reader, *, digest=None, path_key=None, filename=None, run_choice=None):
    """Read a consistent report; only a successful explicit lookup changes the next follow-up."""
    with db() as con:
        con.execute("BEGIN")
        batch = None
        if path_key and not digest:
            binding = con.execute("SELECT batch FROM chat_paths WHERE session=? AND path_key=?",
                                  (session, path_key)).fetchone()
            if not binding:
                return {"needs_digest": True}
            batch = binding["batch"]
        if filename is not None:
            selected = lookup_by_filename(con, filename, run_choice)
            if selected.get("status") == "choose_run":
                return selected
        else:
            selected = lookup(con, session, digest, batch)
        if not selected:
            raise MissingRecord("没有找到对应的评测轮次，请先评测这份轨迹。")
        payload = reader(con, selected["run"])

    if digest or path_key or filename is not None:
        # Large summaries run under a read snapshot, without holding the worker's write lock.
        with db() as con:
            con.execute("BEGIN IMMEDIATE")
            if not con.execute("SELECT 1 FROM runs WHERE id=?", (selected["run"],)).fetchone():
                raise MissingRecord("该评测轮次已删除，请重新选择。")
            remember_run(con, session, selected["run"])
            if path_key and digest:
                bind_path(con, session, path_key, selected["batch"], replace=False)
    return {**selected, **payload}
