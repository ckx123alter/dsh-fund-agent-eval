"""Evaluation queue rules shared by the panel and conversation tools."""
import uuid
from typing import NamedTuple

from eval_store import MODEL, SOURCE_CHANGED, require_record, api_key, db, now, run_model, score_versions, source_id, version
import diagnosis_history
from failure_diagnosis import DIAGNOSIS_VERSION, RULES_CHANGED
from eval_worker import SCORER_VERSION
from llm_client import AccountError, account_call


class RunConflict(ValueError):
    pass


def start_run(batch, request_id, mode="full"):
    start = queue_action(start_in_queue, batch, request_id, mode)
    return {"id": start.run}


def retry_failed(run):
    return queue_action(queue_failed_scores, run)


def retry_attribution(run):
    return queue_action(queue_diagnoses, run)


class NeedAccountModels(Exception):
    """Roll back the tentative queue transaction before checking the account."""


def queue_action(action, *args):
    try:
        with db() as con:
            con.execute("BEGIN IMMEDIATE")
            return action(con, None, *args)
    except NeedAccountModels as pending:
        previous_model = pending.args[0]
    try:
        models = account_call("/models")["models"]
        error = None
    except AccountError as exc:
        models, error = [], str(exc)
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        return action(con, (previous_model, models, error), *args)


def prepare_run_model(con, catalog):
    route = con.execute("SELECT mode,account_model FROM model_route WHERE id=1").fetchone()
    if catalog is not None and (route["mode"] != "dsh" or route["account_model"] != catalog[0]):
        raise RunConflict("查询模型期间配置已变化，请确认模型设置后重试。")
    if route["mode"] == "dsh":
        selected = route["account_model"]
        if catalog is None:
            raise NeedAccountModels(selected)
        _, available, error = catalog
        if not available:
            raise RunConflict(error or "当前 DSH 账户没有可用的评测模型。")
        if selected not in available:
            if (con.execute("SELECT 1 FROM runs WHERE state IN ('queued','running')").fetchone()
                    or con.execute("SELECT 1 FROM diagnoses WHERE state='running'").fetchone()):
                raise RunConflict("当前评测模型已不可用，请等正在运行的任务结束后重试。")
            selected = available[0]
            con.execute("UPDATE model_route SET account_model=? WHERE id=1", (selected,))
        return "deepseek-account/" + selected
    try:
        if not api_key():
            raise RunConflict("请先打开批次页的「模型设置」，填写服务地址和 API Key。")
    except ValueError as exc:
        raise RunConflict(str(exc)) from exc
    return MODEL


def enqueue_run(con, batch, request_id, model, retry_of=None, incremental=False):
    if SCORER_VERSION != version():
        raise RunConflict("评测代码已更新，请重启工作台。")
    rid = uuid.uuid4().hex
    con.execute("""INSERT INTO runs(id,batch,request,state,created,model,version,retry_of,incremental,source_id,diagnosis_version)
                   VALUES(?,?,?,'queued',?,?,?,?,?,?,?)""",
                (rid,batch,request_id or uuid.uuid4().hex,now(),model,SCORER_VERSION,retry_of,int(incremental),source_id(),DIAGNOSIS_VERSION))
    return {"id":rid}


class RunStart(NamedTuple):
    run: str
    replayed: bool


def start_in_queue(con, catalog, batch, idempotency_key, mode, *, scope=None, reuse_latest=False):
    scope = scope or ("batch:" + batch)
    if idempotency_key:
        replay = con.execute("SELECT run FROM run_requests WHERE scope=? AND request=?",
                             (scope, idempotency_key)).fetchone()
        if replay:
            return RunStart(replay["run"], replayed=True)
    require_record(con,"SELECT id FROM batches WHERE id=?",(batch,))
    # Also honor the original request column in databases created before run_requests.
    existing = con.execute("""SELECT id FROM runs
        WHERE batch=? AND (request=? OR state IN ('queued','running') OR ?)
        ORDER BY COALESCE(request=?,0) DESC, (state IN ('queued','running')) DESC, rowid DESC LIMIT 1""",
        (batch, idempotency_key, reuse_latest, idempotency_key)).fetchone()
    if existing:
        result = {"id": existing["id"]}
    else:
        result = enqueue_run(con, batch, idempotency_key, prepare_run_model(con, catalog), incremental=mode=="incremental")
    if idempotency_key:
        con.execute("INSERT INTO run_requests(scope,request,run) VALUES(?,?,?)",
                    (scope, idempotency_key, result["id"]))
    return RunStart(result["id"], replayed=False)


def requires_new_run(info, versions, model=None):
    return (info["version"] != SCORER_VERSION or info["model"] != (model or run_model())
            or any(v["version"] != SCORER_VERSION for v in versions))


def queue_diagnoses(con, catalog, run):
    info = require_record(con,"SELECT state,batch,model,source_id,diagnosis_only FROM runs WHERE id=?",(run,))
    if info["diagnosis_only"] and info["state"] in ("running","queued"):
        return {"id":run}
    if con.execute("SELECT 1 FROM runs WHERE batch=? AND state IN ('queued','running')",(info["batch"],)).fetchone():
        raise RunConflict("请等同批次正在进行的评测结束后再重试归因。")
    if info["state"] == "failed" and not info["diagnosis_only"]:
        raise RunConflict("请先恢复中断的评分任务。")
    failed = con.execute("SELECT 1 FROM diagnoses WHERE run=? AND state='error' LIMIT 1",(run,)).fetchone()
    if failed or (info["state"]=="failed" and info["diagnosis_only"]):
        if info["source_id"] != source_id() or info["model"] != prepare_run_model(con, catalog):
            raise RunConflict(SOURCE_CHANGED)
        if diagnosis_history.rules_changed(con, run, DIAGNOSIS_VERSION):
            raise RunConflict(RULES_CHANGED)
        if info["state"] == "failed":
            con.execute("""UPDATE diagnoses SET state='queued',claim=NULL,started=NULL WHERE run=?
                           AND state='running' AND claim LIKE 'batch:%'""",(run,))
        con.execute("UPDATE diagnoses SET state='queued',error='',claim=NULL,started=NULL WHERE run=? AND state='error'",(run,))
        con.execute("UPDATE runs SET state='queued',finished=NULL,error=NULL,diagnosis_only=1 WHERE id=?",(run,))
    return {"id":run}


def rebuild_attribution(run):
    return queue_action(queue_rebuild, run)


def queue_rebuild(con, catalog, run):
    info = require_record(con, "SELECT batch FROM runs WHERE id=?", (run,))
    model = prepare_run_model(con, catalog)
    request = diagnosis_history.rebuild_request(run, DIAGNOSIS_VERSION, source_id(), model)
    existing = con.execute("SELECT id FROM runs WHERE batch=? AND request=?", (info["batch"],request)).fetchone()
    if existing:
        return {"id": existing["id"]}
    if con.execute("SELECT 1 FROM runs WHERE batch=? AND state IN ('queued','running')", (info["batch"],)).fetchone():
        raise RunConflict("请等同批次评测结束后再重新归因。")
    if not con.execute(diagnosis_history.ELIGIBLE, (run,)).fetchone():
        raise RunConflict("本轮没有已完成评分的独立失分题。")
    result = enqueue_run(con, info["batch"], request, model)
    diagnosis_history.copy_scores(con, run, result["id"], DIAGNOSIS_VERSION)
    return result


def queue_failed_scores(con, catalog, run):
    info = require_record(con,"SELECT state,batch,version,model,source_id,diagnosis_only FROM runs WHERE id=?",(run,))
    if info["diagnosis_only"] and info["state"]=="failed":
        raise RunConflict("请使用「仅重试失败归因」恢复归因任务。")
    versions = score_versions(con, run)
    uncertain = len(versions) > 1 or any(not v["version"] for v in versions)
    if info["state"] not in ("partial","failed") and not (info["state"] in ("complete","diagnosis_failed") and uncertain):
        return {"id":run}
    if SCORER_VERSION != version():
        raise RunConflict("评测代码已更新，请重启工作台后重试。")
    if info["source_id"] != source_id():
        raise RunConflict(SOURCE_CHANGED)
    model = prepare_run_model(con, catalog)
    if info["model"] != model:
        raise RunConflict(SOURCE_CHANGED)
    new_round = requires_new_run(info, versions, model)
    if new_round:
        existing = con.execute("SELECT id FROM runs WHERE retry_of=? AND version=? AND model=? AND source_id=?",
                               (run,SCORER_VERSION,model,info["source_id"])).fetchone()
        if existing:
            return {"id":existing[0]}
    if con.execute("SELECT id FROM runs WHERE batch=? AND state IN ('queued','running')",(info["batch"],)).fetchone():
        raise RunConflict("同批次有其他评测正在运行")
    if new_round:
        return enqueue_run(con,info["batch"],None,model,retry_of=run)
    con.execute("UPDATE scores SET state='pending',reason='',steps='[]',score=NULL,model=NULL,version=NULL WHERE run=? AND state IN ('error','blocked')",(run,))
    con.execute("UPDATE runs SET state='queued',finished=NULL,error=NULL,retry_version=? WHERE id=?",(SCORER_VERSION,run))
    return {"id":run}
